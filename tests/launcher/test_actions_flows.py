"""Behavioral tests for non-interactive CLI/launcher flows in `tg_flowmap.launcher.actions`."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from tg_flowmap.launcher import actions


def test_print_status_line_plain_and_emoji_lookup(capsys, tmp_path: Path) -> None:
    with patch.object(actions, "HAS_RICH_UI", False):
        actions._print_status_line("oops", prefix="[ERROR] ")
    assert "[ERROR] oops" in capsys.readouterr().out

    with patch("tg_flowmap.sast.emoji.get_default_cache_dir", return_value=None):
        assert set(actions._find_uncached_emoji_ids({"1", "2"})) == {"1", "2"}

    with (
        patch("tg_flowmap.sast.emoji.get_default_cache_dir", return_value=tmp_path),
        patch("tg_flowmap.sast.emoji.load_cached_emoji", side_effect=lambda eid, _d: "data:x" if eid == "1" else None),
    ):
        assert actions._find_uncached_emoji_ids({"1", "2"}) == ["2"]


def test_handle_sast_action_cancel_invalid_and_valid(tmp_path: Path, capsys) -> None:
    bot_file = tmp_path / "bot.py"
    bot_file.write_text("# bot", encoding="utf-8")

    with (
        patch.object(actions, "HAS_RICH_UI", False),
        patch.object(actions, "is_interactive", return_value=False),
        patch("builtins.input", return_value=""),
        patch.object(actions, "execute_sast_scan") as mock_scan,
    ):
        actions.handle_sast_action()
        mock_scan.assert_not_called()

    with (
        patch.object(actions, "HAS_RICH_UI", False),
        patch.object(actions, "is_interactive", return_value=False),
        patch("builtins.input", return_value=str(tmp_path / "missing.py")),
        patch.object(actions, "execute_sast_scan") as mock_scan,
    ):
        actions.handle_sast_action()
        mock_scan.assert_not_called()
    assert "[ERROR]" in capsys.readouterr().out

    with (
        patch.object(actions, "HAS_RICH_UI", False),
        patch.object(actions, "is_interactive", return_value=False),
        patch("builtins.input", return_value=str(bot_file)),
        patch.object(actions, "execute_sast_scan", return_value=0) as mock_scan,
    ):
        actions.handle_sast_action()
        mock_scan.assert_called_once_with(bot_file)


def test_handle_dast_action_flows(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.json"
    out_dir = tmp_path / "out"

    with (
        patch.object(actions, "HAS_RICH_UI", False),
        patch.object(actions, "is_interactive", return_value=False),
        patch.object(actions, "get_config_path", return_value=cfg_file),
        patch.object(actions, "is_telethon_configured", return_value=False),
        patch.object(actions, "run_telegram_config_wizard", return_value=False),
        patch.object(actions, "run_dast_scan") as mock_dast,
    ):
        actions.handle_dast_action()
        mock_dast.assert_not_called()

    with (
        patch.object(actions, "HAS_RICH_UI", False),
        patch.object(actions, "is_interactive", return_value=False),
        patch.object(actions, "get_config_path", return_value=cfg_file),
        patch.object(actions, "get_output_dir", return_value=out_dir),
        patch.object(actions, "is_telethon_configured", return_value=True),
        patch("builtins.input", return_value="@demo_bot"),
        patch.object(actions, "run_dast_scan", return_value=0) as mock_dast,
        patch.object(actions, "open_in_browser") as mock_open,
    ):
        actions.handle_dast_action()
        mock_dast.assert_called_once_with(bot_target="@demo_bot", output_dir=out_dir, config_path=cfg_file)
        mock_open.assert_called_once_with(out_dir / "demo_bot" / "map.html")


def test_handle_compare_and_demo_actions(tmp_path: Path, capsys) -> None:
    out_dir = tmp_path / "out"
    demo_file = tmp_path / "sample_bot.py"

    with (
        patch.object(actions, "HAS_RICH_UI", False),
        patch.object(actions, "is_interactive", return_value=False),
        patch("builtins.input", side_effect=["", ""]),
        patch.object(actions, "run_compare") as mock_cmp,
    ):
        actions.handle_compare_action()
        mock_cmp.assert_not_called()

    with (
        patch.object(actions, "HAS_RICH_UI", False),
        patch.object(actions, "is_interactive", return_value=False),
        patch.object(actions, "get_output_dir", return_value=out_dir),
        patch("builtins.input", side_effect=['"@bot_a"', "'@bot_b'"]),
        patch.object(actions, "run_compare") as mock_cmp,
    ):
        actions.handle_compare_action()
        mock_cmp.assert_called_once_with(target_a="@bot_a", target_b="@bot_b", output_dir=out_dir)

    with (
        patch.object(actions, "HAS_RICH_UI", False),
        patch.object(actions, "get_demo_bot_path", return_value=demo_file),
        patch.object(actions, "execute_sast_scan") as mock_scan,
    ):
        actions.handle_demo_action()
        mock_scan.assert_not_called()
    assert "[ERROR]" in capsys.readouterr().out

    demo_file.write_text("# demo", encoding="utf-8")
    with (
        patch.object(actions, "HAS_RICH_UI", False),
        patch.object(actions, "get_demo_bot_path", return_value=demo_file),
        patch.object(actions, "execute_sast_scan", return_value=0) as mock_scan,
    ):
        actions.handle_demo_action()
        mock_scan.assert_called_once_with(demo_file)


def test_menu_choice_prompt_and_dispatch_plain(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.json"
    with (
        patch.object(actions, "HAS_RICH_UI", False),
        patch.object(actions, "is_interactive", return_value=False),
        patch.object(actions, "get_telethon_status_summary", return_value=("off", False)),
        patch("builtins.input", return_value="1"),
    ):
        assert actions._prompt_menu_choice(cfg_file) == ("sast", False)

    with (
        patch.object(actions, "HAS_RICH_UI", False),
        patch.object(actions, "is_interactive", return_value=False),
        patch.object(actions, "get_telethon_status_summary", return_value=("off", False)),
        patch("builtins.input", return_value="99"),
    ):
        assert actions._prompt_menu_choice(cfg_file) == (None, True)

    called: list[str] = []
    with (
        patch.object(actions, "HAS_RICH_UI", False),
        patch.object(actions, "is_interactive", return_value=False),
        patch.object(actions, "get_config_path", return_value=cfg_file),
        patch.object(actions, "get_telethon_status_summary", return_value=("off", False)),
        patch.object(actions, "handle_demo_action", lambda: called.append("demo")),
        patch("builtins.input", side_effect=["99", "4", "0"]),
    ):
        actions.interactive_menu()
    assert called == ["demo"]


def test_prompt_emoji_token_plain_and_missing_target(tmp_path: Path) -> None:
    with (
        patch.object(actions, "HAS_RICH_UI", False),
        patch.object(actions, "is_interactive", return_value=False),
        patch("getpass.getpass", return_value=" 123:abc "),
    ):
        assert actions._prompt_emoji_token(2) == "123:abc"

    assert actions.execute_sast_scan(tmp_path / "no_such_dir") == 1


def test_find_uncached_emoji_ids_filters_non_numeric() -> None:
    with patch("tg_flowmap.sast.emoji.get_default_cache_dir", return_value=None):
        assert actions._find_uncached_emoji_ids({"not-an-id", "123456", "٥٦٧"}) == ["123456"]


def test_execute_sast_scan_does_not_hold_lock_during_parse(tmp_path: Path) -> None:
    bot = tmp_path / "bot.py"
    bot.write_text("# ok", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    locks_during_parse: list[Path] = []

    def spy_parse(self, path):
        locks_during_parse.extend(out.glob(".*.sast.lock"))

    with (
        patch.object(actions.AstParser, "parse_file", spy_parse),
        patch.object(actions, "load_env_token", return_value=None),
        patch.object(actions, "run_analysis", return_value=0),
        patch.object(actions, "open_in_browser"),
    ):
        assert actions.execute_sast_scan(bot, out) == 0
    assert locks_during_parse == []


def test_diagnose_telethon_config_validates_types_placeholders_and_env(tmp_path: Path, monkeypatch) -> None:
    import json

    from tg_flowmap.launcher import config_wizard

    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"api_id": 123, "api_hash": ["bad"]}), encoding="utf-8")
    monkeypatch.delenv("TELEGRAM_API_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_API_HASH", raising=False)
    assert config_wizard._diagnose_telethon_config(cfg)[0] is False

    cfg.write_text(json.dumps({"api_id": 123, "api_hash": "PUT_YOUR_HASH_HERE"}), encoding="utf-8")
    assert config_wizard._diagnose_telethon_config(cfg)[0] is False

    monkeypatch.setenv("TELEGRAM_API_ID", "456")
    monkeypatch.setenv("TELEGRAM_API_HASH", "0123456789abcdef")
    ok, api_id, err = config_wizard._diagnose_telethon_config(tmp_path / "missing.json")
    assert (ok, api_id, err) == (True, 456, None)
