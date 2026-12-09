from __future__ import annotations

import json
from pathlib import Path

from tg_flowmap.dast.config import Config, load_config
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

