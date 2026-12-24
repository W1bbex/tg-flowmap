from __future__ import annotations

import json
import subprocess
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


def test_clean_input_path_windows_illegal_characters():
    """Verify clean_input_path rejects invalid path strings without crashing."""
    assert clean_input_path("C:\\invalid*dir?:name<>|") is None
    assert clean_input_path("") is None
    assert clean_input_path("   ") is None


def test_clean_input_path_quotes_and_resolution(tmp_path: Path):
    test_file = tmp_path / "test_bot.py"
    test_file.write_text("# bot", encoding="utf-8")

    quoted_input = f'"{test_file}"'
    resolved = clean_input_path(quoted_input)
    assert resolved is not None
    assert resolved == test_file.resolve()

    assert clean_input_path("") is None
    assert clean_input_path("   ") is None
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
    (tmp_path / "sast").mkdir()

    with patch.object(sys, "argv", ["run.py", "sast", "bot.py"]), patch("tg_flowmap.cli.main") as mock_cli:
        main()
        mock_cli.assert_called_once()


def test_is_telethon_configured(tmp_path: Path):
    cfg_file = tmp_path / "config.json"
    assert not is_telethon_configured(cfg_file)

    cfg_file.write_text('{"api_id": 0, "api_hash": "YOUR_TELEGRAM_API_HASH"}', encoding="utf-8")
    assert not is_telethon_configured(cfg_file)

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
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 130
        mock_wait.assert_called_once()


def test_interactive_menu_reprompts_on_invalid_input_and_loops_back():
    with (
        patch("builtins.input", side_effect=["typo", "4", "Q"]),
        patch("tg_flowmap.launcher.actions.handle_demo_action") as mock_demo,
    ):
        interactive_menu()
        mock_demo.assert_called_once()


def test_execute_sast_scan_uses_getpass_for_token_in_non_interactive_mode(tmp_path: Path, monkeypatch):
    import tg_flowmap.core.env as env_mod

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
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(env_mod, "__file__", str(tmp_path / "pkg" / "core" / "env.py"))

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
        assert config_wizard.run_telegram_config_wizard(cfg_path) is True
        editor.assert_called_once_with(cfg_path)
    else:
        editor = MagicMock(side_effect=lambda command, **kwargs: edit_config(command[-1]))
        monkeypatch.setattr(ui.subprocess, "Popen", editor)
        assert config_wizard.run_telegram_config_wizard(cfg_path) is True
        expected_cmd = ["open" if platform == "darwin" else "xdg-open", str(cfg_path)]
        editor.assert_called_once_with(
            expected_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    assert json.loads(cfg_path.read_text(encoding="utf-8"))["api_id"] == 12345678


def test_launcher_option_a_installed_vs_repo_paths(tmp_path: Path, monkeypatch):
    assert ui.is_repo_checkout() is True
    assert ui.get_work_dir() == ui.SCRIPT_DIR
    assert ui.get_config_path() == ui.SCRIPT_DIR / "config.json"
    assert ui.get_demo_bot_path() == ui.SCRIPT_DIR / "examples" / "sample_bot.py"

    fake_site = tmp_path / "site-packages"
    fake_site.mkdir()
    work_dir = tmp_path / "user_project"
    work_dir.mkdir()
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    monkeypatch.setattr(ui, "SCRIPT_DIR", fake_site)
    monkeypatch.chdir(work_dir)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))

    assert ui.is_repo_checkout() is False
    assert ui.get_work_dir() == work_dir
    assert ui.get_output_dir() == work_dir / "output"
    assert ui.get_config_path() == fake_home / ".config" / "tg-flowmap" / "config.json"
    assert ui.get_demo_bot_path() == ui.PACKAGE_DATA_DIR / "sample_bot.py"
    assert ui.get_demo_bot_path().is_file()

    local_cfg = work_dir / "config.json"
    local_cfg.write_text("{}", encoding="utf-8")
    assert ui.get_config_path() == local_cfg

    (fake_site / "ghost.py").write_text("# pkg", encoding="utf-8")
    assert ui.clean_input_path("ghost.py") is None


def test_quick_configure_telethon_rejects_non_ascii_and_placeholder_in_interactive(tmp_path: Path, monkeypatch):
    import tg_flowmap.launcher.config_wizard as config_wizard

    captured_validators = {}

    class FakePrompt:
        def __init__(self, answer):
            self._answer = answer

        def ask(self):
            return self._answer

    class FakeQuestionary:
        @staticmethod
        def text(prompt, validate=None, **kwargs):
            captured_validators["api_id"] = validate
            return FakePrompt("123456")

        @staticmethod
        def password(prompt, validate=None, **kwargs):
            captured_validators["api_hash"] = validate
            return FakePrompt("abcdef0123456789abcdef0123456789")

    monkeypatch.setattr(config_wizard, "is_interactive", lambda: True)
    monkeypatch.setattr(config_wizard, "questionary", FakeQuestionary)

    cfg_path = tmp_path / "nested" / "config.json"
    assert config_wizard._quick_configure_telethon(cfg_path) is True
    assert cfg_path.is_file()

    id_check = captured_validators["api_id"]
    hash_check = captured_validators["api_hash"]
    assert id_check("²") is not True
    assert id_check("0") is not True
    assert id_check("42") is True
    assert hash_check("YOUR_TELEGRAM_API_HASH") is not True
    assert hash_check("short") is not True
    assert hash_check("abcdef0123456789abcdef0123456789") is True


def test_execute_sast_scan_skips_token_prompt_when_emojis_cached_and_defers_output(tmp_path: Path, monkeypatch):
    cache_dir = tmp_path / "emoji_cache"
    cache_dir.mkdir()
    (cache_dir / "543210001.png").write_bytes(b"png")

    bot_file = tmp_path / "cached_bot.py"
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
    monkeypatch.setattr("tg_flowmap.sast.emoji.get_default_cache_dir", lambda: cache_dir)

    with (
        patch("sys.stdin.isatty", return_value=True),
        patch("tg_flowmap.launcher.actions.is_interactive", return_value=False),
        patch("getpass.getpass", side_effect=AssertionError("must not prompt for cached emojis")),
        patch("tg_flowmap.launcher.actions.run_analysis", return_value=0),
        patch("tg_flowmap.launcher.actions.open_in_browser"),
    ):
        assert execute_sast_scan(bot_file, output_dir=tmp_path / "out") == 0

    missing_out = tmp_path / "never_created"
    assert execute_sast_scan(tmp_path / "missing.py", output_dir=missing_out) == 1
    assert not missing_out.exists()


def test_handle_dast_action_rejects_lone_at_in_non_interactive(tmp_path: Path, monkeypatch):
    import tg_flowmap.launcher.actions as actions

    cfg = tmp_path / "config.json"
    cfg.write_text('{"api_id": 123, "api_hash": "abcdef0123456789"}', encoding="utf-8")
    monkeypatch.setattr(actions, "get_config_path", lambda: cfg)
    monkeypatch.setattr(actions, "is_interactive", lambda: False)

    with (
        patch("builtins.input", return_value="@"),
        patch("tg_flowmap.launcher.actions.run_dast_scan", side_effect=AssertionError("must reject '@'")),
    ):
        actions.handle_dast_action()


def test_launcher_ui_and_actions_importable(tmp_path: Path):
    from tg_flowmap.launcher.actions import RESERVED_CLI_COMMANDS
    from tg_flowmap.launcher.config_wizard import is_telethon_configured
    from tg_flowmap.launcher.ui import clean_input_path as ui_clean_input_path

    sample = tmp_path / "bot_entry.py"
    sample.write_text("# bot", encoding="utf-8")
    assert ui_clean_input_path(f'"{sample}"') == sample.resolve()

    cfg_path = tmp_path / "config.json"
    assert is_telethon_configured(cfg_path) is False
    cfg_path.write_text('{"api_id": 42, "api_hash": "0123456789abcdef"}', encoding="utf-8")
    assert is_telethon_configured(cfg_path) is True
    assert {"sast", "dast", "compare"}.issubset(RESERVED_CLI_COMMANDS)


def test_quick_configure_telethon_preserves_existing_settings(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    original = {
        "api_id": 111,
        "api_hash": "old_hash_value_12345",
        "session_name": "custom_session",
        "bots": ["@shop_bot", "@helper_bot"],
        "language": "en",
        "delay_min": 4.5,
        "delay_max": 9.0,
        "max_depth": 12,
        "max_actions_per_bot": 777,
        "custom_flag": {"keep": True},
    }
    cfg_path.write_text(json.dumps(original, ensure_ascii=False, indent=2), encoding="utf-8")

    with (
        patch("builtins.input", side_effect=["1", "222333"]),
        patch("getpass.getpass", return_value="new_hash_value_67890"),
    ):
        assert run_telegram_config_wizard(cfg_path) is True

    updated = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert updated["api_id"] == 222333
    assert updated["api_hash"] == "new_hash_value_67890"
    for key in ("session_name", "bots", "language", "delay_min", "delay_max", "max_depth", "max_actions_per_bot", "custom_flag"):
        assert updated[key] == original[key]


def test_quick_configure_telethon_leaves_corrupt_or_non_dict_config_untouched(tmp_path: Path):
    from tg_flowmap.launcher.config_wizard import _quick_configure_telethon

    for filename, raw_bytes in (
        ("corrupt.json", b"{not valid json"),
        ("utf16.json", '{"api_id": 123, "bots": ["@a"]}'.encode("utf-16")),
        ("list.json", b'["not", "a", "dict"]'),
    ):
        cfg_path = tmp_path / filename
        cfg_path.write_bytes(raw_bytes)
        with patch("builtins.input", side_effect=AssertionError("must abort before prompting on unreadable config")):
            assert _quick_configure_telethon(cfg_path) is False
        assert cfg_path.read_bytes() == raw_bytes


def test_utf16_config_does_not_crash_diagnosis_or_interactive_menu(tmp_path: Path, monkeypatch):
    import tg_flowmap.launcher.actions as actions
    from tg_flowmap.launcher.config_wizard import get_telethon_status_summary

    cfg_path = tmp_path / "config.json"
    cfg_path.write_bytes('{"api_id": 123, "api_hash": "abcdef0123456789"}'.encode("utf-16"))

    badge, ok = get_telethon_status_summary(cfg_path)
    assert ok is False
    assert "кодировки" in badge

    monkeypatch.setattr(actions, "get_config_path", lambda: cfg_path)
    monkeypatch.setattr(actions, "is_interactive", lambda: False)
    with (
        patch("builtins.input", side_effect=["4", "0"]),
        patch("tg_flowmap.launcher.actions.handle_demo_action") as mock_demo,
    ):
        interactive_menu()
        mock_demo.assert_called_once()


def test_execute_sast_scan_and_run_analysis_reject_non_py_file(tmp_path: Path):
    from tg_flowmap.cli import run_analysis
    from tg_flowmap.sast.parser import AstParser

    notes = tmp_path / "notes.txt"
    notes.write_text("just text", encoding="utf-8")
    out_dir = tmp_path / "out"

    with patch("tg_flowmap.launcher.actions.open_in_browser") as mock_open:
        assert execute_sast_scan(notes, output_dir=out_dir) == 1
        mock_open.assert_not_called()
    assert not out_dir.exists()

    assert run_analysis(notes, output_html=out_dir / "map.html", parser=AstParser()) == 1
    assert not out_dir.exists()


def test_run_interrupted_sast_exits_130_without_pause(tmp_path, monkeypatch):
    import pytest

    import run

    source = tmp_path / "bot.py"
    source.touch()
    monkeypatch.setattr(run.sys, "argv", ["run.py", str(source)])
    with (
        patch("run.execute_sast_scan", side_effect=KeyboardInterrupt),
        patch("run.wait_for_exit") as wait,
        pytest.raises(SystemExit) as exc,
    ):
        run.main()
    assert exc.value.code == 130
    wait.assert_not_called()


def test_config_reset_can_remove_invalid_file_after_confirmation(tmp_path, monkeypatch):
    from tg_flowmap.launcher import config_wizard

    cfg = tmp_path / "config.json"
    cfg.write_bytes(b"\xff")
    monkeypatch.setattr(config_wizard, "get_config_path", lambda: cfg)
    monkeypatch.setattr(config_wizard, "is_interactive", lambda: False)
    monkeypatch.setattr(
        config_wizard,
        "open_path_in_editor",
        lambda _p: (_ for _ in ()).throw(AssertionError("must not open editor")),
    )
    with patch("builtins.input", side_effect=["4", "no"]):
        config_wizard.handle_config_action()
    assert cfg.exists()

    with patch("builtins.input", side_effect=["4", "yes"]):
        config_wizard.handle_config_action()
    assert not cfg.exists()


def test_open_in_browser_checks_return_value(tmp_path: Path, capsys):
    from tg_flowmap.launcher import ui

    html_file = tmp_path / "map.html"
    html_file.write_text("<html></html>", encoding="utf-8")

    with (
        patch.object(ui, "HAS_RICH_UI", False),
        patch("tg_flowmap.launcher.ui.webbrowser.open", return_value=False),
    ):
        ui.open_in_browser(html_file)
    out_false = capsys.readouterr().out
    assert "не открыл карту автоматически" in out_false
    assert "Интерактивная карта:" not in out_false

    with (
        patch.object(ui, "HAS_RICH_UI", False),
        patch("tg_flowmap.launcher.ui.webbrowser.open", return_value=True),
    ):
        ui.open_in_browser(html_file)
    out_true = capsys.readouterr().out
    assert "Интерактивная карта:" in out_true


def test_configure_speed_profile_and_cli_speed_flag(tmp_path: Path):
    from unittest.mock import MagicMock

    from tg_flowmap.cli import _build_arg_parser, run_dast_scan
    from tg_flowmap.launcher import config_wizard

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps({"api_id": 12345, "api_hash": "0123456789abcdef", "bots": ["@demo_bot"]}),
        encoding="utf-8",
    )
    with (
        patch.object(config_wizard, "is_interactive", return_value=False),
        patch("builtins.input", return_value="3"),
    ):
        assert config_wizard.configure_speed_profile(cfg_path) is True

    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["speed_profile"] == "fast"
    assert saved["delay_min"] == 0.1
    assert saved["delay_max"] == 0.2
    assert saved["api_id"] == 12345
    assert saved["bots"] == ["@demo_bot"]

    parsed = _build_arg_parser().parse_args(["dast", "@demo_bot", "--speed", "safe"])
    assert parsed.speed == "safe"

    captured_cfgs = []

    async def fake_run_scan(cfg, bots=None):
        captured_cfgs.append(cfg)
        return {bots[0]: "done"}

    with (
        patch("importlib.util.find_spec", return_value=object()),
        patch("tg_flowmap.dast.scheduler.run_scan", side_effect=fake_run_scan),
        patch("tg_flowmap.dast.reports.generate_reports", return_value={}),
        patch("tg_flowmap.dast.state.State") as mock_state,
    ):
        mock_state.return_value.close = MagicMock()
        rc = run_dast_scan("@demo_bot", output_dir=tmp_path / "out", config_path=cfg_path, speed_profile="safe")
    assert rc == 0
    assert len(captured_cfgs) == 1
    assert captured_cfgs[0].speed_profile == "safe"
    assert captured_cfgs[0].delay_min == 2.0


def test_execute_sast_scan_reserves_stem_on_collision(tmp_path: Path):
    bot_a = tmp_path / "app_a" / "bot.py"
    bot_a.parent.mkdir()
    bot_a.write_text("# a", encoding="utf-8")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    # Pre-existing active lock for 'bot' held by a different project forces fallback stem
    (out_dir / ".bot.sast.lock").write_text("C:/other/project/bot.py", encoding="utf-8")
    seen_stems = []

    def fake_run_analysis(**kwargs):
        seen_stems.append(kwargs["output_json"].name)
        return 1

    with (
        patch("tg_flowmap.launcher.actions.run_analysis", side_effect=fake_run_analysis),
        patch("tg_flowmap.launcher.actions.open_in_browser"),
    ):
        execute_sast_scan(bot_a, output_dir=out_dir)

    assert seen_stems == ["app_a_bot_data.json"]
    assert not (out_dir / ".app_a_bot.sast.lock").exists()
