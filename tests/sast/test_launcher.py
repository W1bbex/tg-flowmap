import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from run import main
from tg_flowmap.launcher import ui
from tg_flowmap.launcher.actions import (
    clean_input_path,
    execute_sast_scan,
    interactive_menu,
)
from tg_flowmap.launcher.config_wizard import (
    is_telethon_configured,
    run_telegram_config_wizard,
)


def test_clean_input_path_quotes_and_resolution(tmp_path: Path):
    test_file = tmp_path / "test_bot.py"
    test_file.write_text("# bot", encoding="utf-8")

    # Raw quoted string
    quoted_input = f'"{test_file}"'
    resolved = clean_input_path(quoted_input)
    assert resolved is not None
    assert resolved == test_file.resolve()

    # Empty string
    assert clean_input_path("") is None
    assert clean_input_path("   ") is None

    # Non-existent path
    assert clean_input_path("non_existent_folder_abc_123") is None


def test_execute_sast_scan_generates_artifacts(tmp_path: Path):
    demo_path = Path(__file__).resolve().parent.parent.parent / "examples" / "sample_bot.py"
    assert demo_path.exists(), "examples/sample_bot.py must exist"

    with patch("webbrowser.open") as mock_open:
        exit_code = execute_sast_scan(demo_path, output_dir=tmp_path)
        assert exit_code == 0
        mock_open.assert_called_once()

    assert (tmp_path / "sample_bot_map.html").exists()
    assert (tmp_path / "sample_bot_report.md").exists()
    assert (tmp_path / "sample_bot_data.json").exists()


def test_interactive_menu_exit():
    with patch("builtins.input", side_effect=["0"]) as mock_input:
        interactive_menu()
        assert mock_input.call_count == 1


def test_interactive_menu_demo():
    with patch("builtins.input", side_effect=["4", "0"]), patch("tg_flowmap.launcher.actions.handle_demo_action") as mock_demo:
        interactive_menu()
        mock_demo.assert_called_once()


def test_main_with_drag_and_drop_argument():
    demo_path = Path(__file__).resolve().parent.parent.parent / "examples" / "sample_bot.py"
    with patch.object(sys, "argv", ["run.py", str(demo_path)]), patch("run.execute_sast_scan") as mock_sast, patch("run.wait_for_exit"):
        main()
        mock_sast.assert_called_once_with(demo_path.resolve())


def test_main_with_reserved_cli_command_delegates_to_cli(tmp_path: Path, monkeypatch):
    """Verify reserved CLI subcommands are not hijacked by drag-and-drop even if folder exists."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "sast").mkdir()  # Directory named 'sast' exists in CWD

    with patch.object(sys, "argv", ["run.py", "sast", "bot.py"]), patch("tg_flowmap.cli.main") as mock_cli:
        main()
        mock_cli.assert_called_once()


def test_is_telethon_configured(tmp_path: Path):
    cfg_file = tmp_path / "config.json"
    assert not is_telethon_configured(cfg_file)

    # Incomplete or placeholder
    cfg_file.write_text('{"api_id": 0, "api_hash": "YOUR_TELEGRAM_API_HASH"}', encoding="utf-8")
    assert not is_telethon_configured(cfg_file)

    # Valid config
    cfg_file.write_text('{"api_id": 12345678, "api_hash": "0123456789abcdef0123456789abcdef"}', encoding="utf-8")
    assert is_telethon_configured(cfg_file)


def test_run_telegram_config_wizard_quick(tmp_path: Path):
    cfg_file = tmp_path / "config.json"
    with (
        patch("builtins.input", side_effect=["1", "98765432"]),
        patch("getpass.getpass", return_value="abcdef0123456789abcdef0123456789"),
    ):
        success = run_telegram_config_wizard(cfg_file)
        assert success is True
        assert cfg_file.exists()
        assert is_telethon_configured(cfg_file)


def test_is_telethon_configured_string_api_id_and_corrupt_json(tmp_path: Path, caplog):
    import logging
    from tg_flowmap.launcher.config_wizard import get_telethon_status_summary

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text('{"api_id": "12345", "api_hash": "0123456789abcdef0123456789abcdef"}', encoding="utf-8")
    assert is_telethon_configured(cfg_file)

    cfg_file.write_text('{"api_id": true, "api_hash": "0123456789abcdef0123456789abcdef"}', encoding="utf-8")
    assert not is_telethon_configured(cfg_file)

    cfg_file.write_text("{bad json", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="tg_flowmap.launcher.config_wizard"):
        badge, ok = get_telethon_status_summary(cfg_file)
    assert ok is False
    assert "ошибка чтения JSON" in badge
    assert any("Ошибка чтения" in rec.message for rec in caplog.records)


def test_run_py_prefers_existing_demo_folder_and_waits_on_interrupt(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    demo_dir = tmp_path / "demo"
    demo_dir.mkdir()

    with (
        patch.object(sys, "argv", ["run.py", "demo"]),
        patch("run.execute_sast_scan", return_value=0) as mock_sast,
        patch("run.handle_demo_action") as mock_demo,
        patch("run.wait_for_exit") as mock_wait,
    ):
        main()
        mock_sast.assert_called_once_with(demo_dir.resolve())
        mock_demo.assert_not_called()
        mock_wait.assert_called_once()

    with (
        patch.object(sys, "argv", ["run.py", "config"]),
        patch("run.handle_config_action", side_effect=KeyboardInterrupt),
        patch("run.wait_for_exit") as mock_wait,
    ):
        main()
        mock_wait.assert_called_once()


def test_interactive_menu_reprompts_on_invalid_input_and_loops_back():
    with (
        patch("builtins.input", side_effect=["typo", "4", "Q"]),
        patch("tg_flowmap.launcher.actions.handle_demo_action") as mock_demo,
    ):
        interactive_menu()
        mock_demo.assert_called_once()


def test_execute_sast_scan_uses_getpass_for_token_in_non_interactive_mode(tmp_path: Path, monkeypatch):
    bot_file = tmp_path / "emo_bot.py"
    bot_file.write_text(
        """
@router.message(Command("start"))
async def cmd_start(message):
    await message.answer('<tg-emoji emoji-id="543210001">⭐</tg-emoji> Hi')
""",
        encoding="utf-8",
    )
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)

    with (
        patch("sys.stdin.isatty", return_value=True),
        patch("tg_flowmap.launcher.actions.is_interactive", return_value=False),
        patch("getpass.getpass", return_value="") as mock_getpass,
        patch("tg_flowmap.launcher.actions.run_analysis", return_value=0),
        patch("tg_flowmap.launcher.actions.open_in_browser"),
    ):
        assert execute_sast_scan(bot_file, output_dir=tmp_path / "out") == 0
        mock_getpass.assert_called_once()


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_wizard_opens_requested_template_and_reads_edited_settings(tmp_path, monkeypatch, platform):
    """Run the template branch while replacing only console input and the editor."""
    import tg_flowmap.launcher.config_wizard as config_wizard

    cfg_path = tmp_path / "chosen-config.json"
    answers = iter(["2", ""])
    monkeypatch.setattr(config_wizard, "is_interactive", lambda: False)
    monkeypatch.setattr(config_wizard, "SCRIPT_DIR", tmp_path)
    monkeypatch.setattr(ui.sys, "platform", platform)
    monkeypatch.setattr("builtins.input", lambda *_: next(answers))

    def edit_config(path):
        assert Path(path) == cfg_path
        initial = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert initial["api_id"] == 0
        cfg_path.write_text(json.dumps({
            "api_id": 12345678, "api_hash": "0123456789abcdef0123456789abcdef",
        }), encoding="utf-8")

    if platform == "win32":
        editor = MagicMock(side_effect=edit_config)
        monkeypatch.setattr(ui.os, "startfile", editor, raising=False)
        expected = cfg_path
    else:
        editor = MagicMock(side_effect=lambda command: edit_config(command[-1]))
        monkeypatch.setattr(ui.subprocess, "Popen", editor)
        expected = ["open" if platform == "darwin" else "xdg-open", str(cfg_path)]

    assert config_wizard.run_telegram_config_wizard(cfg_path) is True
    editor.assert_called_once_with(expected)
    assert json.loads(cfg_path.read_text(encoding="utf-8"))["api_id"] == 12345678

