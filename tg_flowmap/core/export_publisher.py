"""Locked, rollback-safe publication of comparison report pairs."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from tg_flowmap.core.fs_utils import atomic_write_bytes, atomic_write_text

logger = logging.getLogger(__name__)
INCOMPLETE_EXPORT_MARKER = "comparison-export.incomplete"


def has_incomplete_export_marker(output_dir: Path) -> bool:
    """Returns True when an incomplete-export marker file is present in `output_dir`."""
    return (output_dir / INCOMPLETE_EXPORT_MARKER).exists()


@contextmanager
def export_pair_lock(output_dir: Path, timeout: float = 5.0) -> Iterator[None]:
    """Acquires an exclusive lockfile (storing PID metadata) protecting paired report writes."""
    output_dir.mkdir(parents=True, exist_ok=True)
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
        try:
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        finally:
            os.close(fd)
        yield
    finally:
        lock_path.unlink(missing_ok=True)


def _read_export_file(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def publish_export_pair(comparison: Path, comp_text: str, prompt: Path, prompt_text: str) -> None:
    """Atomically writes comparison and prompt files with rollback on partial failure."""
    marker = comparison.parent / INCOMPLETE_EXPORT_MARKER
    marked_before = marker.exists()
    if marked_before:
        logger.warning(
            "Обнаружен маркер незавершённого предыдущего экспорта %s; пара отчётов будет перезаписана.",
            marker,
        )
    previous = {path: _read_export_file(path) for path in (comparison, prompt)}

    atomic_write_bytes(
        marker,
        b"Export in progress or incomplete. Do not use the report pair until this file is gone.\n",
    )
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
                    path.unlink(missing_ok=True)
                else:
                    atomic_write_bytes(path, prior)
            if not marked_before:
                marker.unlink(missing_ok=True)
        except OSError as rollback_error:
            raise OSError(
                f"Export rollback failed; do not use the pair marked by {marker}"
            ) from rollback_error
        raise
    marker.unlink(missing_ok=True)


def export_report_pair(
    output_dir: Path,
    *,
    comparison_text: str,
    prompt_text: str,
) -> dict[str, Path]:
    """Locks `output_dir` and publishes `comparison.md` and `llm_prompt.md` as a pair."""
    output_dir.mkdir(parents=True, exist_ok=True)
    comparison_path = output_dir / "comparison.md"
    prompt_path = output_dir / "llm_prompt.md"
    with export_pair_lock(output_dir):
        publish_export_pair(comparison_path, comparison_text, prompt_path, prompt_text)
    return {
        "comparison": comparison_path,
        "llm_prompt": prompt_path,
    }
