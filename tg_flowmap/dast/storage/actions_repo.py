from __future__ import annotations

import json
import sqlite3
from typing import Any

from tg_flowmap.dast.models import ButtonRef, CallbackResult
from tg_flowmap.dast.screen_identity import normalize_text, stable_action_id
from tg_flowmap.dast.storage.db import Database, require_lastrowid, utcnow
from tg_flowmap.dast.storage.screens_repo import upsert_emoji_in_tx
from tg_flowmap.dast.tl_serial import clean


def _style_params(b: ButtonRef) -> tuple[int, int, int, str | None, int]:
    return (
        int(b.style_bg_primary),
        int(b.style_bg_success),
        int(b.style_bg_danger),
        b.style_icon_id,
        int(b.requires_password),
    )


def _row_to_button_ref(r: sqlite3.Row) -> ButtonRef:
    return ButtonRef(
        row=r["row"],
        col=r["col"],
        label=r["label"] or "",
        button_type=r["button_type"] or "other",
        callback_data=bytes(r["callback_data"]) if r["callback_data"] is not None else None,
        url=r["url"],
        custom_emoji_id=r["custom_emoji_id"],
        message_id=r["message_id"],
        blocked_reason=r["blocked_reason"],
        db_id=r["id"],
        button_fp=r["button_fp"],
        style_bg_primary=bool(r["style_bg_primary"]),
        style_bg_success=bool(r["style_bg_success"]),
        style_bg_danger=bool(r["style_bg_danger"]),
        style_icon_id=r["style_icon_id"],
        requires_password=bool(r["style_requires_password"]),
    )


def _upsert_stable_action_in_tx(
    conn: sqlite3.Connection,
    bot: str,
    screen_id: str,
    b: ButtonRef,
    ts: str,
) -> str:
    act_id = stable_action_id(
        source_screen_id=screen_id,
        row=b.row,
        col=b.col,
        label=b.label,
        button_type=b.button_type,
        style_icon_id=b.style_icon_id,
        requires_password=b.requires_password,
        url=b.url,
    )
    label_norm = normalize_text(b.label)
    p_prim, p_succ, p_dang, icon_id, req_pw = _style_params(b)
    conn.execute(
        """
        INSERT INTO stable_actions(
            bot, action_id, source_screen_id, row, col, label, label_norm,
            button_type, style_bg_primary, style_bg_success, style_bg_danger,
            style_icon_id, style_requires_password, url, blocked_reason,
            explored, created_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)
        ON CONFLICT(bot, source_screen_id, row, col, label_norm, button_type)
        DO UPDATE SET
            url=excluded.url,
            blocked_reason=excluded.blocked_reason,
            style_icon_id=excluded.style_icon_id,
            style_bg_primary=excluded.style_bg_primary,
            style_bg_success=excluded.style_bg_success,
            style_bg_danger=excluded.style_bg_danger,
            style_requires_password=excluded.style_requires_password
        """,
        (
            bot,
            act_id,
            screen_id,
            b.row,
            b.col,
            b.label,
            label_norm,
            b.button_type,
            p_prim,
            p_succ,
            p_dang,
            icon_id,
            req_pw,
            b.url,
            b.blocked_reason,
            ts,
        ),
    )
    existing_act = conn.execute(
        "SELECT action_id FROM stable_actions "
        "WHERE bot=? AND source_screen_id=? AND row=? AND col=? AND label_norm=? AND button_type=?",
        (bot, screen_id, b.row, b.col, label_norm, b.button_type),
    ).fetchone()
    effective_act_id = existing_act["action_id"] if existing_act else act_id
    b.button_fp = effective_act_id
    return effective_act_id


class ActionsRepository:
    """Repository for buttons, button instances, stable actions, callbacks, and transitions."""

    def __init__(self, db: Database):
        self._db = db

    def button_db_id(
        self,
        bot: str,
        screen_id: str,
        row: int | None,
        col: int | None,
    ) -> int | None:
        btn_row = self._db.query_one(
            "SELECT id FROM buttons WHERE bot=? AND screen_id=? AND row IS ? AND col IS ?",
            (bot, screen_id, row, col),
        )
        return btn_row["id"] if btn_row else None

    def insert_buttons(
        self,
        bot: str,
        screen_id: str,
        message_rowid: int,
        buttons: list[ButtonRef],
        button_fps: list[str],
    ) -> list[int]:
        ids = []
        ts = utcnow()
        with self._db.transaction() as conn:
            for b, fp in zip(buttons, button_fps, strict=True):
                cur = conn.execute(
                    "INSERT INTO buttons(bot, screen_id, message_rowid, message_id, row, "
                    "col, label, button_type, callback_data, callback_b64, callback_hex, "
                    "url, custom_emoji_id, button_fp, blocked_reason, created_at, "
                    "style_bg_primary, style_bg_success, style_bg_danger, style_icon_id, "
                    "style_requires_password) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        bot,
                        screen_id,
                        message_rowid,
                        b.message_id,
                        b.row,
                        b.col,
                        b.label,
                        b.button_type,
                        b.callback_data,
                        b.callback_b64,
                        b.callback_hex,
                        b.url,
                        b.custom_emoji_id,
                        fp,
                        b.blocked_reason,
                        ts,
                        *_style_params(b),
                    ),
                )
                row_id = require_lastrowid(cur)
                b.db_id = row_id
                ids.append(row_id)
        return ids

    def buttons_for_screen(self, bot: str, screen_id: str) -> list[ButtonRef]:
        rows = self._db.query(
            "SELECT * FROM buttons WHERE bot=? AND screen_id=? ORDER BY row, col",
            (bot, screen_id),
        )
        return [_row_to_button_ref(r) for r in rows]

    def buttons_all(self, bot: str) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._db.query("SELECT * FROM buttons WHERE bot=? ORDER BY screen_id, row, col", (bot,))
        ]

    def insert_button_instances(
        self,
        bot: str,
        screen_id: str,
        message_rowid: int,
        buttons: list[ButtonRef],
    ) -> list[int]:
        ids = []
        ts = utcnow()
        with self._db.transaction() as conn:
            for b in buttons:
                effective_act_id = _upsert_stable_action_in_tx(conn, bot, screen_id, b, ts)
                cur = conn.execute(
                    """
                    INSERT INTO button_instances(
                        bot, message_rowid, action_id, row, col, label, button_type,
                        callback_data, callback_b64, callback_hex, url, custom_emoji_id,
                        blocked_reason, style_bg_primary, style_bg_success, style_bg_danger,
                        style_icon_id, style_requires_password, created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        bot,
                        message_rowid,
                        effective_act_id,
                        b.row,
                        b.col,
                        b.label,
                        b.button_type,
                        b.callback_data,
                        b.callback_b64,
                        b.callback_hex,
                        b.url,
                        b.custom_emoji_id,
                        b.blocked_reason,
                        *_style_params(b),
                        ts,
                    ),
                )
                row_id = require_lastrowid(cur)
                b.db_id = row_id
                ids.append(row_id)

                if b.custom_emoji_id:
                    upsert_emoji_in_tx(
                        conn,
                        bot,
                        b.custom_emoji_id,
                        b.message_id,
                        b.label,
                        message_rowid=message_rowid,
                    )
        return ids

    def button_instances_for_message(self, message_rowid: int) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._db.query(
                "SELECT * FROM button_instances WHERE message_rowid=? ORDER BY row, col",
                (message_rowid,),
            )
        ]

    def button_instances_for_screen(self, bot: str, screen_id: str) -> list[dict[str, Any]]:
        msg_row = self._db.query_one(
            "SELECT id FROM messages WHERE bot=? AND screen_id=? ORDER BY id DESC LIMIT 1",
            (bot, screen_id),
        )
        if not msg_row:
            return []
        return self.button_instances_for_message(msg_row["id"])

    def actions_for_screen(self, bot: str, source_screen_id: str) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._db.query(
                "SELECT * FROM stable_actions WHERE bot=? AND source_screen_id=? ORDER BY row, col",
                (bot, source_screen_id),
            )
        ]

    def actions_all(self, bot: str) -> dict[str, dict[str, Any]]:
        return {
            r["action_id"]: dict(r)
            for r in self._db.query(
                "SELECT * FROM stable_actions WHERE bot=? ORDER BY source_screen_id, row, col",
                (bot,),
            )
        }

    def transitions_by_button_rowid(self, bot: str) -> dict[int, dict[str, Any]]:
        rows = self._db.query(
            "SELECT button_rowid, to_screen, result_type FROM transitions "
            "WHERE bot=? AND button_rowid IS NOT NULL ORDER BY id DESC",
            (bot,),
        )
        out: dict[int, dict[str, Any]] = {}
        for r in rows:
            bid = r["button_rowid"]
            if bid not in out:
                out[bid] = {"to_screen": r["to_screen"], "result_type": r["result_type"]}
        return out

    def transitions_by_button_and_action_id(self, bot: str) -> dict[tuple[int, str], dict[str, Any]]:
        rows = self._db.query(
            "SELECT button_rowid, action_id, to_screen, result_type FROM transitions "
            "WHERE bot=? AND button_rowid IS NOT NULL AND action_id IS NOT NULL AND action_id != '' ORDER BY id DESC",
            (bot,),
        )
        out: dict[tuple[int, str], dict[str, Any]] = {}
        for r in rows:
            key = (int(r["button_rowid"]), str(r["action_id"]))
            if key not in out:
                out[key] = {"to_screen": r["to_screen"], "result_type": r["result_type"]}
        return out

    def transitions_unkeyed_by_button_rowid(self, bot: str) -> dict[int, dict[str, Any]]:
        rows = self._db.query(
            "SELECT button_rowid, to_screen, result_type FROM transitions "
            "WHERE bot=? AND button_rowid IS NOT NULL AND (action_id IS NULL OR action_id = '') ORDER BY id DESC",
            (bot,),
        )
        out: dict[int, dict[str, Any]] = {}
        for r in rows:
            bid = r["button_rowid"]
            if bid not in out:
                out[bid] = {"to_screen": r["to_screen"], "result_type": r["result_type"]}
        return out

    def unexplored_actions_all(self, bot: str, include_reply: bool = True) -> dict[str, list[dict[str, Any]]]:
        type_clause = "button_type IN ('callback', 'reply')" if include_reply else "button_type = 'callback'"
        rows = self._db.query(
            f"""
            SELECT * FROM stable_actions sa
            WHERE sa.bot=? AND sa.explored=0 AND (sa.blocked_reason IS NULL OR sa.blocked_reason='')
              AND {type_clause}
              AND NOT (
                  EXISTS (
                      SELECT 1 FROM routes r
                      WHERE r.bot=sa.bot AND r.screen_id=sa.source_screen_id AND r.status='stale'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM routes r
                      WHERE r.bot=sa.bot AND r.screen_id=sa.source_screen_id AND r.status!='stale'
                  )
              )
            ORDER BY sa.source_screen_id, sa.row, sa.col
            """,
            (bot,),
        )
        out: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            d = dict(r)
            out.setdefault(d["source_screen_id"], []).append(d)
        return out

    def mark_action_explored(self, bot: str, action_id: str) -> None:
        self._db.exec(
            "UPDATE stable_actions SET explored=1, exhausted_reason=NULL, exhausted_attempts=0 "
            "WHERE bot=? AND action_id=?",
            (bot, action_id),
        )

    def mark_action_exhausted(
        self, bot: str, action_id: str, reason: str, attempts: int = 0
    ) -> None:
        self._db.exec(
            "UPDATE stable_actions SET explored=1, exhausted_reason=?, exhausted_attempts=? "
            "WHERE bot=? AND action_id=?",
            (reason, attempts, bot, action_id),
        )

    def exhausted_actions_list(self, bot: str, include_reply: bool = True) -> list[dict[str, Any]]:
        type_clause = "button_type IN ('callback', 'reply')" if include_reply else "button_type = 'callback'"
        rows = self._db.query(
            f"""
            SELECT action_id, source_screen_id, label, button_type,
                   exhausted_reason, exhausted_attempts
            FROM stable_actions
            WHERE bot=? AND exhausted_reason IS NOT NULL AND exhausted_reason != ''
              AND (blocked_reason IS NULL OR blocked_reason='')
              AND {type_clause}
            ORDER BY source_screen_id, row, col
            """,
            (bot,),
        )
        return [dict(r) for r in rows]

    def unreachable_stale_actions_count(self, bot: str, include_reply: bool = True) -> int:
        type_clause = "button_type IN ('callback', 'reply')" if include_reply else "button_type = 'callback'"
        row = self._db.query_one(
            f"""
            SELECT COUNT(*) AS cnt FROM stable_actions sa
            WHERE sa.bot=? AND sa.explored=0 AND (sa.blocked_reason IS NULL OR sa.blocked_reason='')
              AND {type_clause}
              AND EXISTS (
                  SELECT 1 FROM routes r
                  WHERE r.bot=sa.bot AND r.screen_id=sa.source_screen_id AND r.status='stale'
              )
              AND NOT EXISTS (
                  SELECT 1 FROM routes r
                  WHERE r.bot=sa.bot AND r.screen_id=sa.source_screen_id AND r.status!='stale'
              )
            """,
            (bot,),
        )
        return int(row["cnt"]) if row else 0

    def add_callback(
        self,
        bot: str,
        button_rowid: int,
        action_id: str,
        res: CallbackResult,
    ) -> int:
        cur = self._db.exec(
            "INSERT INTO callbacks(bot, button_rowid, action_id, answer_message, "
            "is_alert, url, cache_time, duration_ms, exception, raw_json) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                bot,
                button_rowid,
                action_id,
                res.message,
                int(res.alert),
                res.url,
                res.cache_time,
                res.duration_ms,
                res.exception,
                json.dumps(clean(res.raw), ensure_ascii=False) if res.raw is not None else None,
            ),
        )
        return int(cur.lastrowid or 0)

    def callbacks_all(self, bot: str) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._db.query(
                "SELECT c.*, b.label, b.screen_id AS from_screen_id, b.callback_hex, "
                "b.callback_b64 FROM callbacks c LEFT JOIN buttons b ON b.id=c.button_rowid "
                "WHERE c.bot=? ORDER BY c.id",
                (bot,),
            )
        ]

    def button_explored(self, bot: str, button_rowid: int) -> bool:
        row = self._db.query_one(
            "SELECT 1 FROM transitions WHERE bot=? AND button_rowid=?",
            (bot, button_rowid),
        )
        return row is not None

    def add_transition(
        self,
        bot: str,
        from_screen: str,
        to_screen: str | None,
        action: str,
        action_type: str,
        result_type: str,
        button_rowid: int | None,
        route_id: str | None,
        from_message_rowid: int | None,
        to_message_rowid: int | None,
        action_id: str | None = None,
    ) -> int:
        cur = self._db.exec(
            "INSERT INTO transitions(bot, from_screen, to_screen, action, "
            "action_type, result_type, button_rowid, route_id, from_message_rowid, "
            "to_message_rowid, action_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                bot,
                from_screen,
                to_screen,
                action,
                action_type,
                result_type,
                button_rowid,
                route_id,
                from_message_rowid,
                to_message_rowid,
                action_id or None,
                utcnow(),
            ),
        )
        return int(cur.lastrowid or 0)

    def transitions_all(self, bot: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.query("SELECT * FROM transitions WHERE bot=? ORDER BY id", (bot,))]

    def retarget_transitions(
        self,
        bot: str,
        from_screen: str,
        action_label: str,
        old_to_screen: str,
        new_to_screen: str,
        action_id: str | None = None,
    ) -> int:
        if action_id:
            cur = self._db.exec(
                "UPDATE transitions SET to_screen=? "
                "WHERE bot=? AND from_screen=? AND to_screen=? AND action_id=?",
                (new_to_screen, bot, from_screen, old_to_screen, action_id),
            )
            if cur.rowcount > 0:
                return cur.rowcount
        cur = self._db.exec(
            "UPDATE transitions SET to_screen=? "
            "WHERE bot=? AND from_screen=? AND action=? AND to_screen=?",
            (new_to_screen, bot, from_screen, action_label, old_to_screen),
        )
        return cur.rowcount
