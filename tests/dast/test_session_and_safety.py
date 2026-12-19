"""Регрессионные тесты безопасности и сериализации DAST:
- Изоляция Telethon .session файла от каталога отчётов
- Корректная загрузка graph.json (nodes, edges, metrics) в _load_target_data (команда compare)
- Блокировка опасного callback_data payload даже при наличии метки в allowlist
- Распознавание TON-кошельков (EQ... / UQ...)
- Экранирование спецсимволов | и \n в рендере диаграмм Mermaid
- Оптимизация сбора статистики сравнения без N+1 запросов
"""

import json

import pytest

from tg_flowmap.compare_loader import load_target_data as _load_target_data
from tg_flowmap.dast.config import Config
from tg_flowmap.dast.map_render import _render_map_mmd
from tg_flowmap.dast.safety import WALLET_REGEXES, SafetyFilter


def test_session_isolation_from_custom_output_dir(tmp_path):
    """Проверка, что передача custom_output_dir не перемещает .session в папку отчётов."""
    root_dir = tmp_path / "bot_root"
    out_dir = tmp_path / "public_reports"
    root_dir.mkdir()
    out_dir.mkdir()

    cfg = Config(root=root_dir, custom_output_dir=out_dir, session_name="my_private.session")
    assert cfg.output_dir == out_dir
    assert cfg.session_path == root_dir / "my_private.session"
    assert cfg.session_path.parent != out_dir
    assert cfg.db_path == root_dir / "explorer.db"


def test_load_target_data_dast_graph_json(tmp_path):
    """Проверка, что _load_target_data корректно читает nodes и edges из graph.json."""
    bot_dir = tmp_path / "test_bot"
    bot_dir.mkdir()
    graph_path = bot_dir / "graph.json"

    graph_payload = {
        "nodes": [
            {
                "id": "s_start",
                "text": "Привет! Добро пожаловать",
                "text_normalized": "привет добро пожаловать",
                "buttons": [
                    {"label": "Каталог", "button_type": "callback"},
                    {"label": "Помощь", "button_type": "callback"},
                ],
            },
            {
                "id": "s_catalog",
                "text": "Каталог товаров",
                "text_normalized": "каталог товаров",
                "buttons": [
                    {"label": "Товар 1", "button_type": "callback"},
                ],
            },
        ],
        "edges": [
            {"from": "s_start", "to": "s_catalog", "action": "Каталог"},
        ],
        "routes": [
            {"route_id": "r1", "screen_id": "s_start"},
            {"route_id": "r2", "screen_id": "s_catalog"},
        ],
    }
    graph_path.write_text(json.dumps(graph_payload), encoding="utf-8")

    data = _load_target_data("@test_bot", tmp_path)
    metrics = data["metrics"]
    assert metrics["screens_count"] == 2
    assert metrics["buttons_count"] == 3  # 2 + 1 кнопки в nodes
    assert len(data["screens"]) == 2
    assert data["screens"][0]["screen_id"] == "s_start"
    assert len(data["screens"][0]["buttons"]) == 2


def test_safety_filter_blocks_destructive_callback_despite_allowed_label():
    """Проверка, что кнопка с текстом из allowlist ('Да', 'Меню'), но опасным callback, блокируется."""
    cfg = Config(allowed_button_labels=["да", "меню", "продолжить"])
    sf = SafetyFilter(cfg)

    # Безопасный callback
    can_safe, reason_safe = sf.button_verdict(
        label="Да",
        button_type="callback",
        screen_text="Обычный экран",
        callback_data="agree_terms",
    )
    assert can_safe is True
    assert reason_safe is None

    # Опасный callback со словом из danger_words (delete, purchase, etc.)
    can_danger, reason_danger = sf.button_verdict(
        label="Да",
        button_type="callback",
        screen_text="Обычный экран",
        callback_data="delete_account_confirm",
    )
    assert can_danger is False
    assert "danger_callback_word" in str(reason_danger)


def test_ton_wallet_detection():
    """Проверка распознавания TON-кошельков (EQ... / UQ...)."""
    ton_raw_eq = "EQD4FPq-PRDieyQKkKZjmNu4NoKitog2CGWNWZAnWReOTPrz"
    ton_raw_uq = "UQD4FPq-PRDieyQKkKZjmNu4NoKitog2CGWNWZAnWReOTPrz"

    matched_eq = any(r.search(ton_raw_eq) for r in WALLET_REGEXES)
    matched_uq = any(r.search(ton_raw_uq) for r in WALLET_REGEXES)

    assert matched_eq is True, "EQ TON address not recognized"
    assert matched_uq is True, "UQ TON address not recognized"


def test_mermaid_render_escapes_pipes_and_newlines():
    """Проверка, что пайпы и переносы строк в названиях кнопок не ломают Mermaid синтаксис."""
    nodes = [{"id": "s1", "text_norm": "Главная\nМеню | Выбор"}]
    edges = [
        {"source": "s1", "target": "s2", "label": "Оплата | СБП\nБыстро", "result_type": "edit"},
    ]
    mmd = _render_map_mmd("test_bot", nodes, edges)

    # Внутри стрелки -->|"label"| не должно остаться неэкранированных пайпов или переносов
    assert "Оплата / СБП Быстро" in mmd
    assert "\nБыстро" not in mmd
    assert "-->|\"Оплата / СБП Быстро\"|" in mmd


def test_load_target_data_leaves_unmeasured_dast_metrics_as_none_and_comparator_excludes_leader(tmp_path):
    """DAST graph.json without dead_ends/missing_back measurements must not report 0 or crown a winner."""
    from tg_flowmap.core.comparator import BotComparator

    bot_dir = tmp_path / "dast_only"
    bot_dir.mkdir()
    (bot_dir / "graph.json").write_text(
        json.dumps(
            {
                "nodes": [
                    {"id": "s_root", "text": "Start", "buttons": [{"label": "Go"}]},
                    {"id": "s_leaf", "text": "End", "buttons": []},
                ],
                "edges": [{"from": "s_root", "to": "s_leaf", "action": "Go"}],
            }
        ),
        encoding="utf-8",
    )

    loaded = _load_target_data("@dast_only", tmp_path)
    assert loaded["metrics"]["dead_ends"] is None
    assert loaded["metrics"]["missing_back"] is None

    sast_side = {"metrics": {"screens_count": 2, "buttons_count": 1, "dead_ends": 1, "missing_back": 1}}
    comp = BotComparator("MyBot", sast_side, "DastBot", loaded)
    md = comp.build_comparison_markdown()
    assert "не измерено" in md
    assert "| Тупиковые кнопки (Dead-ends) | 1 | не измерено | — (не измерено)" in md
    assert "| Экраны без кнопки возврата | 1 | не измерено | — (не измерено)" in md


def test_run_compare_fails_when_source_missing(tmp_path):
    from tg_flowmap.cli import run_compare
    from tg_flowmap.compare_loader import load_target_data as _load_target_data

    assert _load_target_data("missing_bot_a", tmp_path) is None
    exit_code = run_compare("missing_bot_a", "missing_bot_b", output_dir=tmp_path)
    assert exit_code != 0
    assert not (tmp_path / "comparison.md").exists()


def test_auth_put_your_api_id() -> None:
    import asyncio

    from tg_flowmap.dast.auth import create_client

    async def _run():
        cfg = Config()
        cfg.api_id = "PUT_YOUR_API_ID"
        cfg.api_hash = "valid_hash_123"

        with pytest.raises(RuntimeError, match="API credentials \u043d\u0435 \u043d\u0430\u0441\u0442\u0440\u043e\u0435\u043d\u044b"):
            await create_client(cfg)

    asyncio.run(_run())


def test_auth_placeholder_api_hash_rejected(tmp_path):
    import asyncio

    from tg_flowmap.dast.auth import create_client

    bad_cfg = Config(root=tmp_path, api_id=12345, api_hash="YOUR_TELEGRAM_API_HASH")
    with pytest.raises(RuntimeError, match="API credentials"):
        asyncio.run(create_client(bad_cfg))


def test_auth_hardens_session_file_and_dedicated_dir_permissions(tmp_path, monkeypatch, caplog):
    import asyncio
    import os
    import stat
    from pathlib import Path
    from types import SimpleNamespace

    import tg_flowmap.dast.auth as auth_mod

    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir()
    sess_base = sess_dir / "bot_session"
    sess_file = sess_dir / "bot_session.session"
    journal_file = sess_dir / "bot_session.session-journal"

    if os.name == "posix":
        os.chmod(sess_dir, 0o755)
        cfg = Config(root=tmp_path, api_id=12345, api_hash="0123456789abcdef", session_name="sessions/bot_session")
        with caplog.at_level("WARNING", logger="tg_flowmap.dast.auth"):
            client = asyncio.run(auth_mod.create_client(cfg))
        assert stat.S_IMODE(sess_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(sess_file.stat().st_mode) == 0o600
        client.session.close()

        os.chmod(sess_file, 0o644)
        journal_file.write_bytes(b"j")
        os.chmod(journal_file, 0o644)
        fake_client = SimpleNamespace(
            session=SimpleNamespace(filename=str(sess_file)),
            connect=lambda: asyncio.sleep(0),
            is_user_authorized=lambda: asyncio.sleep(0, result=True),
        )
        asyncio.run(auth_mod.ensure_authorized(fake_client))
        assert stat.S_IMODE(sess_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(journal_file.stat().st_mode) == 0o600
        return

    def key(path) -> str:
        return os.fspath(path).replace("\\", "/")

    modes: dict[str, int] = {key(sess_dir): 0o755}
    opened: list[tuple[str, int]] = []
    chmod_calls: list[tuple[str, int]] = []
    real_stat = Path.stat
    real_open = os.open
    real_close = os.close

    def fake_stat(self, *args, **kwargs):
        st = real_stat(self, *args, **kwargs)
        k = key(self)
        if k in modes:
            return os.stat_result(((st.st_mode & ~0o7777) | modes[k], *st[1:]))
        return st

    def fake_open(path, flags, mode=0o777):
        k = key(path)
        opened.append((k, mode))
        with open(os.fspath(path), "wb"):
            pass
        modes[k] = mode
        return real_open(os.fspath(path), os.O_RDONLY)

    def fake_chmod(path, mode):
        k = key(path)
        chmod_calls.append((k, mode))
        modes[k] = mode

    monkeypatch.setattr(auth_mod, "_is_posix", lambda: True)
    monkeypatch.setattr(Path, "stat", fake_stat)
    monkeypatch.setattr(auth_mod.os, "open", fake_open)
    monkeypatch.setattr(auth_mod.os, "close", real_close)
    monkeypatch.setattr(auth_mod.os, "chmod", fake_chmod)

    auth_mod.harden_session_permissions(sess_base, root_dir=tmp_path, precreate=True)
    assert (key(sess_dir), 0o700) in chmod_calls
    assert (key(sess_file), 0o600) in opened

    journal_file.write_bytes(b"j")
    modes[key(sess_file)] = 0o644
    modes[key(journal_file)] = 0o644
    fake_client = SimpleNamespace(
        session=SimpleNamespace(filename=str(sess_file)),
        connect=lambda: asyncio.sleep(0),
        is_user_authorized=lambda: asyncio.sleep(0, result=True),
    )
    with caplog.at_level("WARNING", logger="tg_flowmap.dast.auth"):
        asyncio.run(auth_mod.ensure_authorized(fake_client))
    assert (key(sess_file), 0o600) in chmod_calls
    assert (key(journal_file), 0o600) in chmod_calls
    assert "0600" in caplog.text


def test_shared_external_dir_not_chmodded_and_utf8_write_limit(tmp_path, monkeypatch):
    from pathlib import Path

    import tg_flowmap.dast.auth as auth_mod
    from tg_flowmap.core.fs_utils import atomic_write_bytes

    # Existing external shared dir must NOT be chmod'd when session lives outside root_dir
    shared_dir = tmp_path / "shared_tmp"
    shared_dir.mkdir()
    root_dir = tmp_path / "project"
    root_dir.mkdir()
    ext_sess = shared_dir / "my.session"
    ext_sess.write_bytes(b"s")
    chmod_calls = []

    real_stat = Path.stat
    monkeypatch.setattr(auth_mod, "_is_posix", lambda: True)
    monkeypatch.setattr(auth_mod.os, "chmod", lambda p, m: chmod_calls.append((str(p).replace("\\", "/"), m)))
    monkeypatch.setattr(
        Path,
        "stat",
        lambda self, *a, **kw: __import__("os").stat_result(((real_stat(self).st_mode & ~0o7777) | 0o755, *real_stat(self)[1:])),
    )
    auth_mod.harden_session_permissions(ext_sess, root_dir=root_dir, precreate=False)
    shared_dir_str = str(shared_dir).replace("\\", "/")
    assert shared_dir_str not in [p for p, _ in chmod_calls]
    assert any(p.endswith("/my.session") and m == 0o600 for p, m in chmod_calls)

    # Multi-byte UTF-8 temp filename stays <= 255 bytes
    cyr_target = tmp_path / ("я" * 120 + ".json")
    atomic_write_bytes(cyr_target, b"{}", mode=0o600)
    assert cyr_target.read_bytes() == b"{}"


def test_scheduler_rejects_bot_chat_id_mismatch(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import tg_flowmap.dast.scheduler as sched_mod
    from tg_flowmap.dast.ratelimit import FloodGate, GlobalLimiter
    from tg_flowmap.dast.safety import SafetyFilter
    from tg_flowmap.dast.state import State

    root_dir = tmp_path / "project"
    root_dir.mkdir()
    cfg = Config(root=root_dir, api_id=12345, api_hash="0123456789abcdef")
    state = State(cfg.db_path)
    try:
        state.register_bot("@reused_bot", chat_id=1001)
        with pytest.raises(ValueError, match="chat_id"):
            state.register_bot("@reused_bot", chat_id=2002)

        async def _fake_resolve(*_a, **_kw):
            return SimpleNamespace(id=2002, bot=True)

        monkeypatch.setattr(sched_mod, "_resolve_entity", _fake_resolve)
        handlers = []
        task, err = asyncio.run(
            sched_mod._setup_bot_runner(
                client=SimpleNamespace(),
                events=SimpleNamespace(),
                cfg=cfg,
                state=state,
                safety=SafetyFilter(cfg),
                manual_answers={},
                global_limiter=GlobalLimiter(0.01),
                flood_gate=FloodGate(),
                semaphore=asyncio.Semaphore(1),
                username="@reused_bot",
                resume=False,
                writers=[],
                crawlers={},
                handlers=handlers,
            )
        )
        assert task is None
        assert err and "mismatch" in err
        assert handlers == []
        assert state.bot_info("@reused_bot")["chat_id"] == 1001
    finally:
        state.close()


def test_create_client_uses_env_credentials_and_ensure_authorized_starts(tmp_path, monkeypatch):
    import asyncio
    import sys
    from types import ModuleType, SimpleNamespace

    import tg_flowmap.dast.auth as auth_mod

    created_args: list[tuple[str, int, str]] = []

    class FakeTelegramClient:
        def __init__(self, session_path: str, api_id: int, api_hash: str) -> None:
            created_args.append((session_path, api_id, api_hash))

    fake_telethon = ModuleType("telethon")
    fake_telethon.TelegramClient = FakeTelegramClient  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "telethon", fake_telethon)
    monkeypatch.setenv("TELEGRAM_API_ID", "555666")
    monkeypatch.setenv("TELEGRAM_API_HASH", "fedcba9876543210")

    cfg = Config(root=tmp_path, api_id=0, api_hash="", session_name="env_sess")
    client = asyncio.run(auth_mod.create_client(cfg))
    assert isinstance(client, FakeTelegramClient)
    assert created_args == [(str(cfg.session_path), 555666, "fedcba9876543210")]

    events: list[str] = []
    auth_state = {"ok": False}

    class FakeAuthClient:
        def __init__(self, filename: str) -> None:
            self.session = SimpleNamespace(filename=filename)

        async def connect(self) -> None:
            events.append("connect")

        async def is_user_authorized(self) -> bool:
            return auth_state["ok"]

        async def start(self) -> None:
            events.append("start")
            auth_state["ok"] = True

    sess_file = tmp_path / "env_sess.session"
    sess_file.write_bytes(b"s")
    assert asyncio.run(auth_mod.ensure_authorized(FakeAuthClient(str(sess_file)))) is True
    assert events == ["connect", "start"]


def test_auth_permission_helpers_handle_oserror_and_existing_file(tmp_path, monkeypatch, caplog):
    import tg_flowmap.dast.auth as auth_mod

    sess_file = tmp_path / "already.session"
    sess_file.write_bytes(b"x")
    auth_mod._precreate_session_file(sess_file)

    missing_file = tmp_path / "cannot_stat.session"
    with caplog.at_level("WARNING", logger="tg_flowmap.dast.auth"):
        auth_mod._chmod_if_too_open(missing_file, 0o600, "Права session-файла")
    assert "Не удалось ограничить права" in caplog.text

    def bad_resolve(self):
        raise OSError("resolve boom")

    monkeypatch.setattr(auth_mod.Path, "resolve", bad_resolve)
    caplog.clear()
    with caplog.at_level("WARNING", logger="tg_flowmap.dast.auth"):
        auth_mod._harden_session_dir(tmp_path / "sub", tmp_path, parent_was_missing=True)
    assert "Не удалось проверить права каталога" in caplog.text

    def bad_open(*_args, **_kwargs):
        raise OSError("open boom")

    monkeypatch.setattr(auth_mod.os, "open", bad_open)
    caplog.clear()
    with caplog.at_level("WARNING", logger="tg_flowmap.dast.auth"):
        auth_mod._precreate_session_file(tmp_path / "new.session")
    assert "Не удалось создать session-файл" in caplog.text

    assert isinstance(auth_mod._is_posix(), bool)


