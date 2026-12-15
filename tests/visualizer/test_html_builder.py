from pathlib import Path

from tg_flowmap.core.models import BotMap, Issue
from tg_flowmap.visualizer.html_builder import HtmlVisualizer


def test_coverage_notice_keeps_template_markers_literal(tmp_path: Path) -> None:
    issue = Issue(
        severity="warning",
        issue_type="incomplete_coverage",
        message="Partial <coverage> & __COVERAGE_NOTICE__",
        source_file="demo__DATA_JSON__.py /* __SCRIPTS__ */ /* __STYLES__ */",
    )
    output = tmp_path / "map.html"
    HtmlVisualizer(BotMap(issues=[issue])).render(output)
    page = output.read_text(encoding="utf-8")

    assert (
        "<li>demo__DATA_JSON__.py /* __SCRIPTS__ */ /* __STYLES__ */ "
        "Partial &lt;coverage&gt; &amp; __COVERAGE_NOTICE__</li>"
    ) in page
