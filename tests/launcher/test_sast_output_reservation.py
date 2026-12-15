import json

import pytest

from tg_flowmap.cli import reserved_sast_output_stem
from tg_flowmap.launcher import actions


def test_overlapping_same_source_reservations_release_only_their_own_lock(tmp_path):
    source = tmp_path / "bot.py"
    source.touch()
    output = tmp_path / "output"
    with reserved_sast_output_stem(source, output) as (first, _):
        first_lock = output / f".{first}.sast.lock"
        with reserved_sast_output_stem(source, output) as (second, _):
            assert second != first
            second_lock = output / f".{second}.sast.lock"
            assert first_lock.exists() and second_lock.exists()
        assert first_lock.exists()
        assert not second_lock.exists()
    assert not first_lock.exists()


@pytest.mark.parametrize("existing", [False, True])
def test_cancelled_launcher_scan_does_not_publish_reservation_json(tmp_path, monkeypatch, existing):
    source = tmp_path / "bot.py"
    source.touch()
    output = tmp_path / "output"
    output.mkdir()
    artifact = output / "bot_data.json"
    previous = None
    if existing:
        previous = json.dumps({"source_path": str(source.resolve()), "nodes": {}})
        artifact.write_text(previous, encoding="utf-8")

    def cancel(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(actions, "load_env_token", lambda source: None)
    monkeypatch.setattr(actions.AstParser, "parse_file", cancel)
    with pytest.raises(KeyboardInterrupt):
        actions.execute_sast_scan(source, output)
    assert not list(output.glob(".*.sast.lock"))
    if existing:
        assert artifact.read_text(encoding="utf-8") == previous
    else:
        assert not artifact.exists()
def test_reservation_does_not_remove_a_replaced_lock(tmp_path):
    source = tmp_path / "bot.py"
    source.touch()
    output = tmp_path / "output"
    with reserved_sast_output_stem(source, output) as (stem, _):
        lock = output / f".{stem}.sast.lock"
        lock.unlink()
        lock.write_text("replacement-owner", encoding="ascii")
    assert lock.read_text(encoding="ascii") == "replacement-owner"
