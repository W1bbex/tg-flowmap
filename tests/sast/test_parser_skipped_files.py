from pathlib import Path

from tg_flowmap.sast.analyzer import GraphAnalyzer
from tg_flowmap.sast.parser import AstParser


def test_parser_captures_syntax_error_file(tmp_path: Path):
    valid_file = tmp_path / "valid.py"
    valid_file.write_text("print('hello world')", encoding="utf-8")

    broken_file = tmp_path / "broken.py"
    broken_file.write_text("def broken_syntax(:\n    pass", encoding="utf-8")

    parser = AstParser()
    parser.parse_dir(tmp_path)

    # Broken file must be tracked in skipped_files
    assert len(parser.skipped_files) == 1
    skipped_path, err_msg = parser.skipped_files[0]
    assert skipped_path == broken_file
    assert "SyntaxError" in err_msg

    # GraphAnalyzer must convert skipped files into Issues
    analyzer = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        skipped_files=parser.skipped_files,
    )
    bot_map = analyzer.build_map()
    assert len(bot_map.issues) >= 1
    syntax_issues = [i for i in bot_map.issues if i.issue_type == "syntax_error"]
    assert len(syntax_issues) == 1
    assert "broken.py" in syntax_issues[0].source_file


def test_parse_file_captures_syntax_error(tmp_path: Path):
    broken_file = tmp_path / "single_broken.py"
    broken_file.write_text("class 123Broken:\n    pass", encoding="utf-8")

    parser = AstParser()
    parser.parse_file(broken_file)

    assert len(parser.skipped_files) == 1
    assert "SyntaxError" in parser.skipped_files[0][1]


def test_parse_dir_skips_pass2_for_files_failing_pass1b(tmp_path: Path, monkeypatch):
    bad_file = tmp_path / "bad_kb.py"
    good_file = tmp_path / "good_kb.py"
    bad_file.write_text(
        '@router.callback_query(F.data == "bad_route")\nasync def h_bad(call): await call.message.answer("Bad")\n',
        encoding="utf-8",
    )
    good_file.write_text(
        '@router.callback_query(F.data == "good_route")\nasync def h_good(call): await call.message.answer("Good")\n',
        encoding="utf-8",
    )

    parser = AstParser()
    orig_extract_keyboards = type(parser.keyboard_parser).extract_keyboards

    def flaky_extract_keyboards(component, tree, filepath):
        if filepath == bad_file:
            raise RuntimeError("boom in pass 1b")
        return orig_extract_keyboards(component, tree, filepath)

    monkeypatch.setattr(type(parser.keyboard_parser), "extract_keyboards", flaky_extract_keyboards)
    parser.parse_dir(tmp_path)

    assert "cb:bad_route" not in parser.nodes
    assert "cb:good_route" in parser.nodes
    assert bad_file in {p for p, _ in parser.skipped_files}
    assert bad_file not in parser.parsed_files
    assert good_file in parser.parsed_files


def test_parser_reads_utf8_bom_and_pep263_cp1251_in_file_and_dir(tmp_path: Path):
    bom_file = tmp_path / "bom_bot.py"
    bom_code = (
        '@dp.message(Command("bom"))\n'
        'async def cmd_bom(message):\n'
        '    await message.answer("Привет BOM")\n'
    )
    bom_file.write_bytes(b"\xef\xbb\xbf" + bom_code.encode("utf-8"))

    cp_file = tmp_path / "cp1251_bot.py"
    cp_code = (
        "# -*- coding: cp1251 -*-\n"
        '@dp.message(Command("cp"))\n'
        "async def cmd_cp(message):\n"
        '    await message.answer("Кириллица без искажений")\n'
    )
    cp_file.write_bytes(cp_code.encode("cp1251"))

    p_dir = AstParser()
    p_dir.parse_dir(tmp_path)
    assert p_dir.skipped_files == []
    assert bom_file in p_dir.parsed_files
    assert cp_file in p_dir.parsed_files
    assert p_dir.nodes["cmd:/bom"].text_template == "Привет BOM"
    assert p_dir.nodes["cmd:/cp"].text_template == "Кириллица без искажений"

    p_single = AstParser()
    p_single.parse_file(bom_file)
    assert p_single.skipped_files == []
    assert p_single.nodes["cmd:/bom"].text_template == "Привет BOM"

    p_cp = AstParser()
    p_cp.parse_file(cp_file)
    assert p_cp.skipped_files == []
    assert p_cp.nodes["cmd:/cp"].text_template == "Кириллица без искажений"


def test_parse_dir_records_unreadable_subdir_from_walk_onerror(tmp_path: Path, monkeypatch):
    import os

    from tg_flowmap.cli import run_analysis
    from tg_flowmap.compare_loader import load_target_data

    (tmp_path / "bot.py").write_text(
        '''
from aiogram.filters import Command

@router.message(Command("start"))
async def cmd_start(msg):
    await msg.answer("OK")
''',
        encoding="utf-8",
    )
    restricted_dir = tmp_path / "restricted"
    restricted_dir.mkdir()

    def fake_walk(top, onerror=None, **_kwargs):
        if onerror is not None:
            onerror(PermissionError(13, "Permission denied", str(restricted_dir)))
        yield str(tmp_path), [], ["bot.py"]

    monkeypatch.setattr(os, "walk", fake_walk)

    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert any(
        p == restricted_dir and "PermissionError" in msg
        for p, msg in parser.skipped_directories
    )
    assert parser.skipped_files == []
    assert run_analysis(tmp_path, strict=True) == 1
    loaded = load_target_data(str(tmp_path), tmp_path / "out")
    assert loaded is not None
    assert loaded["skipped_files"] == 0
    assert loaded["skipped_directories"] == 1



def test_directory_and_direct_analysis_accept_uppercase_python_suffix(tmp_path):
    source = tmp_path / "entry.PY"
    source.write_text(
        '@dp.message(Command("start"))\nasync def start(msg): await msg.answer("Start")\n',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert "cmd:/start" in parser.nodes
    parser.parse_file(source, reset=True)
    assert "cmd:/start" in parser.nodes
