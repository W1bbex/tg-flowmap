from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

from tg_flowmap.core.fs_utils import atomic_write_text
from tg_flowmap.core.llm_exporter import generate_llm_benchmark_prompt


def count_dast_buttons(nodes: list[dict], edges: list) -> int:
    """Counts edges as a fallback for graphs saved without button metadata."""
    if any("buttons" in node for node in nodes):
        return sum(len(node.get("buttons") or []) for node in nodes)
    return len(edges)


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
        self.bot_a_name = bot_a_name
        self.bot_a_data = bot_a_data
        self.bot_b_name = bot_b_name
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
            nodes = bot_map.get("nodes", {})
            issues = bot_map.get("issues", [])
            screens_count = len(nodes)
            node_iterable = nodes.values() if isinstance(nodes, dict) else (nodes if isinstance(nodes, list) else [])
            buttons_count = sum(
                sum(len(row) for row in (n.get("keyboard") or {}).get("rows", []))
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
        summary = dast_summary.get("summary", dast_summary) if isinstance(dast_summary, dict) else {}
        return {
            "screens_count": summary.get("screens_count", summary.get("total_screens", summary.get("screens", 0))),
            "buttons_count": summary.get("buttons_count", summary.get("total_buttons", summary.get("buttons", 0))),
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
        summary = data.get("summary") or {}
        return {
            "screens_count": len(nodes),
            "buttons_count": count_dast_buttons(nodes, edges),
            "dead_ends": summary.get("dead_ends"),
            "missing_back": summary.get("missing_back"),
            "max_depth": summary.get("max_depth"),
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
        def _extract(data: Any) -> Dict[str, Any]:
            if isinstance(data, dict):
                if "metrics" in data and isinstance(data["metrics"], dict):
                    return data["metrics"]
                if "summary" in data and isinstance(data["summary"], dict):
                    return self.extract_metrics_from_dast(data["summary"])
                if "nodes" in data:
                    if isinstance(data["nodes"], list):
                        return self._extract_metrics_from_dast_graph(data)
                    return self.extract_metrics_from_bot_map(data)
                if isinstance(data.get("screens"), list):
                    return self._extract_metrics_from_dast_graph(data)
                if isinstance(data.get("screens"), dict):
                    return self.extract_metrics_from_bot_map({"nodes": data["screens"]})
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
            if isinstance(data, dict) and data.get("skipped_files"):
                warnings.append(f"> Неполный анализ {name} — пропущено файлов: {data['skipped_files']}.")
        return warnings

    def build_comparison_markdown(self) -> str:
        metrics_a, metrics_b = self._resolve_metrics()
        source_warnings = self._source_warnings()

        def _fmt_metric(val: Any) -> str:
            return "не измерено" if val is None else str(val)

        def _leader(val_a: Any, val_b: Any, lower_is_better: bool = False) -> str:
            if val_a is None or val_b is None:
                return "— (не измерено)"
            try:
                v_a = float(val_a)
                v_b = float(val_b)
                if v_a == v_b:
                    return "Ничья"
                if lower_is_better:
                    return self.bot_a_name if v_a < v_b else self.bot_b_name
                return self.bot_a_name if v_a > v_b else self.bot_b_name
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
            f"| Всего экранов в структуре | {_fmt_metric(s_a)} | {_fmt_metric(s_b)} | {_leader(s_a, s_b)} |",
            f"| Всего интерактивных действий | {_fmt_metric(b_a)} | {_fmt_metric(b_b)} | {_leader(b_a, b_b)} |",
            f"| Тупиковые экраны (Dead-ends) | {_fmt_metric(d_a)} | {_fmt_metric(d_b)} | {_leader(d_a, d_b, lower_is_better=True)} (меньше = лучше) |",
            f"| Экраны без кнопки возврата | {_fmt_metric(m_a)} | {_fmt_metric(m_b)} | {_leader(m_a, m_b, lower_is_better=True)} |",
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
        atomic_write_text(comparison_path, comp_text)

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
        atomic_write_text(prompt_path, prompt_text)

        return {
            "comparison": comparison_path,
            "llm_prompt": prompt_path,
        }
