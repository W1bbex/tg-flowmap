import json
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

from tg_flowmap import cli
from tg_flowmap.dast import reports, scheduler, state


@pytest.fixture
def dast_run(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"api_id": 12345, "api_hash": "test-api-hash"}), encoding="utf-8")
    scan = AsyncMock(return_value={"@test_bot": "done"})
    store = MagicMock()
    open_store = MagicMock(return_value=store)
    report = tmp_path / "report.md"
    generate = MagicMock(return_value={"report": report})
    monkeypatch.setattr(scheduler, "run_scan", scan)
    monkeypatch.setattr(state, "State", open_store)
    monkeypatch.setattr(reports, "generate_reports", generate)
    return config, scan, open_store, store, generate, report


@pytest.mark.parametrize("status, expected_code", [
    ("done", 0), ("paused", 0), ("limit_reached", 0), ("skipped", 0),
    ("error", 1), ("ERROR: resolve failed", 1), (None, 1),
])
def test_dast_exit_code_matches_scan_result_and_preserves_reports(dast_run, capsys, status, expected_code):
    config, scan, open_store, store, generate, report = dast_run
    scan.return_value = {} if status is None else {"@test_bot": status}

    result = cli.run_dast_scan("@test_bot", config_path=config)

    assert result == expected_code
    scan.assert_awaited_once()
    generate.assert_called_once()
    assert generate.call_args.args[1] is store
    store.close.assert_called_once()
    output = capsys.readouterr()
    assert str(report) in output.out
    if expected_code:
        assert "[ERROR]" in output.err
        assert "✅ Обход завершён!" not in output.out
    else:
        assert "[ERROR]" not in output.err


def test_dast_keyboard_interrupt_returns_130_and_preserves_reports(dast_run, capsys):
    config, scan, _, store, generate, _ = dast_run
    db_file = config.parent / "explorer.db"
    db_file.write_bytes(b"")
    scan.side_effect = KeyboardInterrupt

    assert cli.run_dast_scan("@test_bot", config_path=config) == 130

    generate.assert_called_once()
    store.close.assert_called_once()
    assert "✅ Обход завершён!" not in capsys.readouterr().out


def test_dast_raised_error_returns_failure_before_opening_report_state(dast_run):
    config, scan, open_store, _, generate, _ = dast_run
    scan.side_effect = RuntimeError("scan failed")

    assert cli.run_dast_scan("@test_bot", config_path=config) == 1

    open_store.assert_not_called()
    generate.assert_not_called()


def test_dast_cli_propagates_failed_scan_exit_code(dast_run, monkeypatch):
    config, scan, _, _, generate, _ = dast_run
    scan.return_value = {"@test_bot": "error"}
    monkeypatch.setattr(sys, "argv", ["tg-flowmap", "dast", "@test_bot", "--config", str(config)])

    with pytest.raises(SystemExit) as error:
        cli.main()

    assert error.value.code == 1
    generate.assert_called_once()


def test_dast_cli_uses_config_parent_output_dir_when_o_omitted(dast_run, monkeypatch):
    config, scan, _, _, _, _ = dast_run
    captured_cfgs = []

    async def capture_scan(cfg, bots):
        captured_cfgs.append(cfg)
        return {"@test_bot": "done"}

    scan.side_effect = capture_scan
    monkeypatch.setattr(sys, "argv", ["tg-flowmap", "dast", "@test_bot", "--config", str(config)])

    with pytest.raises(SystemExit) as error:
        cli.main()

    assert error.value.code == 0
    assert len(captured_cfgs) == 1
    assert captured_cfgs[0].custom_output_dir is None
    assert captured_cfgs[0].output_dir == config.resolve().parent / "output"


def test_sast_cli_does_not_create_output_dir_when_target_missing(tmp_path, monkeypatch):
    out_dir = tmp_path / "no_out"
    monkeypatch.setattr(sys, "argv", ["tg-flowmap", "sast", str(tmp_path / "nope.py"), "-o", str(out_dir)])

    with pytest.raises(SystemExit) as error:
        cli.main()

    assert error.value.code == 1
    assert not out_dir.exists()


def test_run_py_delegates_to_cli_when_extra_flags_passed(tmp_path, monkeypatch):
    import run as runner

    bot_file = tmp_path / "bot.py"
    bot_file.write_text("# bot", encoding="utf-8")
    called = []
    monkeypatch.setattr(cli, "main", lambda: called.append(list(sys.argv)))
    monkeypatch.setattr(runner, "execute_sast_scan", MagicMock(side_effect=AssertionError("must not bypass cli.main")))
    monkeypatch.setattr(sys, "argv", ["run.py", str(bot_file), "--strict", "-o", str(tmp_path / "out2")])

    runner.main()

    assert called == [["run.py", str(bot_file), "--strict", "-o", str(tmp_path / "out2")]]


def test_cli_version_flags():
    """Verifies tg-flowmap --version and -v run without target requirement errors."""
    import subprocess

    from tg_flowmap import __version__

    res_long = subprocess.run([sys.executable, "-m", "tg_flowmap", "--version"], capture_output=True, text=True)
    assert res_long.returncode == 0
    assert f"tg-flowmap {__version__}" in res_long.stdout

    res_short = subprocess.run([sys.executable, "-m", "tg_flowmap", "-v"], capture_output=True, text=True)
    assert res_short.returncode == 0
    assert f"tg-flowmap {__version__}" in res_short.stdout


def test_dast_error_hides_traceback_and_interrupt_skips_empty_db(tmp_path, monkeypatch, capsys):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text('{"api_id": 1, "api_hash": "0123456789abcdef"}', encoding="utf-8")
    out_dir = tmp_path / "out"

    async def boom(*args, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr("tg_flowmap.dast.scheduler.run_scan", boom)
    code = cli.run_dast_scan("@demo_bot", config_path=cfg_file, output_dir=out_dir)
    err = capsys.readouterr().err
    assert code == 1
    assert "RuntimeError" in err and "Traceback" not in err

    async def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("tg_flowmap.dast.scheduler.run_scan", interrupt)
    code_int = cli.run_dast_scan("@demo_bot", config_path=cfg_file, output_dir=out_dir)
    assert code_int == 130
    assert not list(out_dir.rglob("*.db"))


def test_run_py_interactive_keyboard_interrupt_exits_130(monkeypatch):
    import run as runner

    monkeypatch.setattr(sys, "argv", ["run.py"])
    monkeypatch.setattr(runner, "interactive_menu", MagicMock(side_effect=KeyboardInterrupt))
    monkeypatch.setattr(runner, "wait_for_exit", MagicMock())
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 130
