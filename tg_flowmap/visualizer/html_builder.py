from __future__ import annotations

import html
import json
import re
from pathlib import Path

from tg_flowmap.core.fs_utils import atomic_write_text
from tg_flowmap.core.models import BotMap

_SCRIPT_TEMPLATES = (
    "viewer_format.js",
    "viewer_core.js",
    "viewer_layout.js",
    "viewer_layout_decks.js",
    "viewer_cards.js",
    "viewer_edges.js",
    "viewer_controls.js",
)


class HtmlVisualizer:
    def __init__(self, bot_map: BotMap):
        self.bot_map = bot_map
        self.templates_dir = Path(__file__).resolve().parent / "templates"

    def render(self, output_path: Path) -> None:
        """Renders an interactive, standalone single-file HTML visualization."""
        html_template_file = self.templates_dir / "viewer.html"
        css_file = self.templates_dir / "viewer.css"
        script_files = [self.templates_dir / name for name in _SCRIPT_TEMPLATES]

        missing = [path.name for path in script_files if not path.is_file()]
        if missing:
            raise FileNotFoundError(f"Required visualizer JS templates missing: {', '.join(missing)}")

        html_template = html_template_file.read_text(encoding="utf-8")
        css_content = css_file.read_text(encoding="utf-8")
        js_content = "\n".join(path.read_text(encoding="utf-8") for path in script_files)

        # Escape HTML-sensitive chars to prevent premature </script> / comment breakout in HTML5 parsers
        data_json = (
            json.dumps(self.bot_map.to_dict(), ensure_ascii=False)
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
        )

        coverage = [
            issue for issue in self.bot_map.issues
            if issue.issue_type in {"syntax_error", "directory_error", "no_sources", "incomplete_coverage"}
        ]
        notice = ""
        if coverage:
            items = "".join(
                f"<li>{html.escape(issue.source_file or '')} {html.escape(issue.message)}</li>"
                for issue in coverage
            )
            notice = (
                '<details class="coverage-notice"><summary>Карта неполная. Ошибок покрытия: '
                f'{len(coverage)}</summary><ul>{items}</ul></details>'
            )
        replacements = {
            "__COVERAGE_NOTICE__": notice,
            "/* __STYLES__ */": css_content,
            "/* __SCRIPTS__ */": js_content,
            "__DATA_JSON__": data_json,
        }
        # Replace only tokens in the original template; injected text may contain them literally.
        markers = re.compile("|".join(map(re.escape, replacements)))
        html_output = markers.sub(lambda match: replacements[match[0]], html_template)

        atomic_write_text(output_path, html_output)
