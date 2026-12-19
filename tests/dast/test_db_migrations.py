import multiprocessing
import sqlite3
from contextlib import ExitStack, closing
from unittest.mock import patch

import pytest

from tg_flowmap.dast.storage.db import Database

FIRST_ALTER = "ALTER TABLE buttons ADD COLUMN style_bg_primary"


@pytest.fixture
def legacy_db(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE buttons (id INTEGER PRIMARY KEY, bot TEXT, screen_id TEXT, label TEXT);
            INSERT INTO buttons VALUES (1, 'bot', 'screen', 'Legacy button');
            """
        )
    return path


def _initialize_db(path):
    Database(path).close()


def _initialize_with_trace(path, trace):
    connect = sqlite3.connect

    def connect_with_trace(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(trace)
        return conn

    with patch.object(sqlite3, "connect", connect_with_trace):
        _initialize_db(path)


def _migrate_in_process(path, ready, release):
    def trace(sql):
        if release is not None:
            if sql.startswith(FIRST_ALTER):
                ready.set()
                release.wait(25)
        elif sql.startswith(("BEGIN IMMEDIATE", FIRST_ALTER)):
            # The contender either waits for the writer lock or reaches the same DDL.
            ready.set()

    _initialize_with_trace(path, trace)


def _enable_wal_in_process(path, gate):
    waited = False
    synchronized = False

    def trace(sql):
        nonlocal waited, synchronized
        if not waited and sql.startswith("PRAGMA journal_mode=WAL"):
            waited = True
            gate.wait(15)
            synchronized = True

    _initialize_with_trace(path, trace)
    assert synchronized, "Both processes must attempt to switch the journal mode together"


def _stop_process(process):
    if process.is_alive():
        process.kill()
    process.join(5)
    process.close()


def _start_process(stack, context, target, *args):
    process = context.Process(target=target, args=args)
    process.start()
    stack.callback(_stop_process, process)
    return process


def _assert_processes_succeeded(*processes):
    for process in processes:
        process.join(15)
    assert [process.exitcode for process in processes] == [0] * len(processes)


def _assert_migrated(path):
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute(
            "SELECT label, style_bg_primary, style_bg_success FROM buttons"
        ).fetchone() == ("Legacy button", 0, 0)
        assert conn.execute("SELECT COUNT(*) FROM stable_actions").fetchone() == (0,)


def test_concurrent_processes_upgrade_the_same_legacy_db(legacy_db):
    context = multiprocessing.get_context("spawn")
    first_ready, second_ready, release = (context.Event() for _ in range(3))
    with ExitStack() as stack:
        first = _start_process(stack, context, _migrate_in_process, legacy_db, first_ready, release)
        assert first_ready.wait(15), "First process did not reach the pending schema change"
        second = _start_process(stack, context, _migrate_in_process, legacy_db, second_ready, None)
        assert second_ready.wait(15), "Second process did not attempt the migration"
        release.set()
        _assert_processes_succeeded(first, second)

    _assert_migrated(legacy_db)


@pytest.mark.parametrize("existing", [False, True], ids=["new", "legacy"])
def test_concurrent_processes_enable_wal_during_initialization(tmp_path, legacy_db, existing):
    path = legacy_db if existing else tmp_path / "new.sqlite3"
    if existing:
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)

    context = multiprocessing.get_context("spawn")
    gate = context.Barrier(2)
    with ExitStack() as stack:
        first = _start_process(stack, context, _enable_wal_in_process, path, gate)
        second = _start_process(stack, context, _enable_wal_in_process, path, gate)
        _assert_processes_succeeded(first, second)

    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(buttons)")}
        assert "style_bg_primary" in columns
    if existing:
        _assert_migrated(path)


def test_failed_migration_rolls_back_schema_and_can_retry(legacy_db, monkeypatch):
    connect = sqlite3.connect
    alters = []

    def authorize(action, database, table, *_):
        if action == sqlite3.SQLITE_ALTER_TABLE:
            alters.append((database, table))
            if len(alters) == 2:
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def connect_with_authorizer(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_authorizer(authorize)
        return conn

    with monkeypatch.context() as scoped:
        scoped.setattr(sqlite3, "connect", connect_with_authorizer)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            _initialize_db(legacy_db)

    assert alters == [("main", "buttons"), ("main", "buttons")]
    with closing(connect(legacy_db)) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(buttons)")}
        assert columns.isdisjoint({"style_bg_primary", "style_bg_success"})
        assert conn.execute("SELECT label FROM buttons").fetchone() == ("Legacy button",)
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'stable_actions'").fetchone() is None

    _initialize_db(legacy_db)
    _assert_migrated(legacy_db)


def test_idempotent_migration_adds_style_columns(tmp_path):
    """Verifies legacy DB migration adds button style columns idempotently."""
    from tg_flowmap.dast.state import State

    db = tmp_path / "old.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE buttons(id INTEGER PRIMARY KEY AUTOINCREMENT, bot TEXT, "
        "screen_id TEXT, message_rowid INTEGER, message_id INTEGER, row INTEGER, "
        "col INTEGER, label TEXT, button_type TEXT, callback_data BLOB, "
        "callback_b64 TEXT, callback_hex TEXT, url TEXT, custom_emoji_id TEXT, "
        "button_fp TEXT, blocked_reason TEXT, created_at TEXT)"
    )
    conn.execute("INSERT INTO buttons(bot, screen_id, label, button_type) VALUES('b','s','Old button','callback')")
    conn.commit()
    conn.close()

    state = State(db)
    try:
        row = state._query_one("SELECT * FROM buttons WHERE label='Old button'")
        assert row["label"] == "Old button"
        assert row["style_bg_primary"] == 0
        assert row["style_requires_password"] == 0
        state.close()
        state2 = State(db)
        try:
            row2 = state2._query_one("SELECT * FROM buttons WHERE label='Old button'")
            assert row2["label"] == "Old button"
        finally:
            state2.close()
    finally:
        try:
            state.close()
        except Exception:  # noqa: BLE001
            pass


def test_idempotent_migration_preserves_old_data(tmp_path):
    """Migrating a minimal legacy database preserves existing bot rows."""
    from tg_flowmap.dast.state import State

    db_file = tmp_path / "old_schema.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE bots (username TEXT PRIMARY KEY, status TEXT)")
    conn.execute("INSERT INTO bots VALUES ('@legacy_bot', 'done')")
    conn.commit()
    conn.close()

    state = State(db_file)
    assert state.bot_info("@legacy_bot")["status"] == "done"
    state._migrate()
    assert state.bot_info("@legacy_bot")["status"] == "done"
    state.close()


def test_idempotent_migration_adds_exhausted_columns_to_stable_actions(tmp_path):
    """Verifies legacy stable_actions table receives exhausted_reason and exhausted_attempts."""
    from tg_flowmap.dast.state import State

    db_file = tmp_path / "old_actions.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        "CREATE TABLE stable_actions("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, bot TEXT NOT NULL, action_id TEXT NOT NULL, "
        "source_screen_id TEXT NOT NULL, row INTEGER NOT NULL, col INTEGER NOT NULL, "
        "label TEXT NOT NULL, label_norm TEXT NOT NULL, button_type TEXT NOT NULL, "
        "blocked_reason TEXT, explored INTEGER DEFAULT 0, "
        "UNIQUE(bot, source_screen_id, row, col, label_norm, button_type))"
    )
    conn.execute(
        "INSERT INTO stable_actions(bot, action_id, source_screen_id, row, col, label, label_norm, button_type) "
        "VALUES('@b', 'act_1', 's0', 0, 0, 'Tap', 'tap', 'callback')"
    )
    conn.commit()
    conn.close()

    state = State(db_file)
    try:
        row = state._query_one("SELECT * FROM stable_actions WHERE action_id='act_1'")
        assert row is not None
        assert row["exhausted_reason"] is None
        assert row["exhausted_attempts"] == 0
        state.mark_action_exhausted("@b", "act_1", "action_exhausted:timeout", attempts=3)
        exhausted = state.exhausted_actions_list("@b")
        assert len(exhausted) == 1
        assert exhausted[0]["exhausted_reason"] == "action_exhausted:timeout"
        assert exhausted[0]["exhausted_attempts"] == 3
    finally:
        state.close()


def test_migration_scrubs_legacy_plaintext_text_steps_in_routes_and_frontier(tmp_path):
    import json

    from tg_flowmap.dast.schema import SCHEMA
    from tg_flowmap.dast.state import State

    db_file = tmp_path / "legacy_plaintext.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(SCHEMA)
    legacy_path = json.dumps([
        {"screen_id": "s0", "action": "Ask", "button_fp": "fp_ask"},
        {"screen_id": "s1", "step_type": "text", "text": "TOP-SECRET-PIN", "action": "text: TOP-SECRET-PIN", "button_fp": ""},
    ])
    conn.execute(
        "INSERT INTO routes(bot, route_id, route_fingerprint, parent_route, screen_id, path_json, depth, created_at) "
        "VALUES('@b', 'r1', 'rfp1', NULL, 's1', ?, 1, 't')",
        (legacy_path,),
    )
    conn.execute(
        "INSERT INTO frontier(bot, route_id, screen_id, path_json, depth, status, created_at) "
        "VALUES('@b', 'r1', 's1', ?, 1, 'pending', 't')",
        (legacy_path,),
    )
    conn.commit()
    conn.close()

    state = State(db_file)
    try:
        route_row = state._query_one("SELECT path_json FROM routes WHERE route_id='r1'")
        frontier_row = state._query_one("SELECT path_json FROM frontier WHERE route_id='r1'")
        for row in (route_row, frontier_row):
            assert row is not None
            assert "TOP-SECRET-PIN" not in row["path_json"]
            steps = json.loads(row["path_json"])
            assert steps[0] == {"screen_id": "s0", "action": "Ask", "button_fp": "fp_ask"}
            assert steps[1]["step_type"] == "text"
            assert "text" not in steps[1]
            assert steps[1]["action"] == "manual answer: [скрыто]"
    finally:
        state.close()
