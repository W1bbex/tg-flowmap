from __future__ import annotations

from contextlib import contextmanager
import logging
import os
from pathlib import Path
import time
from typing import Any, Dict, Iterator

from tg_flowmap.core.comparison_metrics import (
    collect_dast_schema_warnings,
    count_dast_buttons as count_dast_buttons,
    extract_metrics_from_bot_map,
    extract_metrics_from_dast,
    extract_metrics_from_dast_graph,
    extract_snapshot_metrics,
)
from tg_flowmap.core.fs_utils import atomic_write_bytes, atomic_write_text
from tg_flowmap.core.llm_exporter import generate_llm_benchmark_prompt

logger = logging.getLogger(__name__)
INCOMPLETE_EXPORT_MARKER = "comparison-export.incomplete"


def has_incomplete_export_marker(output_dir: Path) -> bool:
    return (output_dir / INCOMPLETE_EXPORT_MARKER).exists()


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
    marker = comparison.parent / INCOMPLETE_EXPORT_MARKER
    marked_before = marker.exists()
    if marked_before:
        logger.warning(
            "Обнаружен маркер незавершённого предыдущего экспорта %s; пара отчётов будет перезаписана.",
            marker,
        )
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


_CRAWL_COUNT_NOTES = (
    ("frontier_remaining", "осталось в очереди: {value}"),
    ("unreachable_stale_actions", "потерянные маршруты (stale), пропущено действий: {value}"),
    ("exhausted_actions", "исчерпаны повторы действий: {value}"),
)


def _format_sast_warnings(name: str, data: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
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

    schema_warns = list(data.get("schema_warnings") or []) or collect_dast_schema_warnings(data)
    for sw in dict.fromkeys(schema_warns):
        warnings.append(f"> Некорректная схема снимка {name}: {sw}")
    if data.get("fallback_snapshot"):
        warnings.append(f"> Для {name} использован снимок из резервного каталога `{data['fallback_snapshot']}`.")
    return warnings


def _format_crawl_meta_notes(crawl_meta: dict[str, Any]) -> list[str]:
    notes: list[str] = []
    if crawl_meta.get("run_started") is False:
        notes.append("новый обход не запускался")
    for key, template in _CRAWL_COUNT_NOTES:
        value = crawl_meta.get(key)
        if type(value) is int and value > 0:
            notes.append(template.format(value=value))
    depth_limited = crawl_meta.get("depth_limited_actions")
    limit_reason = crawl_meta.get("limit_reason")
    if type(depth_limited) is int and depth_limited > 0:
        notes.append(f"ограничено по глубине (max_depth), пропущено действий: {depth_limited}")
    elif limit_reason == "max_depth":
        notes.append("ограничено по глубине (max_depth)")
    elif limit_reason in ("max_actions_per_bot", "max_restarts_per_bot"):
        notes.append(f"сработал лимит ({limit_reason})")
    return notes


def _format_crawl_meta_warning(name: str, crawl_meta: Any) -> str | None:
    if not isinstance(crawl_meta, dict):
        return None
    complete = crawl_meta.get("complete")
    if not isinstance(complete, bool):
        complete = None
    if complete is None:
        return f"> Полнота DAST-снимка {name} неизвестна (в graph.json отсутствует статус обхода)."
    if complete is False:
        status = crawl_meta.get("status") or "unknown"
        notes = _format_crawl_meta_notes(crawl_meta)
        extra = f", {', '.join(notes)}" if notes else ""
        return f"> Неполный DAST-снимок {name} — статус обхода: {status}{extra}."
    return None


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

    extract_metrics_from_bot_map = staticmethod(extract_metrics_from_bot_map)
    extract_metrics_from_dast = staticmethod(extract_metrics_from_dast)
    extract_metrics_from_dast_graph = staticmethod(extract_metrics_from_dast_graph)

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
        def resolve(data: Any) -> dict[str, Any]:
            return extract_snapshot_metrics(
                data,
                bot_map_extractor=self.extract_metrics_from_bot_map,
                dast_extractor=self.extract_metrics_from_dast,
            )

        return resolve(self.bot_a_data), resolve(self.bot_b_data)

    def _source_warnings(self) -> list[str]:
        warnings: list[str] = []
        for name, raw_data in ((self.bot_a_name, self.bot_a_data), (self.bot_b_name, self.bot_b_data)):
            data = raw_data if isinstance(raw_data, dict) else {"issues": getattr(raw_data, "issues", [])}
            warnings.extend(_format_sast_warnings(name, data))
            crawl_warning = _format_crawl_meta_warning(name, data.get("crawl_meta"))
            if crawl_warning is not None:
                warnings.append(crawl_warning)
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
