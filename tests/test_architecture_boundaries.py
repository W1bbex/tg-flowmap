from __future__ import annotations

import ast
import importlib
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent.parent / "tg_flowmap"


def test_legacy_root_shims_removed():
    removed = [
        PKG_DIR / "models.py",
        PKG_DIR / "parser.py",
        PKG_DIR / "analyzer.py",
        PKG_DIR / "ast_evaluator.py",
        PKG_DIR / "emoji_fetcher.py",
        PKG_DIR / "visualizer.py",
        PKG_DIR / "visualizer" / "generator.py",
    ]
    present = [str(p.relative_to(PKG_DIR)) for p in removed if p.exists()]
    assert not present, f"Legacy root shims still exist: {present}"


def test_core_sast_dast_never_call_print():
    violations: list[str] = []
    for sub in ("core", "sast", "dast"):
        for py_file in sorted((PKG_DIR / sub).rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
                    violations.append(f"{py_file.relative_to(PKG_DIR)}:{node.lineno}")
    assert not violations, f"Disallowed print() calls in core/sast/dast: {violations}"


def test_dast_reports_and_comparison_never_use_raw_state_query():
    forbidden_attrs = {"_query", "_query_one", "_exec"}
    targets = [
        PKG_DIR / "dast" / "reports.py",
        PKG_DIR / "dast" / "comparison.py",
        PKG_DIR / "dast" / "map_render.py",
        PKG_DIR / "dast" / "report_formatters.py",
    ]
    violations: list[str] = []
    for py_file in targets:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in forbidden_attrs:
                violations.append(f"{py_file.relative_to(PKG_DIR)}:{node.lineno} -> .{node.attr}")
    assert not violations, f"Raw SQL access outside storage repos: {violations}"


def test_crawler_recovery_mixin_removed():
    from tg_flowmap.dast.crawler import BotCrawler

    assert not (PKG_DIR / "dast" / "crawler_recovery.py").exists()
    try:
        importlib.import_module("tg_flowmap.dast.crawler_recovery")
        raised = False
    except ModuleNotFoundError:
        raised = True
    assert raised
    assert "CrawlerRecoveryMixin" not in [cls.__name__ for cls in BotCrawler.__mro__]


def test_core_package_has_no_sast_or_dast_imports():
    """Verify tg_flowmap.core never imports upper-layer sast or dast packages."""
    core_dir = PKG_DIR / "core"
    violations: list[str] = []
    for py_file in sorted(core_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith(("tg_flowmap.sast", "tg_flowmap.dast")):
                        violations.append(f"{py_file.name}:{node.lineno} imports {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith(("tg_flowmap.sast", "tg_flowmap.dast")) or (
                    node.level >= 2 and node.module.split(".")[0] in {"sast", "dast"}
                ):
                    violations.append(f"{py_file.name}:{node.lineno} imports {node.module}")
    assert violations == []


def test_gitignore_protects_telethon_sessions():
    """Verifies that .gitignore explicitly protects session files."""
    gitignore_text = (PKG_DIR.parent / ".gitignore").read_text(encoding="utf-8")
    assert "*.session" in gitignore_text
    assert "*.session-journal" in gitignore_text
