from __future__ import annotations

import json
from typing import Any

from tg_flowmap.dast.storage.db import Database, utcnow
from tg_flowmap.dast.tl_serial import clean


def _route_path_json(path: list[dict[str, Any]]) -> str:
    # Old routes can be extended in memory. Do not copy their secrets to new rows.
    redacted = [
        {key: value for key, value in step.items() if key != "text"}
        if step.get("step_type") == "text"
        else step
        for step in path
    ]
    return json.dumps(redacted, ensure_ascii=False)


class NavigationRepository:
    """Repository for graph edges, routes, frontier queue, progress, metrics, timeline, and errors."""

    def __init__(self, db: Database):
        self._db = db

    def upsert_graph_edge(self, bot: str, edge: dict[str, Any]) -> None:
        self._db.exec(
            """
            INSERT INTO graph_edges(
                bot, source_screen_id, action_id, destination_screen_id,
                result_type, observations_count, success_count, failure_count,
                confidence, is_stable, first_observed_at, last_observed_at, last_success_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(bot, source_screen_id, action_id, destination_screen_id)
            DO UPDATE SET
                result_type=excluded.result_type,
                observations_count=excluded.observations_count,
                success_count=excluded.success_count,
                failure_count=excluded.failure_count,
                confidence=excluded.confidence,
                is_stable=excluded.is_stable,
                last_observed_at=excluded.last_observed_at,
                last_success_at=excluded.last_success_at
            """,
            (
                bot,
                edge["source_screen_id"],
                edge["action_id"],
                edge["destination_screen_id"],
                edge.get("result_type") or "edit",
                int(edge["observations_count"]) if edge.get("observations_count") is not None else 1,
                int(edge["success_count"]) if edge.get("success_count") is not None else 1,
                int(edge["failure_count"]) if edge.get("failure_count") is not None else 0,
                float(edge["confidence"]) if edge.get("confidence") is not None else 1.0,
                int(edge["is_stable"]) if edge.get("is_stable") is not None else 1,
                edge.get("first_observed_at") or utcnow(),
                edge.get("last_observed_at") or utcnow(),
                edge.get("last_success_at"),
            ),
        )

    def graph_edges_all(self, bot: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.query("SELECT * FROM graph_edges WHERE bot=? ORDER BY id", (bot,))]

    def delete_graph_edge(
        self,
        bot: str,
        source_screen_id: str,
        action_id: str,
        destination_screen_id: str,
    ) -> int:
        cur = self._db.exec(
            "DELETE FROM graph_edges WHERE bot=? AND source_screen_id=? AND action_id=? AND destination_screen_id=?",
            (bot, source_screen_id, action_id, destination_screen_id),
        )
        return cur.rowcount

    def metric_incr(self, bot: str, key: str, delta: int = 1) -> int:
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO metrics(bot, key, value, updated_at)
                VALUES(?,?,?,?)
                ON CONFLICT(bot, key) DO UPDATE SET
                    value = value + excluded.value,
                    updated_at = excluded.updated_at
                """,
                (bot, key, delta, utcnow()),
            )
            row = conn.execute("SELECT value FROM metrics WHERE bot=? AND key=?", (bot, key)).fetchone()
            return int(row["value"]) if row else delta

    def metric_set(self, bot: str, key: str, value: int) -> None:
        self._db.exec(
            """
            INSERT INTO metrics(bot, key, value, updated_at)
            VALUES(?,?,?,?)
            ON CONFLICT(bot, key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (bot, key, value, utcnow()),
        )

    def metric_get(self, bot: str, key: str, default: int = 0) -> int:
        row = self._db.query_one("SELECT value FROM metrics WHERE bot=? AND key=?", (bot, key))
        val = row["value"] if row else None
        return int(val) if val is not None else default

    def metrics_all(self, bot: str) -> dict[str, int]:
        rows = self._db.query("SELECT key, value FROM metrics WHERE bot=?", (bot,))
        return {r["key"]: int(r["value"]) for r in rows if r["value"] is not None}

    def upsert_route(
        self,
        bot: str,
        route_id: str,
        route_fp: str,
        parent_route: str | None,
        screen_id: str,
        path: list[dict[str, Any]],
        depth: int,
    ) -> tuple[str, bool]:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT route_id FROM routes WHERE bot=? AND route_fingerprint=?",
                (bot, route_fp),
            ).fetchone()
            if row:
                return row["route_id"], False
            conn.execute(
                "INSERT INTO routes(bot, route_id, route_fingerprint, parent_route, "
                "screen_id, path_json, depth, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (bot, route_id, route_fp, parent_route, screen_id, _route_path_json(path), depth, utcnow()),
            )
            return route_id, True

    def mark_route_stale(self, bot: str, route_id: str) -> None:
        self._db.exec("UPDATE routes SET status='stale' WHERE bot=? AND route_id=?", (bot, route_id))

    def delete_route(self, bot: str, route_id: str) -> int:
        cur = self._db.exec("DELETE FROM routes WHERE bot=? AND route_id=?", (bot, route_id))
        return cur.rowcount

    def routes_all(self, bot: str) -> list[dict[str, Any]]:
        rows = [dict(r) for r in self._db.query("SELECT * FROM routes WHERE bot=? ORDER BY depth, id", (bot,))]
        for r in rows:
            r["path"] = json.loads(r.pop("path_json") or "[]")
        return rows

    def push_frontier(
        self,
        bot: str,
        route_id: str,
        screen_id: str,
        path: list[dict[str, Any]],
        depth: int,
    ) -> None:
        self._db.exec(
            "INSERT INTO frontier(bot, route_id, screen_id, path_json, depth, status, "
            "created_at) VALUES(?,?,?,?,?,'pending',?)",
            (bot, route_id, screen_id, _route_path_json(path), depth, utcnow()),
        )

    def pop_frontier(self, bot: str) -> dict[str, Any] | None:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM frontier WHERE bot=? AND status='pending' "
                "ORDER BY depth DESC, id ASC LIMIT 1",
                (bot,),
            ).fetchone()
            if not row:
                return None
            conn.execute("UPDATE frontier SET status='running', taken_at=? WHERE id=?", (utcnow(), row["id"]))
        d = dict(row)
        d["path"] = json.loads(d.pop("path_json") or "[]")
        return d

    def requeue_frontier(self, frontier_id: int) -> None:
        self._db.exec("UPDATE frontier SET status='pending', taken_at=NULL WHERE id=?", (frontier_id,))

    def finish_frontier(self, frontier_id: int, status: str = "done") -> None:
        self._db.exec("UPDATE frontier SET status=? WHERE id=?", (status, frontier_id))

    def frontier_pending_count(self, bot: str) -> int:
        row = self._db.query_one("SELECT COUNT(*) AS c FROM frontier WHERE bot=? AND status='pending'", (bot,))
        return row["c"] if row else 0

    def frontier_active_count(self, bot: str) -> int:
        row = self._db.query_one(
            "SELECT COUNT(*) AS c FROM frontier WHERE bot=? AND status IN ('pending','running')",
            (bot,),
        )
        return row["c"] if row else 0

    def requeue_running_frontier(self, bot: str) -> int:
        cur = self._db.exec(
            "UPDATE frontier SET status='pending', taken_at=NULL WHERE bot=? AND status='running'",
            (bot,),
        )
        return cur.rowcount

    def progress_get(self, bot: str, key: str, default: str = "0") -> str:
        row = self._db.query_one("SELECT value FROM scan_progress WHERE bot=? AND key=?", (bot, key))
        val = row["value"] if row else None
        return str(val) if val is not None else default

    def progress_set(self, bot: str, key: str, value: str) -> None:
        self._db.exec(
            "INSERT INTO scan_progress(bot, key, value) VALUES(?,?,?) "
            "ON CONFLICT(bot, key) DO UPDATE SET value=excluded.value",
            (bot, key, value),
        )

    def progress_incr(self, bot: str, key: str, by: int = 1) -> int:
        with self._db.transaction() as conn:
            row = conn.execute("SELECT value FROM scan_progress WHERE bot=? AND key=?", (bot, key)).fetchone()
            cur_val = row["value"] if row else None
            new = (int(cur_val) if cur_val is not None else 0) + by
            conn.execute(
                "INSERT INTO scan_progress(bot, key, value) VALUES(?,?,?) "
                "ON CONFLICT(bot, key) DO UPDATE SET value=excluded.value",
                (bot, key, str(new)),
            )
        return new

    def timeline_create(self, action_id: str, bot: str, action: str, payload: dict[str, Any]) -> None:
        self._db.exec(
            "INSERT INTO timeline(action_id, bot, ts, action, status, payload_json) VALUES(?,?,?,?, 'pending', ?)",
            (action_id, bot, utcnow(), action, json.dumps(clean(payload), ensure_ascii=False)),
        )

    def timeline_update(
        self,
        action_id: str,
        status: str,
        duration_ms: int | None = None,
        error: str | None = None,
    ) -> None:
        self._db.exec(
            "UPDATE timeline SET status=?, duration_ms=COALESCE(?, duration_ms), "
            "error=COALESCE(?, error) WHERE id=(SELECT id FROM timeline "
            "WHERE action_id=? ORDER BY id DESC LIMIT 1)",
            (status, duration_ms, error, action_id),
        )

    def mark_stale_pending(self, bot: str) -> int:
        cur = self._db.exec(
            "UPDATE timeline SET status='interrupted', error='interrupted by restart' "
            "WHERE bot=? AND status='pending'",
            (bot,),
        )
        return cur.rowcount

    def timeline_all(self, bot: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.query("SELECT * FROM timeline WHERE bot=? ORDER BY id", (bot,))]

    def errors_add(self, bot: str, kind: str, message: str, context: str = "") -> None:
        self._db.exec(
            "INSERT INTO errors(bot, ts, kind, message, context) VALUES(?,?,?,?,?)",
            (bot, utcnow(), kind, message, context),
        )

    def errors_list(self, bot: str, limit: int = 50) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.query("SELECT * FROM errors WHERE bot=? ORDER BY id DESC LIMIT ?", (bot, limit))]
