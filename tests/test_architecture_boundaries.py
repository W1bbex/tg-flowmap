from __future__ import annotations

import ast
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


def test_no_cross_module_private_imports():
    """Verify modules never import private underscore symbols across module boundaries."""
    violations: list[str] = []
    for py_file in sorted(PKG_DIR.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            mod = node.module or ""
            if node.level == 0 and not mod.startswith("tg_flowmap"):
                continue
            for alias in node.names:
                name = alias.name
                is_dunder = name.startswith("__") and name.endswith("__")
                if name.startswith("_") and not is_dunder:
                    rel = py_file.relative_to(PKG_DIR)
                    violations.append(f"{rel}:{node.lineno}: from {mod} import {name}")
    assert not violations, f"Disallowed cross-module private imports: {violations}"


def test_python_modules_within_size_limit():
    """Keep Python modules focused and bounded at <= 500 LOC."""
    max_loc = 500
    oversized: list[str] = []
    for py_file in sorted(PKG_DIR.rglob("*.py")):
        loc = len(py_file.read_text(encoding="utf-8").splitlines())
        if loc > max_loc:
            oversized.append(f"{py_file.relative_to(PKG_DIR)} ({loc} LOC > {max_loc})")
    assert not oversized, f"Oversized Python modules detected: {oversized}"


def test_dast_observer_does_not_import_alt_branch_prober():
    """Keep ScreenObserver decoupled from AltBranchProber (including TYPE_CHECKING)."""
    observer_path = PKG_DIR / "dast" / "observer.py"
    tree = ast.parse(observer_path.read_text(encoding="utf-8"), filename=str(observer_path))
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("alt_branch_prober"):
            violations.append(f"observer.py:{node.lineno} imports {node.module}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if "alt_branch_prober" in alias.name:
                    violations.append(f"observer.py:{node.lineno} imports {alias.name}")
    assert not violations, f"Unexpected observer -> alt_branch_prober imports: {violations}"


ROOT_DIR = PKG_DIR.parent
ENV_READ_ALLOWLIST: frozenset[str] = frozenset({"tg_flowmap/core/env.py"})
# Ratchet: pre-existing legacy debt (shrink-only)
LEGACY_ENV_READ_ALLOWLIST: frozenset[str] = frozenset({"tg_flowmap/dast/auth.py"})


def test_env_reads_confined_to_config() -> None:
    """Restrict os.environ/os.getenv reads to dedicated env/config module."""
    allowed = ENV_READ_ALLOWLIST | LEGACY_ENV_READ_ALLOWLIST
    violations: list[str] = []
    for py_file in sorted(PKG_DIR.rglob("*.py")):
        rel = py_file.relative_to(ROOT_DIR).as_posix()
        if rel in allowed:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "os"
                and node.attr in {"environ", "getenv"}
            ):
                violations.append(f"{rel}:{node.lineno} uses os.{node.attr}")
    assert not violations, f"os.environ/getenv outside config: {violations}"


def test_no_unittest_testcase_in_tests() -> None:
    """Enforce pure pytest tests without unittest.TestCase subclasses."""
    tests_dir = ROOT_DIR / "tests"
    violations: list[str] = []
    for py_file in sorted(tests_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for base in node.bases:
                    base_name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
                    if base_name == "TestCase":
                        rel = py_file.relative_to(ROOT_DIR).as_posix()
                        violations.append(f"{rel}:{node.lineno} {node.name}")
    assert not violations, f"Use pure pytest instead of unittest.TestCase: {violations}"
