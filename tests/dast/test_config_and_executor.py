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
