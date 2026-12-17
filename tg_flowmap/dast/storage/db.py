from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any

from tg_flowmap.dast.schema import MIGRATION_COLUMNS, SCHEMA


def _enable_wal(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("PRAGMA journal_mode=WAL").fetchone()
    except sqlite3.OperationalError as exc:
        error_name = getattr(exc, "sqlite_errorname", None)
        busy = error_name.startswith("SQLITE_BUSY") if error_name else str(exc) == "database is locked"
        if not busy:
            raise
        # Switching journal modes can report BUSY before SQLite's busy timeout.
        conn.execute("BEGIN EXCLUSIVE")
        conn.rollback()
        conn.execute("PRAGMA journal_mode=WAL").fetchone()


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _scrub_path_json(raw_json: str) -> str | None:
    try:
        steps = json.loads(raw_json)
    except (ValueError, TypeError):
        return None
    if not isinstance(steps, list):
        return None
    changed = False
    cleaned: list[Any] = []
    for step in steps:
        if isinstance(step, dict) and step.get("step_type") == "text":
            if "text" in step or step.get("action") != "manual answer: [скрыто]":
                redacted = {key: value for key, value in step.items() if key != "text"}
                redacted["action"] = "manual answer: [скрыто]"
                cleaned.append(redacted)
                changed = True
                continue
        cleaned.append(step)
    return json.dumps(cleaned, ensure_ascii=False) if changed else None


class Database:
    """Thread-safe SQLite connection manager with WAL, migrations, and BEGIN IMMEDIATE transactions."""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._tx_depth = 0
        self.conn = sqlite3.connect(
            str(self.db_path), check_same_thread=False, timeout=10.0, isolation_level=None
        )
        try:
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA busy_timeout=10000")
            _enable_wal(self.conn)
            self.conn.execute("PRAGMA foreign_keys=ON")
            with self.lock:
                # executescript commits any pending transaction before running its SQL.
                self.conn.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA}")
                self._add_missing_columns()
                self._scrub_legacy_route_secrets()
                self.conn.commit()
        except BaseException:
            self.conn.close()
            raise

    def _migrate(self) -> None:
        """Idempotently adds missing columns without modifying existing data."""
        with self.transaction():
            self._add_missing_columns()
            self._scrub_legacy_route_secrets()

    def _scrub_legacy_route_secrets(self) -> None:
        for table in ("routes", "frontier"):
            rows = self.conn.execute(
                f"SELECT id, path_json FROM {table} "
                "WHERE path_json LIKE '%\"step_type\"%' "
                "AND (path_json LIKE '%\"text\"%' OR path_json NOT LIKE '%manual answer: [скрыто]%')"
            ).fetchall()
            for row in rows:
                scrubbed = _scrub_path_json(row["path_json"])
                if scrubbed is not None:
                    self.conn.execute(f"UPDATE {table} SET path_json=? WHERE id=?", (scrubbed, row["id"]))

    def _add_missing_columns(self) -> None:
        for table, cols in MIGRATION_COLUMNS.items():
            existing = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for name, decl in cols.items():
                if name not in existing:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    def exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self.lock:
            if self._tx_depth > 0:
                return self.conn.execute(sql, params)
            try:
                cur = self.conn.execute(sql, params)
                self.conn.commit()
                return cur
            except BaseException:
                self.conn.rollback()
                raise

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, params).fetchall()

    def query_one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute(sql, params).fetchone()

    @contextmanager
    def transaction(self):
        """Executes a block inside `BEGIN IMMEDIATE ... COMMIT / ROLLBACK` with savepoint nesting."""
        with self.lock:
            depth = self._tx_depth
            if depth == 0:
                self.conn.execute("BEGIN IMMEDIATE")
                self._tx_depth = 1
                try:
                    yield self.conn
                except BaseException:
                    try:
                        self.conn.rollback()
                    except sqlite3.Error:
                        pass
                    raise
                else:
                    try:
                        self.conn.commit()
                    except BaseException:
                        try:
                            self.conn.rollback()
                        except sqlite3.Error:
                            pass
                        raise
                finally:
                    self._tx_depth = 0
            else:
                sp_name = f"sp_{depth}"
                self.conn.execute(f"SAVEPOINT {sp_name}")
                self._tx_depth = depth + 1
                try:
                    yield self.conn
                except BaseException:
                    try:
                        self.conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                        self.conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                    except sqlite3.Error:
                        pass
                    raise
                else:
                    try:
                        self.conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                    except BaseException:
                        try:
                            self.conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                            self.conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                        except sqlite3.Error:
                            pass
                        raise
                finally:
                    self._tx_depth = depth
