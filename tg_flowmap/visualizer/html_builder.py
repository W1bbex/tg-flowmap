from __future__ import annotations

import json
from pathlib import Path

from tg_flowmap.core.fs_utils import atomic_write_text
from tg_flowmap.core.models import BotMap


class HtmlVisualizer:
    def __init__(self, bot_map: BotMap):
        self.bot_map = bot_map
        self.templates_dir = Path(__file__).resolve().parent / "templates"

    def render(self, output_path: Path) -> None:
        """Renders an interactive, standalone single-file HTML visualization."""
        html_template_file = self.templates_dir / "viewer.html"
        css_file = self.templates_dir / "viewer.css"
        core_js_file = self.templates_dir / "viewer_core.js"
        ui_js_file = self.templates_dir / "viewer_ui.js"

        if not core_js_file.is_file() or not ui_js_file.is_file():
            missing = [p.name for p in (core_js_file, ui_js_file) if not p.is_file()]
            raise FileNotFoundError(f"Required visualizer JS templates missing: {', '.join(missing)}")

        html_template = html_template_file.read_text(encoding="utf-8")
        css_content = css_file.read_text(encoding="utf-8")
        js_content = f"{core_js_file.read_text(encoding='utf-8')}\n{ui_js_file.read_text(encoding='utf-8')}"

        # Escape HTML-sensitive chars to prevent premature </script> / comment breakout in HTML5 parsers
        data_json = (
            json.dumps(self.bot_map.to_dict(), ensure_ascii=False)
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
        )

        # Inject styles and scripts into the template first, then inject serialized data JSON
        html_output = html_template.replace("/* __STYLES__ */", css_content)
        html_output = html_output.replace("/* __SCRIPTS__ */", js_content)
        html_output = html_output.replace("__DATA_JSON__", data_json)

        atomic_write_text(output_path, html_output)
