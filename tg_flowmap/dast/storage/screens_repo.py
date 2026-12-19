from __future__ import annotations

import json
import sqlite3
from collections import defaultdict

from tg_flowmap.dast.models import MessageCapture
from tg_flowmap.dast.storage.db import Database, require_lastrowid, utcnow


def upsert_emoji_in_tx(
    conn: sqlite3.Connection,
    bot: str,
    document_id: str,
    message_id: int | None,
    symbol: str | None,
    message_rowid: int | None = None,
    utf16_offset: int | None = None,
    order_index: int | None = None,
    context: str = "button",
) -> None:
    conn.execute(
        "INSERT INTO emoji_documents(document_id, first_seen_at, example_symbol) "
        "VALUES(?,?,?) ON CONFLICT(document_id) DO NOTHING",
        (document_id, utcnow(), symbol),
    )
    existing = conn.execute(
        "SELECT 1 FROM emoji_occurrences "
        "WHERE bot=? AND document_id=? AND message_rowid IS ? AND message_id IS ? "
        "AND utf16_offset IS ? AND order_index IS ? AND context IS ? LIMIT 1",
        (bot, document_id, message_rowid, message_id, utf16_offset, order_index, context),
    ).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO emoji_occurrences(bot, document_id, message_rowid, "
            "message_id, utf16_offset, order_index, symbol, context) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (bot, document_id, message_rowid, message_id, utf16_offset, order_index, symbol, context),
        )


class ScreensRepository:
    """Repository for bots, screens, messages, entities, media, and emoji occurrences."""

    def __init__(self, db: Database):
        self._db = db

    def register_bot(self, username: str, chat_id: int | None = None) -> None:
        with self._db.transaction() as conn:
            if chat_id is not None:
                row = conn.execute("SELECT chat_id FROM bots WHERE username=?", (username,)).fetchone()
                if row is not None and row["chat_id"] is not None and int(row["chat_id"]) != int(chat_id):
                    raise ValueError(
                        f"Бот {username} уже привязан к другому chat_id ({row['chat_id']} != {chat_id}); "
                        "сбросьте состояние бота перед сменой владельца."
                    )
            conn.execute(
                "INSERT INTO bots(username, chat_id) VALUES(?,?) "
                "ON CONFLICT(username) DO UPDATE SET chat_id=COALESCE(excluded.chat_id, chat_id)",
                (username, chat_id),
            )

    def set_bot_status(self, username: str, status: str, error: str | None = None) -> None:
        ts = utcnow()
        started = ts if status == "running" else None
        finished = ts if status in ("done", "error", "paused", "limit_reached") else None
        finished_sql = "NULL" if status == "running" else "COALESCE(excluded.finished_at, bots.finished_at)"
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO bots(username, status, started_at, finished_at, error) "
                "VALUES(?,?,?,?,?) ON CONFLICT(username) DO UPDATE SET "
                "status=excluded.status, error=excluded.error, "
                "started_at=COALESCE(excluded.started_at, bots.started_at), "
                f"finished_at={finished_sql}",
                (username, status, started, finished, error),
            )

    def bot_info(self, username: str) -> dict | None:
        row = self._db.query_one("SELECT * FROM bots WHERE username=?", (username,))
        return dict(row) if row else None

    def list_bots(self) -> list[dict]:
        return [dict(r) for r in self._db.query("SELECT * FROM bots ORDER BY username")]

    def reset_bot(self, username: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM entities WHERE message_rowid IN (SELECT id FROM messages WHERE bot=?)",
                (username,),
            )
            conn.execute(
                "DELETE FROM media WHERE message_rowid IN (SELECT id FROM messages WHERE bot=?)",
                (username,),
            )
            conn.execute(
                "DELETE FROM callbacks WHERE button_rowid IN (SELECT id FROM buttons WHERE bot=?)",
                (username,),
            )
            for table in (
                "emoji_occurrences",
                "transitions",
                "buttons",
                "routes",
                "frontier",
                "scan_progress",
                "timeline",
                "errors",
                "messages",
                "screens",
                "stable_actions",
                "button_instances",
                "graph_edges",
                "metrics",
            ):
                conn.execute(f"DELETE FROM {table} WHERE bot=?", (username,))
            conn.execute(
                "UPDATE bots SET status='new', actions_count=0, restarts=0, "
                "started_at=NULL, finished_at=NULL, error=NULL WHERE username=?",
                (username,),
            )

    def upsert_screen(
        self,
        bot: str,
        screen_id: str,
        fingerprint: str,
        depth: int,
        text_norm: str,
        requires_input: bool = False,
    ) -> tuple[int, bool]:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT id, depth_min FROM screens WHERE bot=? AND fingerprint=?",
                (bot, fingerprint),
            ).fetchone()
            if row:
                if row["depth_min"] is None or depth < row["depth_min"]:
                    conn.execute(
                        "UPDATE screens SET depth_min=? WHERE id=?",
                        (depth, row["id"]),
                    )
                return row["id"], False
            cur = conn.execute(
                "INSERT INTO screens(bot, screen_id, fingerprint, depth_min, "
                "text_norm, requires_input, created_at) VALUES(?,?,?,?,?,?,?)",
                (bot, screen_id, fingerprint, depth, text_norm, int(requires_input), utcnow()),
            )
            return require_lastrowid(cur), True

    def get_screen_by_fp(self, bot: str, fingerprint: str) -> sqlite3.Row | None:
        return self._db.query_one(
            "SELECT * FROM screens WHERE bot=? AND fingerprint=?", (bot, fingerprint)
        )

    def get_screen(self, bot: str, screen_id: str) -> sqlite3.Row | None:
        return self._db.query_one(
            "SELECT * FROM screens WHERE bot=? AND screen_id=?", (bot, screen_id)
        )

    def set_screen_requires_input(self, bot: str, screen_id: str, value: bool = True) -> None:
        self._db.exec(
            "UPDATE screens SET requires_input=? WHERE bot=? AND screen_id=?",
            (int(value), bot, screen_id),
        )

    def screens_all(self, bot: str) -> list[dict]:
        return [
            dict(r)
            for r in self._db.query("SELECT * FROM screens WHERE bot=? ORDER BY depth_min, id", (bot,))
        ]

    def next_message_version(self, bot: str, chat_id: int, message_id: int) -> int:
        row = self._db.query_one(
            "SELECT MAX(version) AS v FROM messages WHERE bot=? AND chat_id=? AND message_id=?",
            (bot, chat_id, message_id),
        )
        return ((row["v"] if row is not None else None) or 0) + 1

    def insert_message(self, cap: MessageCapture, screen_id: str | None) -> int:
        for attempt in (1, 2):
            try:
                with self._db.transaction() as conn:
                    if cap.version is None or attempt == 2:
                        row = conn.execute(
                            "SELECT COALESCE(MAX(version),0)+1 AS v FROM messages "
                            "WHERE bot=? AND chat_id=? AND message_id=?",
                            (cap.bot, cap.chat_id, cap.message_id),
                        ).fetchone()
                        cap.version = row["v"]
                    cur = conn.execute(
                        "INSERT INTO messages(bot, chat_id, message_id, version, "
                        "event_type, captured_at, screen_id, raw_text, html, date, "
                        "edit_date, reply_to_msg_id, has_force_reply, emojis_json) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            cap.bot,
                            cap.chat_id,
                            cap.message_id,
                            cap.version,
                            cap.event_type,
                            cap.captured_at,
                            screen_id,
                            cap.raw_text,
                            cap.html,
                            cap.date,
                            cap.edit_date,
                            cap.reply_to_msg_id,
                            int(cap.has_force_reply),
                            json.dumps(cap.emojis, ensure_ascii=False),
                        ),
                    )
                    rowid = require_lastrowid(cur)
                    for e in cap.entities:
                        conn.execute(
                            "INSERT INTO entities(message_rowid, type, offset, length, "
                            "url, language, document_id, is_premium, utf16_offset, "
                            "order_index, symbol, collapsed) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                rowid,
                                e.type,
                                e.offset,
                                e.length,
                                e.url,
                                e.language,
                                str(e.document_id) if e.document_id is not None else None,
                                int(e.is_premium),
                                e.offset,
                                e.order_index,
                                e.symbol,
                                int(getattr(e, "collapsed", False)),
                            ),
                        )
                    media_ref = None
                    for m in cap.media:
                        mcur = conn.execute(
                            "INSERT INTO media(bot, message_rowid, kind, tg_id, size, "
                            "file_path, caption, has_caption_entities) VALUES(?,?,?,?,?,?,?,?)",
                            (
                                cap.bot,
                                rowid,
                                m.kind,
                                m.tg_id,
                                m.size,
                                m.file_path,
                                m.caption,
                                int(m.has_caption_entities),
                            ),
                        )
                        media_ref = media_ref or mcur.lastrowid
                    if media_ref is not None:
                        conn.execute("UPDATE messages SET media_ref=? WHERE id=?", (media_ref, rowid))
                    emoji_context = "caption" if cap.media else "text"
                    for e in cap.entities:
                        if e.is_premium and e.document_id is not None:
                            upsert_emoji_in_tx(
                                conn=conn,
                                bot=cap.bot,
                                document_id=str(e.document_id),
                                message_id=cap.message_id,
                                symbol=e.symbol,
                                message_rowid=rowid,
                                utf16_offset=e.offset,
                                order_index=e.order_index,
                                context=emoji_context,
                            )
                return rowid
            except sqlite3.IntegrityError as exc:
                # Python 3.10 provides the constraint details without an extended error name.
                error_name = getattr(exc, "sqlite_errorname", "SQLITE_CONSTRAINT_UNIQUE")
                version_conflict = (
                    error_name == "SQLITE_CONSTRAINT_UNIQUE"
                    and str(exc) == "UNIQUE constraint failed: messages.bot, messages.chat_id, "
                    "messages.message_id, messages.version"
                )
                if attempt == 2 or not version_conflict:
                    raise
                continue
        raise RuntimeError("unreachable")

    def latest_message_text(self, bot: str, screen_id: str) -> str:
        msg_row = self._db.query_one(
            "SELECT raw_text FROM messages WHERE bot=? AND screen_id=? ORDER BY id DESC LIMIT 1",
            (bot, screen_id),
        )
        return (msg_row["raw_text"] or "") if msg_row else ""

    def latest_message_with_details(self, bot: str, screen_id: str) -> dict | None:
        rows = self._db.query(
            "SELECT * FROM messages WHERE bot=? AND screen_id=? ORDER BY id DESC LIMIT 1",
            (bot, screen_id),
        )
        if not rows:
            return None
        return self._attach_entities_and_media([dict(rows[0])])[0]

    def screen_texts_map(self, bot: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for row in self._db.query(
            "SELECT screen_id, raw_text FROM messages WHERE bot=? AND screen_id IS NOT NULL ORDER BY id",
            (bot,),
        ):
            out[row["screen_id"]] = row["raw_text"] or ""
        return out

    def screen_premium_emojis(self, bot: str) -> dict[str, set[str]]:
        out: dict[str, set[str]] = defaultdict(set)
        rows = self._db.query(
            "SELECT eo.document_id, m.screen_id FROM emoji_occurrences eo "
            "JOIN messages m ON eo.message_rowid = m.id "
            "WHERE eo.bot=? AND m.screen_id IS NOT NULL",
            (bot,),
        )
        for row in rows:
            if row["screen_id"]:
                out[row["screen_id"]].add(row["document_id"])
        return out

    def screen_message_versions(self, bot: str, screen_id: str) -> list[dict]:
        return [
            dict(r)
            for r in self._db.query(
                "SELECT version, event_type, captured_at, raw_text FROM messages "
                "WHERE bot=? AND screen_id=? ORDER BY id",
                (bot, screen_id),
            )
        ]

    def screen_media_rows(self, bot: str, screen_id: str) -> list[dict]:
        return [
            dict(r)
            for r in self._db.query(
                "SELECT m.* FROM media m JOIN messages msg ON msg.id=m.message_rowid "
                "WHERE msg.bot=? AND msg.screen_id=?",
                (bot, screen_id),
            )
        ]

    def screens_with_photo_media(self, bot: str) -> set[str]:
        rows = self._db.query(
            "SELECT DISTINCT msg.screen_id FROM media m "
            "JOIN messages msg ON msg.id=m.message_rowid "
            "WHERE msg.bot=? AND m.kind IN ('photo', 'image')",
            (bot,),
        )
        return {row["screen_id"] for row in rows if row["screen_id"]}

    def screen_message_counts(self, bot: str) -> dict[str, int]:
        rows = self._db.query(
            "SELECT screen_id, COUNT(*) AS cnt FROM messages "
            "WHERE bot=? AND screen_id IS NOT NULL GROUP BY screen_id",
            (bot,),
        )
        return {r["screen_id"]: int(r["cnt"]) for r in rows}

    def _attach_entities_and_media(self, rows: list[dict]) -> list[dict]:
        if not rows:
            return rows
        row_ids = [r["id"] for r in rows]
        entities_by_rowid: dict[int, list[dict]] = {}
        media_by_rowid: dict[int, list[dict]] = {}
        chunk_size = 900
        for i in range(0, len(row_ids), chunk_size):
            chunk = row_ids[i : i + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            for e in self._db.query(f"SELECT * FROM entities WHERE message_rowid IN ({placeholders})", tuple(chunk)):
                entities_by_rowid.setdefault(e["message_rowid"], []).append(dict(e))
            for m in self._db.query(f"SELECT * FROM media WHERE message_rowid IN ({placeholders})", tuple(chunk)):
                media_by_rowid.setdefault(m["message_rowid"], []).append(dict(m))
        for r in rows:
            r["entities"] = entities_by_rowid.get(r["id"], [])
            r["media"] = media_by_rowid.get(r["id"], [])
        return rows

    def latest_messages_details_map(self, bot: str) -> dict[str, dict]:
        rows = [
            dict(r)
            for r in self._db.query(
                "SELECT m.* FROM messages m "
                "JOIN ("
                "    SELECT screen_id, MAX(id) AS max_id "
                "    FROM messages "
                "    WHERE bot=? AND screen_id IS NOT NULL "
                "    GROUP BY screen_id"
                ") latest ON m.id = latest.max_id",
                (bot,),
            )
        ]
        self._attach_entities_and_media(rows)
        return {r["screen_id"]: r for r in rows if r.get("screen_id")}

    def screen_message_versions_map(self, bot: str) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = defaultdict(list)
        for r in self._db.query(
            "SELECT screen_id, chat_id, message_id, version, event_type, captured_at, raw_text FROM messages "
            "WHERE bot=? AND screen_id IS NOT NULL ORDER BY id",
            (bot,),
        ):
            out[r["screen_id"]].append(
                {
                    "chat_id": r["chat_id"],
                    "message_id": r["message_id"],
                    "version": r["version"],
                    "event_type": r["event_type"],
                    "captured_at": r["captured_at"],
                    "raw_text": r["raw_text"],
                }
            )
        return dict(out)

    def screen_media_rows_map(self, bot: str) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = defaultdict(list)
        for r in self._db.query(
            "SELECT msg.screen_id AS _sid, m.* FROM media m JOIN messages msg ON msg.id=m.message_rowid "
            "WHERE msg.bot=? AND msg.screen_id IS NOT NULL",
            (bot,),
        ):
            d = dict(r)
            sid = d.pop("_sid")
            out[sid].append(d)
        return dict(out)

    def upsert_emoji_document(self, document_id: str, symbol: str | None) -> None:
        self._db.exec(
            "INSERT INTO emoji_documents(document_id, first_seen_at, example_symbol) "
            "VALUES(?,?,?) ON CONFLICT(document_id) DO NOTHING",
            (document_id, utcnow(), symbol),
        )

    def messages_all(self, bot: str) -> list[dict]:
        rows = [
            dict(r)
            for r in self._db.query(
                "SELECT * FROM messages WHERE bot=? ORDER BY chat_id, message_id, version",
                (bot,),
            )
        ]
        if not rows:
            return []

        return self._attach_entities_and_media(rows)

    def emoji_documents_all(self, bot: str | None = None) -> list[dict]:
        if bot:
            return [
                dict(r)
                for r in self._db.query(
                    "SELECT DISTINCT ed.* FROM emoji_documents ed "
                    "INNER JOIN emoji_occurrences eo ON eo.document_id = ed.document_id "
                    "WHERE eo.bot=? ORDER BY ed.document_id",
                    (bot,),
                )
            ]
        return [dict(r) for r in self._db.query("SELECT * FROM emoji_documents ORDER BY document_id")]

    def emoji_occurrences_all(self, bot: str | None = None) -> list[dict]:
        if bot:
            return [dict(r) for r in self._db.query("SELECT * FROM emoji_occurrences WHERE bot=? ORDER BY id", (bot,))]
        return [dict(r) for r in self._db.query("SELECT * FROM emoji_occurrences ORDER BY id")]
