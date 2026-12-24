from __future__ import annotations

import json
from pathlib import Path

import pytest

from tg_flowmap.dast.config import Config, load_config, load_manual_answers
from tg_flowmap.dast.navigation_executor import NavigationExecutor
from tg_flowmap.dast.navigation_graph import NavigationGraph
from tg_flowmap.dast.safety import SafetyFilter


def test_to_button_ref_preserves_requires_password_and_handles_null_coords():
    executor = NavigationExecutor("@bot", None, NavigationGraph("@bot"), None)
    btn = executor.to_button_ref(
        {
            "row": None,
            "col": None,
            "label": None,
            "button_type": None,
            "requires_password": True,
        },
        msg_id=42,
    )
    assert btn.row == 0
    assert btn.col == 0
    assert btn.label == ""
    assert btn.button_type == "callback"
    assert btn.requires_password is True
    assert btn.message_id == 42


def test_load_config_ignores_null_fields_and_save_creates_parents_atomically(tmp_path: Path):
    cfg_path = tmp_path / "nested" / "config.json"
    cfg = Config(api_id=123, api_hash="abc", root=tmp_path)
    cfg.save(cfg_path)
    assert cfg_path.is_file()

    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    raw["max_depth"] = None
    raw["danger_words"] = None
    raw["bots"] = None
    raw["custom_output_dir"] = None
    cfg_path.write_text(json.dumps(raw), encoding="utf-8")

    loaded = load_config(cfg_path)
    assert loaded.max_depth == 8
    assert loaded.bots == []
    assert loaded.custom_output_dir is None
    assert len(loaded.danger_words) > 0
    SafetyFilter(loaded)


def test_navigation_executor_does_not_corrupt_ascii_callbacks():
    """Ensures callback strings of 4 chars (like 'menu', 'user') are not decoded to garbage."""
    executor = NavigationExecutor("@dummy", None, None, None)
    inst = {"label": "Menu", "callback_data": "menu", "button_type": "callback"}
    btn_ref = executor._to_button_ref(inst, 123)
    assert btn_ref.callback_data == b"menu"

    inst_user = {"label": "User", "callback_data": "user", "button_type": "callback"}
    btn_user = executor._to_button_ref(inst_user, 123)
    assert btn_user.callback_data == b"user"


def test_navigator_outcome_cb_parameter():
    """Verifies PressOutcome callback parameter doesn't raise TypeError."""
    from tg_flowmap.dast.models import CallbackResult, PressOutcome

    cb = CallbackResult(alert=False)
    outcome = PressOutcome(kind="error", action_id="a1", error="rpc_err", callback=cb)
    assert outcome.kind == "error"
    assert outcome.callback == cb


def test_navigation_executor_answer_only():
    """Ensures answer_only callback is treated as success without breaking graph step."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from tg_flowmap.dast.models import CallbackResult, PressOutcome

    mock_nav = MagicMock()
    mock_outcome = PressOutcome(kind="answer_only", message=None, callback=CallbackResult(alert=True, message="Toast!"))
    mock_nav.press_button = AsyncMock(return_value=mock_outcome)
    executor = NavigationExecutor("@dummy", mock_nav, None, None)

    async def fake_observe(out):
        return None, None, None

    action = {"action_id": "act1", "label": "Click", "button_type": "callback", "row": 0, "col": 0}
    current_msg = MagicMock(id=100)

    result = asyncio.run(
        executor.execute_action_by_id(action, current_msg, [action], fake_observe)
    )
    assert result.success is True
    assert result.reason == "answer_only"
    assert result.outcome == mock_outcome


def test_to_button_ref_handles_invalid_base64_callback():
    executor = NavigationExecutor("@bot", None, NavigationGraph("@bot"), None)
    btn = executor.to_button_ref(
        {"row": 0, "col": 0, "label": "Broken", "button_type": "callback", "callback_b64": "!!!not-base64!!!"},
        msg_id=10,
    )
    assert btn.callback_data is None
    assert btn.label == "Broken"


def test_config_bots_dedupe_and_validation(tmp_path):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({
        "api_id": 1, "api_hash": "h",
        "bots": ["@alpha", "alpha", "", "@Beta", None],
    }), encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(cfg_file)

    cfg_file.write_text(json.dumps({
        "api_id": 1, "api_hash": "h",
        "bots": ["@alpha", "alpha", "", "beta", "@Gamma"],
    }), encoding="utf-8")
    cfg = load_config(cfg_file)
    assert cfg.bots == ["@alpha", "@beta", "@gamma"]


def test_config_bots_wrong_type_rejected(tmp_path):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({"api_id": 1, "api_hash": "h", "bots": "@single_string"}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        load_config(cfg_file)


def test_manual_answers_loaded_from_config_root(tmp_path):
    (tmp_path / "manual_answers.json").write_text(json.dumps({"@b": {"screens": []}}), encoding="utf-8")
    data = load_manual_answers(tmp_path / "manual_answers.json")
    assert "@b" in data


def test_dast_config_to_dict_json_serializable(tmp_path: Path) -> None:
    """Verifies that custom_output_dir Path serializes cleanly in to_dict() and save()."""
    cfg = Config(root=tmp_path, custom_output_dir=tmp_path / "custom")
    d = cfg.to_dict()
    assert isinstance(d["custom_output_dir"], str)
    dumped = json.dumps(d)
    assert "custom" in dumped

    save_file = tmp_path / "cfg.json"
    cfg.save(save_file)
    assert save_file.exists()


def test_setup_logging_is_idempotent(tmp_path: Path):
    import logging

    from tg_flowmap.dast.logging_setup import setup_logging

    log_dir = tmp_path / "logs"
    root_log = logging.getLogger()
    tl_log = logging.getLogger("telethon")
    original = {log: (list(log.handlers), log.level, log.propagate) for log in (root_log, tl_log)}
    added_handlers = set()
    before_count = len(tl_log.handlers)
    try:
        setup_logging(log_dir=log_dir)
        setup_logging(log_dir=log_dir)
        assert len(tl_log.handlers) == before_count + 1
        for log, (handlers, _, _) in original.items():
            added_handlers.update(set(log.handlers) - set(handlers))
    finally:
        for log, (handlers, level, propagate) in original.items():
            for h in set(log.handlers) - set(handlers):
                log.removeHandler(h)
                added_handlers.add(h)
            log.setLevel(level)
            log.propagate = propagate
        for h in added_handlers:
            h.close()


def test_telethon_logging_rotation_to_file(tmp_path):
    """Real log records rotate into two backups after reaching the size limit."""
    import logging

    from tg_flowmap.dast.logging_setup import setup_logging

    log_dir = tmp_path / "logs"
    root = logging.getLogger()
    telethon = logging.getLogger("telethon")
    original = {logger: (list(logger.handlers), logger.level, logger.propagate) for logger in (root, telethon)}
    added_handlers = set()
    try:
        setup_logging(log_dir=log_dir, max_mb=0.001, backup_count=2)
        for logger, (handlers, _, _) in original.items():
            added_handlers.update(set(logger.handlers) - set(handlers))
        for number in range(30):
            telethon.info("event-%02d %s", number, "x" * 200)
        telethon.info("latest-record-marker")
        for handler in added_handlers:
            handler.flush()
        assert {path.name for path in log_dir.iterdir()} == {"telethon.log", "telethon.log.1", "telethon.log.2"}
        assert "latest-record-marker" in (log_dir / "telethon.log").read_text(encoding="utf-8")
        assert "event-" in (log_dir / "telethon.log.1").read_text(encoding="utf-8")
        assert "event-" in (log_dir / "telethon.log.2").read_text(encoding="utf-8")
    finally:
        for logger, (handlers, level, propagate) in original.items():
            for handler in set(logger.handlers) - set(handlers):
                logger.removeHandler(handler)
                added_handlers.add(handler)
            logger.setLevel(level)
            logger.propagate = propagate
        for handler in added_handlers:
            handler.close()


def test_config_contract_and_soft_migration():
    """Verifies normalization and soft migration of legacy/invalid Config values."""
    assert Config(navigation_mode="replay").navigation_mode == "legacy"
    assert Config(navigation_mode="legacy").navigation_mode == "legacy"
    assert Config(navigation_mode="frontier_first").navigation_mode == "graph"
    assert Config(navigation_mode="graph").navigation_mode == "graph"
    assert Config(navigation_mode="UNKNOWN_MODE").navigation_mode == "graph"

    assert Config(frontier_strategy="locality").frontier_strategy == "graph_locality"
    assert Config(frontier_strategy="graph_locality").frontier_strategy == "graph_locality"
    assert Config(frontier_strategy="graph_only").frontier_strategy == "graph_only"
    assert Config(frontier_strategy="bfs").frontier_strategy == "bfs"
    assert Config(frontier_strategy="dfs").frontier_strategy == "dfs"
    assert Config(frontier_strategy="UNKNOWN_STRAT").frontier_strategy == "graph_locality"


def test_speed_profiles_defaults_and_json_overrides(tmp_path: Path):
    default_cfg = Config(root=tmp_path)
    assert default_cfg.speed_profile == "balanced"
    assert default_cfg.adaptive_stabilization is True
    assert default_cfg.delay_min == 0.3
    assert default_cfg.delay_max == 0.7
    assert default_cfg.wait_stabilization == 0.9
    assert default_cfg.start_cooldown == 6.0

    safe_cfg = Config(root=tmp_path, speed_profile="safe")
    assert safe_cfg.speed_profile == "safe"
    assert safe_cfg.delay_min == 2.0
    assert safe_cfg.delay_max == 5.0
    assert safe_cfg.wait_stabilization == 3.0
    assert safe_cfg.start_cooldown == 20.0

    fast_cfg = Config(root=tmp_path, speed_profile="FAST")
    assert fast_cfg.speed_profile == "fast"
    assert fast_cfg.delay_min == 0.1
    assert fast_cfg.delay_max == 0.2
    assert fast_cfg.wait_response_timeout == 10.0
    assert fast_cfg.start_cooldown == 5.0

    cfg_path = tmp_path / "profile_override.json"
    cfg_path.write_text(
        json.dumps({"speed_profile": "safe", "delay_min": 0.4, "delay_max": 0.8}),
        encoding="utf-8",
    )
    loaded = load_config(cfg_path)
    assert loaded.speed_profile == "safe"
    assert loaded.delay_min == 0.4
    assert loaded.delay_max == 0.8
    assert loaded.wait_stabilization == 3.0
    assert loaded.start_cooldown == 20.0

    loaded.apply_speed_profile("fast")
    assert loaded.speed_profile == "fast"
    assert loaded.delay_min == 0.1
    assert loaded.delay_max == 0.2


def test_strict_allowlist_config_roundtrip_and_force_reply_executor_block(tmp_path: Path):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from telethon.tl.types import ReplyKeyboardForceReply

    default_cfg = Config(root=tmp_path)
    assert default_cfg.strict_allowlist is False

    cfg = Config(root=tmp_path, strict_allowlist=True)
    cfg_path = tmp_path / "strict_cfg.json"
    cfg.save(cfg_path)
    reloaded = load_config(cfg_path)
    assert reloaded.strict_allowlist is True

    mock_nav = MagicMock()
    mock_nav.press_button = AsyncMock()
    executor = NavigationExecutor("@bot", mock_nav, NavigationGraph("@bot"), SafetyFilter(default_cfg))
    action = {"action_id": "act1", "label": "Каталог", "button_type": "callback", "row": 0, "col": 0}
    msg = MagicMock(id=10, raw_text="Нейтральный текст", reply_markup=ReplyKeyboardForceReply(single_use=True))

    async def fake_observe(out):
        return None, None, None

    res = asyncio.run(executor.execute_action_by_id(action, msg, [action], fake_observe))
    assert res.success is False
    assert res.reason == "button_blocked_by_safety: input_required_screen"
    mock_nav.press_button.assert_not_called()


def test_live_safety_blocks_reply_force_reply_variant(tmp_path):
    from unittest.mock import MagicMock

    from tg_flowmap.dast.live_safety import check_live_button_safety, message_has_force_reply

    class ReplyForceReply:
        pass

    msg = MagicMock(id=11, raw_text="Нейтральный текст", reply_markup=ReplyForceReply())
    assert message_has_force_reply(msg) is True
    ok, reason = check_live_button_safety(
        SafetyFilter(Config(root=tmp_path)),
        label="Каталог",
        button_type="callback",
        current_msg=msg,
    )
    assert ok is False
    assert reason == "input_required_screen"


def test_config_sanitizes_non_finite_floats_and_blocks_session_traversal(tmp_path):
    import pytest

    cfg = Config(
        root=tmp_path,
        delay_min=float("inf"),
        media_max_size_mb=float("inf"),
        telethon_log_max_mb=float("nan"),
        max_restarts_per_bot=-5,
        session_name="../../outside/sess",
    )
    assert cfg.delay_min == 0.3
    assert cfg.media_max_size_bytes == int(20.0 * 1024 * 1024)
    assert cfg.telethon_log_max_mb == 10.0
    assert cfg.max_restarts_per_bot == 0
    with pytest.raises(ValueError, match="session_name"):
        _ = cfg.session_path

