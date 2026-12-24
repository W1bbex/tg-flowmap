from __future__ import annotations

import base64
import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from tg_flowmap.core.env import load_env_token
from tg_flowmap.sast.emoji import (
    fetch_custom_emojis,
    get_default_cache_dir,
    load_cached_emoji,
)
from tg_flowmap.sast.parser import AstParser

EMOJI_TEST_CODE = '''
from aiogram.types import InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

def menu_with_emojis():
    # 1. Dict style with custom emoji
    btn1 = {"text": "Статус", "callback_data": "status", "icon_custom_emoji_id": "543210001"}
    # 2. Call style
    btn2 = InlineKeyboardButton(text="Настройки", callback_data="settings", icon_custom_emoji_id="543210002")
    return {"inline_keyboard": [[btn1], [btn2]]}

def handle(data):
    if data == "status":
        send_message('<tg-emoji emoji-id="543210003">⭐</tg-emoji> Ваш статус: VIP', reply_markup=menu_with_emojis())
    elif data == "builder":
        builder = InlineKeyboardBuilder()
        builder.button(text="Профиль", callback_data="profile", icon_custom_emoji_id="543210004")
        send_message("Профиль", reply_markup=builder.as_markup())
'''


def test_parser_extracts_custom_emoji_ids():
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(EMOJI_TEST_CODE)
        temp_path = Path(f.name)

    try:
        parser = AstParser()
        parser.parse_file(temp_path)

        assert "543210001" in parser.custom_emoji_ids
        assert "543210002" in parser.custom_emoji_ids
        assert "543210003" in parser.custom_emoji_ids
        assert "543210004" in parser.custom_emoji_ids
        assert len(parser.custom_emoji_ids) == 4

        # Verify button models contain icon_custom_emoji_id
        kb = parser.keyboards["menu_with_emojis"]
        buttons = kb.all_buttons()
        assert buttons[0].icon_custom_emoji_id == "543210001"
        assert buttons[1].icon_custom_emoji_id == "543210002"
    finally:
        temp_path.unlink(missing_ok=True)


def test_load_cached_emoji():
    with tempfile.TemporaryDirectory() as tmpdir:
        cache_dir = Path(tmpdir)
        dummy_bytes = b"RIFF....WEBPVP8X"
        emoji_id = "543210001"
        webp_file = cache_dir / f"{emoji_id}.webp"
        webp_file.write_bytes(dummy_bytes)

        res = load_cached_emoji(emoji_id, cache_dir)
        assert res is not None
        assert res.startswith("data:image/webp;base64,")

        expected_b64 = base64.b64encode(dummy_bytes).decode("ascii")
        assert expected_b64 in res

        # Non-existent emoji returns None
        assert load_cached_emoji("999999999", cache_dir) is None


def test_fetch_custom_emojis_from_cache():
    with tempfile.TemporaryDirectory() as tmpdir:
        cache_dir = Path(tmpdir)
        emoji_id = "543210001"
        (cache_dir / f"{emoji_id}.webp").write_bytes(b"WEBP_DATA")

        # When all emojis are in cache, no network calls should be made
        res = fetch_custom_emojis("fake_token:123", [emoji_id], cache_dir=cache_dir)
        assert emoji_id in res
        assert res[emoji_id].startswith("data:image/webp;base64,")


def test_fetch_custom_emojis_mock_network():
    with tempfile.TemporaryDirectory() as tmpdir:
        cache_dir = Path(tmpdir)
        emoji_id = "543210005"

        stickers_response = {
            "ok": True,
            "result": [
                {
                    "custom_emoji_id": emoji_id,
                    "file_id": "file_123",
                    "thumbnail": {"file_id": "thumb_123"},
                }
            ],
        }
        get_file_response = {
            "ok": True,
            "result": {
                "file_id": "thumb_123",
                "file_path": "thumbnails/thumb_123.webp",
            },
        }
        fake_webp_bytes = b"FAKE_WEBP_IMAGE_CONTENT"

        def fake_urlopen(req, context=None, timeout=None):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            mock_resp = MagicMock()
            if "getCustomEmojiStickers" in url:
                mock_resp.read.return_value = json.dumps(stickers_response).encode("utf-8")
            elif "getFile" in url:
                mock_resp.read.return_value = json.dumps(get_file_response).encode("utf-8")
            elif "thumbnails/thumb_123.webp" in url:
                mock_resp.read.return_value = fake_webp_bytes
            else:
                raise ValueError(f"Unexpected URL: {url}")
            mock_resp.__enter__.return_value = mock_resp
            mock_resp.__exit__.return_value = None
            return mock_resp

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = fetch_custom_emojis("test_token:ABC", [emoji_id], cache_dir=cache_dir)

        assert emoji_id in res
        assert res[emoji_id].startswith("data:image/webp;base64,")

        # Verify cached file was written
        cached_file = cache_dir / f"{emoji_id}.webp"
        assert cached_file.exists()
        assert cached_file.read_bytes() == fake_webp_bytes


def test_load_env_token():
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        env_file = tmp_path / ".env"
        env_file.write_text("TELEGRAM_BOT_TOKEN=123456789:AAFakeTokenValue\n", encoding="utf-8")

        with patch.dict("os.environ", {}, clear=True):
            token = load_env_token(tmp_path)
            assert token == "123456789:AAFakeTokenValue"


def test_get_default_cache_dir_prefers_local_project_cache(tmp_path, monkeypatch):
    import tg_flowmap.sast.emoji as emoji_mod

    fake_module = tmp_path / "pkg" / "sast" / "emoji.py"
    fake_module.parent.mkdir(parents=True)
    fake_module.write_text("", encoding="utf-8")
    monkeypatch.setattr(emoji_mod, "__file__", str(fake_module))

    cache_dir = get_default_cache_dir()
    assert cache_dir == tmp_path / "pkg" / ".cache" / "emojis"
    assert cache_dir.is_dir()


def test_get_default_cache_dir_falls_back_to_home_on_site_packages_and_permission_error(tmp_path, monkeypatch):
    import tg_flowmap.sast.emoji as emoji_mod

    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    site_pkg_file = tmp_path / "site-packages" / "tg_flowmap" / "sast" / "emoji.py"
    site_pkg_file.parent.mkdir(parents=True)
    site_pkg_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(emoji_mod, "__file__", str(site_pkg_file))

    expected_home_cache = fake_home / ".cache" / "tg_flowmap" / "emojis"
    assert get_default_cache_dir() == expected_home_cache
    assert expected_home_cache.is_dir()

    ro_pkg_file = tmp_path / "ro_pkg" / "sast" / "emoji.py"
    ro_pkg_file.parent.mkdir(parents=True)
    ro_pkg_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(emoji_mod, "__file__", str(ro_pkg_file))

    blocked_dir = tmp_path / "ro_pkg" / ".cache" / "emojis"
    real_mkdir = Path.mkdir

    def _guarded_mkdir(self, mode=0o777, parents=False, exist_ok=False):
        if self == blocked_dir:
            raise PermissionError("read-only cache dir")
        return real_mkdir(self, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(Path, "mkdir", _guarded_mkdir)
    assert get_default_cache_dir() == expected_home_cache


def test_emoji_load_cached_invalid_ntfs_chars(tmp_path: Path) -> None:
    """Verifies that invalid filename characters in emoji_id do not throw WinError 123."""
    res = load_cached_emoji("$ICONS[star]*:?", tmp_path)
    assert res is None


def test_emoji_fetch_custom_emojis_filters_non_digits(tmp_path: Path) -> None:
    """Verifies that non-digit emoji IDs are filtered out without making requests."""
    res = fetch_custom_emojis("test_token", ["$VAR_ICON", "star*"], cache_dir=tmp_path)
    assert res == {}


def test_emoji_tgs_and_webm_support(tmp_path: Path) -> None:
    (tmp_path / "12345.tgs").write_bytes(b"tgs_data")
    (tmp_path / "67890.webm").write_bytes(b"webm_data")

    res_tgs = load_cached_emoji("12345", tmp_path)
    assert res_tgs is not None
    assert res_tgs.startswith("data:application/x-tgsticker;base64,")

    res_webm = load_cached_emoji("67890", tmp_path)
    assert res_webm is not None
    assert res_webm.startswith("data:video/webm;base64,")


def test_fetch_sticker_batch_redacts_token_on_download_error(tmp_path: Path, caplog):
    import logging

    from tg_flowmap.sast.emoji import _fetch_sticker_batch

    secret_token = "999888:SecretBotTokenXYZ"
    stickers_resp = {
        "ok": True,
        "result": [{"custom_emoji_id": "543210009", "file_id": "file_1"}],
    }
    mock_resp = MagicMock()
    mock_resp.read.return_value = json.dumps(stickers_resp).encode("utf-8")
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.__exit__.return_value = None

    with caplog.at_level(logging.WARNING):
        with patch("urllib.request.urlopen", return_value=mock_resp):
            with patch(
                "tg_flowmap.sast.emoji._download_sticker_asset",
                side_effect=RuntimeError(f"GET https://api.telegram.org/bot{secret_token}/getFile failed"),
            ):
                fetched = _fetch_sticker_batch(secret_token, ["543210009"], tmp_path, MagicMock(), 5.0)

    assert fetched == {}
    assert secret_token not in caplog.text
    assert "[REDACTED_TOKEN]" in caplog.text


def test_emoji_rejects_non_ascii_digits_and_supports_jpeg_and_gif(tmp_path: Path):
    (tmp_path / "111222.jpeg").write_bytes(b"jpeg_data")
    (tmp_path / "333444.gif").write_bytes(b"gif_data")

    assert load_cached_emoji("111222", tmp_path).startswith("data:image/jpeg;base64,")
    assert load_cached_emoji("333444", tmp_path).startswith("data:image/gif;base64,")

    (tmp_path / "²².webp").write_bytes(b"bad")
    assert load_cached_emoji("²²", tmp_path) is None
    assert load_cached_emoji("١٢٣", tmp_path) is None
    assert fetch_custom_emojis("test_token", ["²²", "١٢٣"], cache_dir=tmp_path) == {}


def test_readonly_cache_dir_returns_none_and_run_analysis_still_succeeds(tmp_path: Path, monkeypatch):
    import tg_flowmap.sast.emoji as emoji_mod
    from tg_flowmap.cli import run_analysis

    fake_home = tmp_path / "ro_home"
    site_pkg_file = tmp_path / "site-packages" / "tg_flowmap" / "sast" / "emoji.py"
    site_pkg_file.parent.mkdir(parents=True)
    site_pkg_file.write_text("", encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(emoji_mod, "__file__", str(site_pkg_file))

    real_mkdir = Path.mkdir

    def _deny_mkdir(self, mode=0o777, parents=False, exist_ok=False):
        if self == fake_home or fake_home in self.parents:
            raise PermissionError("read-only home cache")
        return real_mkdir(self, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(Path, "mkdir", _deny_mkdir)
    assert get_default_cache_dir() is None

    bot_file = tmp_path / "emoji_bot.py"
    bot_file.write_text(
        '@dp.message(Command("start"))\n'
        'async def cmd_start(message):\n'
        '    await message.answer(\'<tg-emoji emoji-id="543210001">⭐</tg-emoji> Привет\')\n',
        encoding="utf-8",
    )
    out_md = tmp_path / "emoji_report.md"
    out_json = tmp_path / "emoji_data.json"
    out_html = tmp_path / "emoji_map.html"

    exit_code = run_analysis(
        target_path=bot_file,
        output_md=out_md,
        output_json=out_json,
        output_html=out_html,
    )
    assert exit_code == 0
    assert out_md.is_file()
    assert out_json.is_file()
    assert out_html.is_file()


def test_download_sticker_asset_allowlists_extensions(tmp_path: Path):
    from tg_flowmap.sast.emoji import ALLOWED_EMOJI_EXTS, _download_sticker_asset

    cases = [
        ("stickers/evil.exe", ".webp", "image/webp"),
        ("stickers/page.html", ".webp", "image/webp"),
        ("stickers/vector.svg", ".webp", "image/webp"),
        ("stickers/noext", ".webp", "image/webp"),
        ("stickers/ok.PNG", ".png", "image/png"),
        ("stickers/anim.tgs", ".tgs", "application/x-tgsticker"),
    ]
    assert ".svg" not in ALLOWED_EMOJI_EXTS
    assert ".webp" in ALLOWED_EMOJI_EXTS

    for idx, (file_path, expected_ext, expected_mime) in enumerate(cases, start=1):
        emoji_id = f"70000{idx}"
        sticker = {"custom_emoji_id": emoji_id, "file_id": f"file_{idx}"}
        get_file_resp = {"ok": True, "result": {"file_path": file_path}}
        payload = f"DATA_{idx}".encode("ascii")

        def _fake_urlopen(req, context=None, timeout=None, _gf=get_file_resp, _pl=payload):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            resp = MagicMock()
            resp.read.return_value = json.dumps(_gf).encode("utf-8") if "getFile" in url else _pl
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = None
            return resp

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            res = _download_sticker_asset("tok:1", sticker, tmp_path, MagicMock(), 5.0)

        assert res is not None
        out_id, data_url = res
        assert out_id == emoji_id
        assert data_url.startswith(f"data:{expected_mime};base64,")
        assert (tmp_path / f"{emoji_id}{expected_ext}").read_bytes() == payload
        if Path(file_path).suffix.lower() != expected_ext:
            assert not (tmp_path / f"{emoji_id}{Path(file_path).suffix.lower()}").exists()


def test_emoji_redacts_token_in_description_and_validates_payloads(tmp_path: Path, caplog):
    import logging

    from tg_flowmap.sast.emoji import (
        MAX_EMOJI_BYTES,
        _download_sticker_asset,
        _mime_for_ext,
    )

    assert _mime_for_ext(".jpg") == "image/jpeg"

    secret_token = "12345:SECRET_TOKEN_VALUE"

    def _err_resp(req, context=None, timeout=None):
        resp = MagicMock()
        resp.read.return_value = json.dumps(
            {"ok": False, "description": f"Bad request for {secret_token}"}
        ).encode("utf-8")
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = None
        return resp

    with (
        patch("urllib.request.urlopen", side_effect=_err_resp),
        caplog.at_level(logging.WARNING, logger="tg_flowmap.sast.emoji"),
    ):
        assert fetch_custom_emojis(secret_token, ["123456"], cache_dir=tmp_path) == {}
    assert secret_token not in caplog.text
    assert "[REDACTED_TOKEN]" in caplog.text

    def _null_result_resp(req, context=None, timeout=None):
        resp = MagicMock()
        resp.read.return_value = json.dumps({"ok": True, "result": None}).encode("utf-8")
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = None
        return resp

    with patch("urllib.request.urlopen", side_effect=_null_result_resp):
        assert fetch_custom_emojis("tok:1", ["123456"], cache_dir=tmp_path) == {}

    assert _download_sticker_asset("tok:1", {"custom_emoji_id": "../evil", "file_id": "f"}, tmp_path, MagicMock(), 5.0) is None

    def _oversized_resp(req, context=None, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        resp = MagicMock()
        if "getFile" in url:
            resp.read.return_value = json.dumps({"ok": True, "result": {"file_path": "stickers/a.webp"}}).encode("utf-8")
        else:
            resp.read.return_value = b"x" * (MAX_EMOJI_BYTES + 10)
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = None
        return resp

    with patch("urllib.request.urlopen", side_effect=_oversized_resp):
        assert fetch_custom_emojis("tok:1", ["999888"], cache_dir=tmp_path) == {}


