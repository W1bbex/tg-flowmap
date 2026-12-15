from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import time
from typing import Any, Dict, Iterator

from tg_flowmap.core.fs_utils import atomic_write_bytes, atomic_write_text
from tg_flowmap.core.llm_exporter import generate_llm_benchmark_prompt


@contextmanager
def _export_pair_lock(output_dir: Path, timeout: float = 5.0) -> Iterator[None]:
    lock_path = output_dir / ".compare_export.lock"
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out acquiring export lock {lock_path}. "
                    "If a previous process crashed, remove the lock only after confirming no exporter is active."
                ) from exc
            time.sleep(min(0.01, remaining))
    try:
        os.close(fd)
        yield
    finally:
        lock_path.unlink(missing_ok=True)


def _read_export_file(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _publish_export_pair(comparison: Path, comp_text: str, prompt: Path, prompt_text: str) -> None:
    marker = comparison.parent / "comparison-export.incomplete"
    marked_before = marker.exists()
    previous = {path: _read_export_file(path) for path in (comparison, prompt)}

    atomic_write_bytes(marker, b"Export in progress or incomplete. Do not use the report pair until this file is gone.\n")
    try:
        atomic_write_text(comparison, comp_text)
        atomic_write_text(prompt, prompt_text)
    except BaseException:
        try:
            # A write can be interrupted after replacement but before returning.
            # Compare actual files, not a flag set after the write returns.
            for path, prior in previous.items():
                if _read_export_file(path) == prior:
                    continue
                if prior is None:
                    path.unlink()
                else:
                    atomic_write_bytes(path, prior)
            if not marked_before:
                marker.unlink()
        except OSError as rollback_error:
            raise OSError(f"Export rollback failed; do not use the pair marked by {marker}") from rollback_error
        raise
    marker.unlink()


def _is_dast_nodes_dict(data: dict[str, Any]) -> bool:
    nodes_val = data.get("nodes")
    if not isinstance(nodes_val, dict):
        return False
    if "crawl_meta" in data:
        return True
    if isinstance(data.get("stats"), dict) or isinstance(data.get("issues"), list):
        return False
    dict_items = [v for v in nodes_val.values() if isinstance(v, dict)]
    if not dict_items:
        return isinstance(data.get("edges"), list)
    has_sast_marker = any("keyboard" in v or "trigger_type" in v or "node_type" in v for v in dict_items)
    has_dast_marker = any(
        "buttons" in v or "depth_min" in v or "screen_id" in v or "text_normalized" in v
        for v in dict_items
    )
    return has_dast_marker and not has_sast_marker


def _first_not_none(mapping: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        val = mapping.get(key)
        if val is not None:
            return val
    return default


def _count_node_keyboard_buttons(node: dict[str, Any]) -> int:
    kb = node.get("keyboard")
    if not isinstance(kb, dict):
        return 0
    rows = kb.get("rows")
    if not isinstance(rows, (list, tuple)):
        return 0
    return sum(len(row) for row in rows if isinstance(row, (list, tuple)))


def count_dast_buttons(nodes: list[dict], edges: list) -> int:
    """Counts edges as a fallback for graphs saved without button metadata."""
    if any("buttons" in node and isinstance(node.get("buttons"), list) for node in nodes):
        return sum(len(btns) for node in nodes if isinstance((btns := node.get("buttons")), list))
    return len(edges) if isinstance(edges, list) else 0


def _collect_dast_schema_warnings(data: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    raw_summary = data.get("summary")
    if "summary" in data and raw_summary is not None and not isinstance(raw_summary, dict):
        warnings.append("Некорректный тип поля `summary`: ожидался JSON-объект.")
    elif isinstance(raw_summary, dict):
        for key in ("screens_count", "total_screens", "screens", "buttons_count", "total_buttons", "buttons", "dead_ends", "missing_back", "max_depth"):
            val = raw_summary.get(key)
            if val is not None and (isinstance(val, bool) or not isinstance(val, int) or val < 0):
                warnings.append(f"Некорректное значение `summary.{key}` ({val!r}): ожидалось целое число >= 0.")
        raw_nodes = data.get("nodes") if "nodes" in data else data.get("screens")
        if isinstance(raw_nodes, (list, dict)):
            actual_screens = len(raw_nodes)
            sum_screens = _first_not_none(raw_summary, "screens_count", "total_screens", "screens")
            if isinstance(sum_screens, int) and not isinstance(sum_screens, bool) and sum_screens != actual_screens:
                warnings.append(
                    f"Противоречие в снимке: `summary` указывает {sum_screens} экранов, но фактически найдено {actual_screens}."
                )
    raw_meta = data.get("crawl_meta")
    if "crawl_meta" in data and raw_meta is not None and not isinstance(raw_meta, dict):
        warnings.append("Некорректный тип поля `crawl_meta`: ожидался JSON-объект.")
    elif isinstance(raw_meta, dict):
        comp = raw_meta.get("complete")
        if "complete" in raw_meta and comp is not None and not isinstance(comp, bool):
            warnings.append("Некорректный тип поля `crawl_meta.complete`: ожидалось булево значение.")
    return warnings


class BotComparator:
    """
    Compares two Telegram bots (SAST vs DAST, SAST vs SAST, DAST vs DAST)
    and produces structured Markdown comparison reports and LLM benchmarking prompts.
    """

    def __init__(
        self,
        bot_a_name: str,
        bot_a_data: Dict[str, Any],
        bot_b_name: str,
        bot_b_data: Dict[str, Any],
    ):
        if bot_a_name == bot_b_name:
            self.bot_a_name = f"{bot_a_name} [A]"
            self.bot_b_name = f"{bot_b_name} [B]"
        else:
            self.bot_a_name = bot_a_name
            self.bot_b_name = bot_b_name
        self.bot_a_data = bot_a_data
        self.bot_b_data = bot_b_data

    @staticmethod
    def extract_metrics_from_bot_map(bot_map: Any) -> Dict[str, Any]:
        """Extracts normalized metrics from a SAST BotMap object or dict."""
        if hasattr(bot_map, "nodes"):
            screens_count = len(bot_map.nodes)
            buttons_count = sum(
                len(n.keyboard.all_buttons())
                for n in bot_map.nodes.values()
                if n.keyboard
            )
            dead_ends = sum(1 for iss in bot_map.issues if getattr(iss, "issue_type", "") == "dead_end")
            missing_back = sum(1 for iss in bot_map.issues if getattr(iss, "issue_type", "") == "missing_back")
            return {
                "screens_count": screens_count,
                "buttons_count": buttons_count,
                "dead_ends": dead_ends,
                "missing_back": missing_back,
                "max_depth": "AST Static",
            }
        elif isinstance(bot_map, dict):
            raw_nodes = bot_map.get("nodes")
            nodes = raw_nodes if isinstance(raw_nodes, (dict, list)) else {}
            raw_issues = bot_map.get("issues")
            issues = raw_issues if isinstance(raw_issues, list) else []
            screens_count = len(nodes)
            node_iterable = nodes.values() if isinstance(nodes, dict) else nodes
            buttons_count = sum(
                _count_node_keyboard_buttons(n)
                for n in node_iterable
                if isinstance(n, dict)
            )
            dead_ends = sum(
                1 for iss in issues
                if (iss.get("issue_type") if isinstance(iss, dict) else getattr(iss, "issue_type", "")) == "dead_end"
            )
            missing_back = sum(
                1 for iss in issues
                if (iss.get("issue_type") if isinstance(iss, dict) else getattr(iss, "issue_type", "")) == "missing_back"
            )
            return {
                "screens_count": screens_count,
                "buttons_count": buttons_count,
                "dead_ends": dead_ends,
                "missing_back": missing_back,
                "max_depth": "AST Static",
            }
        return {"screens_count": 0, "buttons_count": 0, "dead_ends": 0, "missing_back": 0, "max_depth": "N/A"}

    @staticmethod
    def extract_metrics_from_dast(dast_summary: Dict[str, Any]) -> Dict[str, Any]:
        """Extracts normalized metrics from DAST scan result or state summary."""
        raw_summary = dast_summary.get("summary") if isinstance(dast_summary, dict) else None
        summary = (
            raw_summary
            if isinstance(raw_summary, dict)
            else (dast_summary if isinstance(dast_summary, dict) else {})
        )
        return {
            "screens_count": _first_not_none(summary, "screens_count", "total_screens", "screens", default=0),
            "buttons_count": _first_not_none(summary, "buttons_count", "total_buttons", "buttons", default=0),
            "dead_ends": summary.get("dead_ends"),
            "missing_back": summary.get("missing_back"),
            "max_depth": summary.get("max_depth"),
        }

    @staticmethod
    def _extract_metrics_from_dast_graph(data: Dict[str, Any]) -> Dict[str, Any]:
        raw_nodes = data.get("nodes") if data.get("nodes") is not None else data.get("screens")
        nodes_seq = raw_nodes.values() if isinstance(raw_nodes, dict) else (raw_nodes or [])
        nodes = [n for n in nodes_seq if isinstance(n, dict)]
        edges = data.get("edges") or []
        return BotComparator.extract_metrics_from_dast_graph(data, nodes, edges)

    @staticmethod
    def extract_metrics_from_dast_graph(data: dict, nodes: list[dict], edges: list) -> dict:
        raw_summary = data.get("summary")
        summary = raw_summary if isinstance(raw_summary, dict) else {}

        def _valid_int(v: Any) -> int | None:
            return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None

        buttons = _valid_int(_first_not_none(summary, "buttons_count", "total_buttons", "buttons"))
        depth = _valid_int(summary.get("max_depth"))
        if depth is None:
            depth = max((n["depth"] for n in nodes if type(n.get("depth")) is int and n["depth"] >= 0), default=None)
        screens_sum = _valid_int(_first_not_none(summary, "screens_count", "total_screens", "screens"))
        return {
            "screens_count": screens_sum if screens_sum is not None else len(nodes),
            "buttons_count": count_dast_buttons(nodes, edges) if buttons is None else buttons,
            "dead_ends": _valid_int(summary.get("dead_ends")),
            "missing_back": _valid_int(summary.get("missing_back")),
            "max_depth": depth,
        }

    @staticmethod
    def _extract_export_screens(bot_data: Any) -> Any:
        if isinstance(bot_data, dict):
            return bot_data.get("screens") or bot_data.get("nodes")
        if hasattr(bot_data, "nodes"):
            return [
                {
                    "screen_id": nid,
                    "title": n.title,
                    "buttons": [b.text for b in n.keyboard.all_buttons()] if n.keyboard else [],
                }
                for nid, n in bot_data.nodes.items()
            ]
        return None

    def _resolve_metrics(self) -> tuple[Dict[str, Any], Dict[str, Any]]:
        def _extract_from_graph_or_map(data: dict[str, Any]) -> Dict[str, Any]:
            if "nodes" in data:
                if isinstance(data["nodes"], list) or _is_dast_nodes_dict(data):
                    return self._extract_metrics_from_dast_graph(data)
                return self.extract_metrics_from_bot_map(data)
            if isinstance(data.get("screens"), (list, dict)):
                return self._extract_metrics_from_dast_graph(data)
            return {}

        def _extract(data: Any) -> Dict[str, Any]:
            if isinstance(data, dict):
                if "metrics" in data and isinstance(data["metrics"], dict):
                    return data["metrics"]
                if (
                    isinstance(data.get("nodes"), list)
                    or _is_dast_nodes_dict(data)
                    or isinstance(data.get("screens"), (list, dict))
                    or ("crawl_meta" in data and isinstance(data.get("nodes", data.get("screens")), dict))
                ):
                    return self._extract_metrics_from_dast_graph(data)
                if "summary" in data and isinstance(data["summary"], dict):
                    summary = data["summary"]
                    s_screens = _first_not_none(summary, "screens_count", "total_screens", "screens", default=None)
                    s_buttons = _first_not_none(summary, "buttons_count", "total_buttons", "buttons", default=None)
                    if (s_screens is None or s_buttons is None) and ("nodes" in data or "screens" in data):
                        fallback = _extract_from_graph_or_map(data)
                        return {
                            "screens_count": s_screens if s_screens is not None else fallback.get("screens_count", 0),
                            "buttons_count": s_buttons if s_buttons is not None else fallback.get("buttons_count", 0),
                            "dead_ends": summary.get("dead_ends") if summary.get("dead_ends") is not None else fallback.get("dead_ends"),
                            "missing_back": summary.get("missing_back") if summary.get("missing_back") is not None else fallback.get("missing_back"),
                            "max_depth": summary.get("max_depth") if summary.get("max_depth") is not None else fallback.get("max_depth"),
                        }
                    return self.extract_metrics_from_dast(summary)
                if "nodes" in data or "screens" in data:
                    extracted = _extract_from_graph_or_map(data)
                    if extracted:
                        return extracted
                return self.extract_metrics_from_dast(data)
            if hasattr(data, "nodes"):
                return self.extract_metrics_from_bot_map(data)
            return self.extract_metrics_from_dast(data)

        metrics_a = _extract(self.bot_a_data)
        metrics_b = _extract(self.bot_b_data)
        return metrics_a, metrics_b

    def _source_warnings(self) -> list[str]:
        warnings = []
        for name, data in ((self.bot_a_name, self.bot_a_data), (self.bot_b_name, self.bot_b_data)):
            if not isinstance(data, dict):
                data = {"issues": getattr(data, "issues", [])}
            issue_types = [
                i.get("issue_type") if isinstance(i, dict) else getattr(i, "issue_type", None)
                for i in data.get("issues") or []
            ]
            skipped = data.get("skipped_files", issue_types.count("syntax_error"))
            if skipped:
                warnings.append(f"> Неполный анализ {name} — пропущено файлов: {skipped}.")
            skipped_dirs = data.get("skipped_directories", issue_types.count("directory_error"))
            if skipped_dirs:
                warnings.append(f"> Неполный анализ {name} — недоступно каталогов: {skipped_dirs}, число файлов неизвестно.")
            if "no_sources" in issue_types:
                warnings.append(f"> Неполный анализ {name} — исходные файлы Python не найдены.")
            if data.get("incomplete_coverage") or "incomplete_coverage" in issue_types:
                warnings.append(f"> Неполное SAST-покрытие {name} — обнаружены нераспознанные регистрации или пустой граф маршрутов.")
            schema_warns = list(data.get("schema_warnings") or [])
            if not schema_warns:
                schema_warns = _collect_dast_schema_warnings(data)
            for sw in dict.fromkeys(schema_warns):
                warnings.append(f"> Некорректная схема снимка {name}: {sw}")
            if data.get("fallback_snapshot"):
                warnings.append(f"> Для {name} использован снимок из резервного каталога `{data['fallback_snapshot']}`.")
            crawl_meta = data.get("crawl_meta")
            if isinstance(crawl_meta, dict):
                complete = crawl_meta.get("complete")
                if not isinstance(complete, bool):
                    complete = None
                status = crawl_meta.get("status") or "unknown"
                rem = crawl_meta.get("frontier_remaining")
                depth_limited = crawl_meta.get("depth_limited_actions")
                stale_actions = crawl_meta.get("unreachable_stale_actions")
                exhausted_actions = crawl_meta.get("exhausted_actions")
                limit_reason = crawl_meta.get("limit_reason")
                run_started = crawl_meta.get("run_started")
                if complete is False:
                    notes: list[str] = []
                    if run_started is False:
                        notes.append("новый обход не запускался")
                    if type(rem) is int and rem > 0:
                        notes.append(f"осталось в очереди: {rem}")
                    if type(stale_actions) is int and stale_actions > 0:
                        notes.append(f"потерянные маршруты (stale), пропущено действий: {stale_actions}")
                    if type(exhausted_actions) is int and exhausted_actions > 0:
                        notes.append(f"исчерпаны повторы действий: {exhausted_actions}")
                    if type(depth_limited) is int and depth_limited > 0:
                        notes.append(f"ограничено по глубине (max_depth), пропущено действий: {depth_limited}")
                    elif limit_reason == "max_depth":
                        notes.append("ограничено по глубине (max_depth)")
                    elif limit_reason in ("max_actions_per_bot", "max_restarts_per_bot"):
                        notes.append(f"сработал лимит ({limit_reason})")
                    extra = f", {', '.join(notes)}" if notes else ""
                    warnings.append(f"> Неполный DAST-снимок {name} — статус обхода: {status}{extra}.")
                elif complete is None:
                    warnings.append(f"> Полнота DAST-снимка {name} неизвестна (в graph.json отсутствует статус обхода).")
        return warnings

    def build_comparison_markdown(self) -> str:
        metrics_a, metrics_b = self._resolve_metrics()
        source_warnings = self._source_warnings()

        def _fmt_metric(val: Any) -> str:
            return "не измерено" if val is None else str(val)

        def _leader(val_a: Any, val_b: Any) -> str:
            if val_a is None or val_b is None:
                return "— (не измерено)"
            try:
                v_a = float(val_a)
                v_b = float(val_b)
                if v_a == v_b:
                    return "Ничья"
                return self.bot_a_name if v_a < v_b else self.bot_b_name
            except (ValueError, TypeError):
                return "Ничья" if val_a == val_b else "—"

        s_a, s_b = metrics_a.get('screens_count', 0), metrics_b.get('screens_count', 0)
        b_a, b_b = metrics_a.get('buttons_count', 0), metrics_b.get('buttons_count', 0)
        d_a, d_b = metrics_a.get('dead_ends'), metrics_b.get('dead_ends')
        m_a, m_b = metrics_a.get('missing_back'), metrics_b.get('missing_back')

        lines = [
            "# ⚔️ Telegram Bot Benchmark & Comparison",
            "",
            f"**Объект A (Исходный бот):** `{self.bot_a_name}`  ",
            f"**Объект B (Конкурент / Оппонент):** `{self.bot_b_name}`  ",
            "",
            *(source_warnings + [""] if source_warnings else []),
            "---",
            "",
            "## 📊 Сравнительная матрица",
            "",
            f"| Метрика интерфейса | {self.bot_a_name} | {self.bot_b_name} | Лидер |",
            "|---|---|---|---|",
            f"| Всего экранов в структуре | {_fmt_metric(s_a)} | {_fmt_metric(s_b)} | — |",
            f"| Всего интерактивных действий | {_fmt_metric(b_a)} | {_fmt_metric(b_b)} | — |",
            f"| Тупиковые кнопки (Dead-ends) | {_fmt_metric(d_a)} | {_fmt_metric(d_b)} | {_leader(d_a, d_b)} (меньше = лучше) |",
            f"| Экраны без кнопки возврата | {_fmt_metric(m_a)} | {_fmt_metric(m_b)} | {_leader(m_a, m_b)} |",
            "",
            "---",
            "",
            "💡 *Для детального продуктового аудита с рекомендациями по улучшению воронки используйте сгенерированный файл `llm_prompt.md`.*",
        ]
        return "\n".join(lines)

    def export(self, output_dir: Path) -> Dict[str, Path]:
        """Saves comparison.md and llm_prompt.md into output_dir without extra user flags."""
        output_dir.mkdir(parents=True, exist_ok=True)
        comparison_path = output_dir / "comparison.md"
        prompt_path = output_dir / "llm_prompt.md"

        metrics_a, metrics_b = self._resolve_metrics()
        comp_text = self.build_comparison_markdown()
        screens_a = self._extract_export_screens(self.bot_a_data)
        screens_b = self._extract_export_screens(self.bot_b_data)
        prompt_text = generate_llm_benchmark_prompt(
            bot_a_name=self.bot_a_name,
            bot_a_metrics=metrics_a,
            bot_b_name=self.bot_b_name,
            bot_b_metrics=metrics_b,
            bot_a_screens=screens_a,
            bot_b_screens=screens_b,
            source_warnings=self._source_warnings(),
        )
        with _export_pair_lock(output_dir):
            _publish_export_pair(comparison_path, comp_text, prompt_path, prompt_text)

        return {
            "comparison": comparison_path,
            "llm_prompt": prompt_path,
        }
