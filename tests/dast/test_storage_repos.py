"""Tests for DAST SQLite Database, State, ScreensRepository, and ActionsRepository."""

from __future__ import annotations

import sqlite3

import pytest
from conftest import FakeMessage
from telethon.tl.types import MessageEntityBold, MessageEntityCustomEmoji

from tg_flowmap.dast.capture import capture_message
from tg_flowmap.dast.models import (
    ButtonRef,
    CallbackResult,
    EntityInfo,
    MediaInfo,
    MessageCapture,
)
from tg_flowmap.dast.state import State, utcnow
from tg_flowmap.dast.storage.db import Database

BOT = "@storage_bot"


def test_busy_timeout_configured(state):
    row = state._query_one("PRAGMA busy_timeout")
    assert row[0] >= 5000


def test_transaction_rollback_leaves_no_partial_rows(state):
    state.register_bot(BOT)
    state.progress_set(BOT, "k", "1")
    try:
        with state.transaction() as conn:
            conn.execute("UPDATE scan_progress SET value='999' WHERE bot=? AND key='k'", (BOT,))
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert state.progress_get(BOT, "k") == "1"


@pytest.mark.parametrize("failure_table", [None, "entities", "media", "emoji_documents", "emoji_occurrences"])
def test_insert_message_commits_all_related_rows_or_rolls_them_back(state, failure_table):
    """A failure at each child insert must leave every table unchanged."""
    msg = FakeMessage(10, "🥇 привет")
    msg.entities = [MessageEntityCustomEmoji(offset=0, length=2, document_id=777)]
    cap = capture_message(msg, BOT, "new", state=state)
    cap.media = [MediaInfo(kind="photo", tg_id="123", caption=msg.message, has_caption_entities=True)]
    state.upsert_screen(BOT, "s_x", "fp_x", 0, "x")
    state.upsert_emoji_document("existing", "x")
    tables = ("messages", "entities", "media", "emoji_documents", "emoji_occurrences")

    def counts():
        return {table: state._query_one(f"SELECT COUNT(*) AS c FROM {table}")["c"] for table in tables}

    before = counts()
    if failure_table:
        attempts = []
        state._conn.create_function("record_insert_attempt", 0, lambda: attempts.append(True))
        state._exec(
            f"CREATE TEMP TRIGGER fail_child_insert BEFORE INSERT ON {failure_table} "
            "BEGIN SELECT record_insert_attempt(); SELECT RAISE(ABORT, 'injected child insert failure'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="injected child insert failure"):
            state.insert_message(cap, "s_x")
        assert attempts == [True]
        assert counts() == before
        assert not state._conn.in_transaction
        state._exec("DROP TRIGGER fail_child_insert")

    rowid = state.insert_message(cap, "s_x")
    assert counts() == {table: count + 1 for table, count in before.items()}
    assert state._query_one("SELECT media_ref FROM messages WHERE id=?", (rowid,))["media_ref"] is not None
    for table in ("entities", "media", "emoji_occurrences"):
        assert state._query_one(f"SELECT COUNT(*) AS c FROM {table} WHERE message_rowid=?", (rowid,))["c"] == 1


def test_insert_message_version_race_safe_retry(state):
    msg = FakeMessage(11, "text")
    cap1 = capture_message(msg, BOT, "new", state=state)
    state.insert_message(cap1, None)
    cap2 = capture_message(msg, BOT, "edit", state=state)
    state.insert_message(cap2, None)
    cap3 = capture_message(msg, BOT, "edit", state=None, version=1)
    state.insert_message(cap3, None)
    versions = [r["version"] for r in state._query("SELECT version FROM messages WHERE message_id=11 ORDER BY version")]
    assert versions == [1, 2, 3]


def test_reset_bot_leaves_no_orphans(cfg, state):
    msg = FakeMessage(
        20,
        "🥇 text",
        entities=[
            MessageEntityCustomEmoji(offset=0, length=2, document_id=888),
            MessageEntityBold(offset=3, length=4),
        ],
    )
    cap = capture_message(msg, BOT, "new", state=state)
    state.upsert_screen(BOT, "s_y", "fp_y", 0, "y")
    rowid = state.insert_message(cap, "s_y")
    btn = ButtonRef(row=0, col=0, label="Go", button_type="callback", callback_data=b"go", message_id=20)
    ids = state.insert_buttons(BOT, "s_y", rowid, [btn], ["bfp"])
    state.add_callback(BOT, ids[0], "aid", CallbackResult(message="ok"))

    state.register_bot(BOT)
    state.reset_bot(BOT)

    assert state._query_one("SELECT COUNT(*) AS c FROM messages WHERE bot=?", (BOT,))["c"] == 0
    assert state._query_one("SELECT COUNT(*) AS c FROM entities")["c"] == 0
    assert state._query_one("SELECT COUNT(*) AS c FROM media")["c"] == 0
    assert state._query_one("SELECT COUNT(*) AS c FROM callbacks")["c"] == 0
    assert state._query_one("SELECT COUNT(*) AS c FROM emoji_occurrences")["c"] == 0


def test_reset_bot_allows_reassignment_to_new_chat_id(cfg, state):
    state.register_bot(BOT, chat_id=111)
    assert state.bot_info(BOT)["chat_id"] == 111
    state.reset_bot(BOT)
    assert state.bot_info(BOT)["chat_id"] is None
    state.register_bot(BOT, chat_id=222)
    assert state.bot_info(BOT)["chat_id"] == 222


def test_reinit_existing_db_preserves_data(cfg, state):
    state.register_bot(BOT)
    state.upsert_screen(BOT, "s_z", "fp_z", 0, "z")
    state.close()
    state2 = State(cfg.db_path)
    try:
        assert len(state2.screens_all(BOT)) == 1
        assert state2.bot_info(BOT)["username"] == BOT
    finally:
        state2.close()


def test_transaction_rolls_back_when_commit_fails(tmp_path):
    db = Database(tmp_path / "tx_commit_fail.db")
    real_conn = db.conn
    try:
        class FailingCommitConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, *args, **kwargs):
                return self._inner.execute(*args, **kwargs)

            def rollback(self):
                return self._inner.rollback()

            def commit(self):
                raise sqlite3.OperationalError("simulated commit failure")

        db.conn = FailingCommitConn(real_conn)
        with pytest.raises(sqlite3.OperationalError, match="simulated commit failure"):
            with db.transaction() as conn:
                conn.execute("INSERT INTO bots(username) VALUES(?)", ("@fail_commit",))

        db.conn = real_conn
        assert real_conn.in_transaction is False
        with db.transaction() as conn:
            conn.execute("INSERT INTO bots(username) VALUES(?)", ("@after_recover",))
        assert db.query_one("SELECT username FROM bots WHERE username=?", ("@fail_commit",)) is None
        assert db.query_one("SELECT username FROM bots WHERE username=?", ("@after_recover",)) is not None
    finally:
        db.conn = real_conn
        db.close()


def test_screens_repo_null_screen_id_raw_text_and_sql_latest_map(state, monkeypatch):
    state.register_bot(BOT)
    state.upsert_screen(BOT, "s1", "fp_s1", 0, "first")
    ts = utcnow()
    cap_null_sid = MessageCapture(
        bot=BOT, chat_id=1, message_id=10, version=1, event_type="new",
        captured_at=ts, raw_text="orphan", html="", date=None, edit_date=None,
        reply_to_msg_id=None,
    )
    state.insert_message(cap_null_sid, None)

    cap_v1 = MessageCapture(
        bot=BOT, chat_id=1, message_id=11, version=1, event_type="new",
        captured_at=ts, raw_text="v1", html="", date=None, edit_date=None,
        reply_to_msg_id=None,
        entities=[EntityInfo(type="bold", offset=0, length=2)],
    )
    cap_v2_null_text = MessageCapture(
        bot=BOT, chat_id=1, message_id=11, version=2, event_type="edit",
        captured_at=ts, raw_text=None, html="", date=None, edit_date=None,
        reply_to_msg_id=None,
        media=[MediaInfo(kind="photo", tg_id="p2")],
    )
    state.insert_message(cap_v1, "s1")
    state.insert_message(cap_v2_null_text, "s1")

    texts_map = state.screen_texts_map(BOT)
    assert None not in texts_map
    assert texts_map == {"s1": ""}
    assert state.latest_message_text(BOT, "s1") == ""

    def forbid_messages_all(_bot: str):
        raise AssertionError("messages_all must not be called")

    monkeypatch.setattr(state.screens, "messages_all", forbid_messages_all)
    details_map = state.latest_messages_details_map(BOT)
    assert set(details_map.keys()) == {"s1"}
    assert details_map["s1"]["version"] == 2
    assert len(details_map["s1"]["media"]) == 1


def test_state_storage_repos_named_read_queries(tmp_path):
    state = State(tmp_path / "test_repos.db")
    try:
        state.register_bot("@shop_bot", chat_id=101)
        state.upsert_screen("@shop_bot", "scr_1", "fp_1", depth=0, text_norm="Catalog", requires_input=False)

        cap1 = MessageCapture(
            bot="@shop_bot",
            chat_id=101,
            message_id=1,
            version=1,
            event_type="new",
            captured_at="2026-11-29T12:00:00+00:00",
            raw_text="First draft",
            html="First draft",
            date="2026-11-29T12:00:00+00:00",
            edit_date=None,
            reply_to_msg_id=None,
            has_force_reply=False,
            entities=[EntityInfo(type="custom_emoji", offset=0, length=2, document_id=555001, is_premium=True, symbol="★")],
            media=[MediaInfo(kind="photo", tg_id="p1", size=1234, file_path="/tmp/p1.jpg")],
        )
        cap2 = MessageCapture(
            bot="@shop_bot",
            chat_id=101,
            message_id=1,
            version=2,
            event_type="edit",
            captured_at="2026-11-29T12:01:00+00:00",
            raw_text="Price: 500 RUB",
            html="Price: 500 RUB",
            date="2026-11-29T12:01:00+00:00",
            edit_date=None,
            reply_to_msg_id=None,
            has_force_reply=False,
        )
        state.insert_message(cap1, "scr_1")
        state.insert_message(cap2, "scr_1")

        assert state.screen_texts_map("@shop_bot") == {"scr_1": "Price: 500 RUB"}
        latest = state.latest_message_with_details("@shop_bot", "scr_1")
        assert latest is not None and latest["raw_text"] == "Price: 500 RUB"
        assert state.screen_premium_emojis("@shop_bot") == {"scr_1": {"555001"}}
        assert [v["version"] for v in state.screen_message_versions("@shop_bot", "scr_1")] == [1, 2]
        assert len(state.screen_media_rows("@shop_bot", "scr_1")) == 1
        assert state.screens_with_photo_media("@shop_bot") == {"scr_1"}
    finally:
        state.close()


def test_database_nested_transaction_null_metrics_and_chunked_messages_all(tmp_path):
    state = State(tmp_path / "bulk.db")
    try:
        state.register_bot("@bulk", 10)
        state.upsert_screen("@bulk", "s0", "fp0", 0, "Root")
        with state._db.transaction() as conn:
            conn.execute("INSERT INTO metrics(bot, key, value) VALUES(?, ?, NULL)", ("@bulk", "null_metric"))
            with state._db.transaction():
                state._db.exec("INSERT INTO scan_progress(bot, key, value) VALUES(?, ?, NULL)", ("@bulk", "null_prog"))
        assert state.metric_get("@bulk", "null_metric", 7) == 7
        assert state.metrics_all("@bulk") == {}
        assert state.progress_get("@bulk", "null_prog", "5") == "5"
        assert state.progress_incr("@bulk", "null_prog") == 1

        with state._db.transaction() as conn:
            for i in range(1050):
                conn.execute(
                    "INSERT INTO messages(bot, chat_id, message_id, version, event_type, captured_at, screen_id, raw_text) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    ("@bulk", 10, i + 1, 1, "new", "2026-11-29T00:00:00Z", "s0", f"msg {i}"),
                )
        msgs = state.messages_all("@bulk")
        assert len(msgs) == 1050
    finally:
        state.close()


def test_insert_button_instances_preserves_action_id_and_single_emoji(tmp_path):
    state = State(tmp_path / "actions_emo.db")
    try:
        state.register_bot("@bulk", 10)
        state.upsert_screen("@bulk", "s0", "fp0", 0, "Root")
        with state._db.transaction() as conn:
            for mid in (1, 2):
                conn.execute(
                    "INSERT INTO messages(id, bot, chat_id, message_id, version, event_type, captured_at, screen_id, raw_text) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (mid, "@bulk", 10, mid, 1, "new", "2026-11-29T00:00:00Z", "s0", f"msg {mid}"),
                )
        b1 = ButtonRef(row=0, col=0, label="Menu", button_type="callback", callback_data=b"m", custom_emoji_id="999001", message_id=1)
        state.insert_button_instances("@bulk", "s0", 1, [b1])
        first_aid = b1.button_fp
        state.insert_buttons("@bulk", "s0", 1, [b1], [first_aid])
        assert len(state.emoji_occurrences_all("@bulk")) == 1

        b2 = ButtonRef(row=0, col=0, label="Menu", button_type="callback", callback_data=b"m2", url="https://changed.example", message_id=2)
        state.insert_button_instances("@bulk", "s0", 2, [b2])
        assert b2.button_fp == first_aid
        assert len(state.actions_all("@bulk")) == 1
        assert state.callbacks_all("@bulk") == []
        state.add_callback("@bulk", b1.db_id, first_aid, CallbackResult(message="hi"))
        assert len(state.callbacks_all("@bulk")) == 1
    finally:
        state.close()


def test_upsert_screen_updates_depth_min_to_shorter_depth(tmp_path):
    state = State(tmp_path / "depth.db")
    try:
        _, created = state.upsert_screen("@bot", "s1", "fp_same", 4, "Catalog")
        assert created is True
        assert state.get_screen("@bot", "s1")["depth_min"] == 4

        _, created2 = state.upsert_screen("@bot", "s1_dup", "fp_same", 1, "Catalog")
        assert created2 is False
        assert state.get_screen("@bot", "s1")["depth_min"] == 1

        state.upsert_screen("@bot", "s1_dup2", "fp_same", 3, "Catalog")
        assert state.get_screen("@bot", "s1")["depth_min"] == 1
    finally:
        state.close()


def test_db_busy_timeout_matches_connection_timeout(tmp_path):
    db = Database(tmp_path / "pragmas.db")
    try:
        busy = db.conn.execute("PRAGMA busy_timeout").fetchone()[0]
        assert busy == 10000
    finally:
        db.close()


def test_latest_messages_details_map_matches_screen_texts_map_ordering(tmp_path):
    from tg_flowmap.dast.reports import build_graph

    state = State(tmp_path / "latest_order.db")
    try:
        state.register_bot("@order_bot")
        state.upsert_screen("@order_bot", "s1", "fp_s1", 0, "hello")
        state._exec(
            "INSERT INTO messages (id, bot, chat_id, message_id, version, event_type, captured_at, screen_id, raw_text) "
            "VALUES (1, '@order_bot', 100, 20, 1, 'new', '2026-01-01T00:00:00Z', 's1', 'Older capture higher msg_id')"
        )
        state._exec("INSERT INTO entities (message_rowid, type, offset, length) VALUES (1, 'url', 0, 5)")
        state._exec(
            "INSERT INTO messages (id, bot, chat_id, message_id, version, event_type, captured_at, screen_id, raw_text) "
            "VALUES (2, '@order_bot', 100, 10, 1, 'new', '2026-01-01T00:00:05Z', 's1', 'Latest capture lower msg_id')"
        )
        state._exec("INSERT INTO entities (message_rowid, type, offset, length) VALUES (2, 'bold', 0, 6)")

        texts = state.screen_texts_map("@order_bot")
        details = state.latest_messages_details_map("@order_bot")
        assert texts["s1"] == "Latest capture lower msg_id"
        assert details["s1"]["raw_text"] == "Latest capture lower msg_id"
        assert [e["type"] for e in details["s1"]["entities"]] == ["bold"]

        graph = build_graph(state, "@order_bot")
        node = graph["nodes"][0]
        assert node["text"] == "Latest capture lower msg_id"
        assert [e["type"] for e in node["entities"]] == ["bold"]
    finally:
        state.close()


def test_set_bot_status_running_clears_finished_at_index_and_emoji_dedup(tmp_path):
    state = State(tmp_path / "status_emoji.db")
    try:
        state.register_bot("@st_bot")
        state.set_bot_status("@st_bot", "done")
        assert state.bot_info("@st_bot")["finished_at"] is not None

        state.set_bot_status("@st_bot", "running")
        assert state.bot_info("@st_bot")["finished_at"] is None

        idx = state._query_one("SELECT name FROM sqlite_master WHERE type='index' AND name='idx_messages_bot_screen'")
        assert idx is not None

        state._exec(
            "INSERT INTO messages (id, bot, chat_id, message_id, event_type, captured_at, screen_id) "
            "VALUES (1, '@st_bot', 1, 10, 'new', '2026-01-01T00:00:00Z', 's_emo')"
        )
        btn = ButtonRef(row=0, col=0, label="VIP", button_type="callback", callback_data=b"v", custom_emoji_id="777001", message_id=10)
        state.insert_button_instances("@st_bot", "s_emo", 1, [btn])
        state.insert_button_instances("@st_bot", "s_emo", 1, [btn])

        assert len(state.emoji_occurrences_all("@st_bot")) == 1
        assert "777001" in state.screen_premium_emojis("@st_bot")["s_emo"]
    finally:
        state.close()


def test_button_db_id_matches_nullable_row_and_col(tmp_path):
    state = State(tmp_path / "nullable_btn.db")
    try:
        state.register_bot("@btn_bot")
        state._exec(
            "INSERT INTO buttons (bot, screen_id, row, col, label, button_type) "
            "VALUES ('@btn_bot', 's1', NULL, NULL, 'NullPos', 'callback')"
        )
        null_row = state._query_one(
            "SELECT id FROM buttons WHERE bot='@btn_bot' AND label='NullPos'"
        )
        state._exec(
            "INSERT INTO buttons (bot, screen_id, row, col, label, button_type) "
            "VALUES ('@btn_bot', 's1', 0, 1, 'GridPos', 'callback')"
        )
        grid_row = state._query_one(
            "SELECT id FROM buttons WHERE bot='@btn_bot' AND label='GridPos'"
        )

        assert null_row is not None and grid_row is not None
        assert state.button_db_id("@btn_bot", "s1", None, None) == null_row["id"]
        assert state.button_db_id("@btn_bot", "s1", 0, 1) == grid_row["id"]
    finally:
        state.close()


def test_retarget_transitions_prefers_action_id_over_shared_label(state):
    state.register_bot("@ret_bot")
    state.add_transition("@ret_bot", "s1", "s_old", "Open", "callback", "edit", None, None, None, None, action_id="act_a")
    state.add_transition("@ret_bot", "s1", "s_old", "Open", "callback", "edit", None, None, None, None, action_id="act_b")

    changed = state.retarget_transitions("@ret_bot", "s1", "Open", "s_old", "s_split", action_id="act_a")
    assert changed == 1
    by_act = {t["action_id"]: t["to_screen"] for t in state.transitions_all("@ret_bot")}
    assert by_act == {"act_a": "s_split", "act_b": "s_old"}


def test_row_to_button_ref_preserves_empty_bytes_callback_data():
    from tg_flowmap.dast.storage.actions_repo import _row_to_button_ref

    row = {
        "row": 0,
        "col": 0,
        "label": "Empty",
        "button_type": "callback",
        "callback_data": b"",
        "url": None,
        "custom_emoji_id": None,
        "message_id": 1,
        "blocked_reason": None,
        "id": 1,
        "button_fp": "fp",
        "style_bg_primary": 0,
        "style_bg_success": 0,
        "style_bg_danger": 0,
        "style_icon_id": None,
        "style_requires_password": 0,
    }
    assert _row_to_button_ref(row).callback_data == b""
