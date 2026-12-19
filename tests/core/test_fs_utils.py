"""Tests for filesystem helpers in `tg_flowmap.core.fs_utils`."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tg_flowmap.core.fs_utils import atomic_write_bytes, atomic_write_text, safe_bot_slug, truncate_utf8_bytes


def test_safe_bot_slug_and_truncate_utf8_bounds() -> None:
    assert safe_bot_slug("@my.cool/bot!") == "my_cool_bot_"
    assert safe_bot_slug("@@@") == "bot"
    assert truncate_utf8_bytes("Привет", 0) == ""
    assert truncate_utf8_bytes("Привет", -5) == ""
    truncated = truncate_utf8_bytes("Привет", 5)
    assert len(truncated.encode("utf-8")) <= 5
    assert truncated == "Пр"


def test_atomic_write_bytes_cleans_temp_file_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "report.txt"
    target.write_text("old", encoding="utf-8")

    def boom(_src: str | os.PathLike[str], _dst: str | os.PathLike[str]) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="replace failed"):
        atomic_write_text(target, "new")

    assert target.read_text(encoding="utf-8") == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["report.txt"]


def test_atomic_write_bytes_writes_and_replaces(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "payload.bin"
    atomic_write_bytes(target, b"hello")
    assert target.read_bytes() == b"hello"
