"""``scripts/local_bridge.py`` のフォルダ完結自動起動ヘルパー。temp fixture で検証する。

ここでは .venv（python :class:`reaper_mcp`）には触らず、標準ライブラリだけで
``scripts/local_bridge.py`` を import して、resource-dir 直下の Scripts に一時的な
``__startup.lua`` を作って有効化/無効化を確かめる。実 REAPER や設定には触れない。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location(
        "local_bridge", REPO / "scripts" / "local_bridge.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ``repo_root()`` はファイル位置依存だが、record_path() はそれを使う。テストでは
# 実物の .runtime を汚さないよう、各テストで monkeypatch して一時ディレクトリに差し替える。
lb = _load()

STARTUP_FILENAME = lb.STARTUP_FILENAME


def _scripts(resource_dir: Path) -> Path:
    return resource_dir / "Scripts"


def _startup(resource_dir: Path) -> Path:
    return _scripts(resource_dir) / STARTUP_FILENAME


def test_module_path_constants():
    assert lb.STARTUP_FILENAME == "__startup.lua"
    assert lb.RECORD_NAME == "local-bridge-resource-dir"
    assert lb.repo_root() == REPO.resolve()
    assert (lb.repo_root() / "bridge" / "reaper_mcp_bridge.lua").is_file()


def test_block_uses_absolute_path_and_guarded_dofile(monkeypatch, tmp_path):
    monkeypatch.setattr(lb, "record_path", lambda: tmp_path / "record")
    res = tmp_path / "res"
    segments = lb.block_for(str(lb.bridge_path()))
    assert lb.MARK_BEGIN in segments and lb.MARK_END in segments
    middle = "\n".join(segments)
    assert 'dofile(__rmcp_bridge)' in middle
    assert 'reaper.file_exists(__rmcp_bridge)' in middle
    # 絶対パス（ドライブレター / ルート付き）が埋め込まれる
    assert str(lb.bridge_path())[1:3] == ":\\" or str(lb.bridge_path()).startswith("/")


def test_enable_creates_startup_and_records(monkeypatch, tmp_path):
    monkeypatch.setattr(lb, "record_path", lambda: tmp_path / "record")
    res = tmp_path / "res"
    assert lb.enable(str(res)) == "created"
    text = _startup(res).read_text(encoding="utf-8")
    assert lb.MARK_BEGIN in text and lb.MARK_END in text
    assert str(lb.bridge_path()).replace("\\", "\\\\") in text
    assert lb.read_recorded_resource_dir() == str(res)


def test_enable_keeps_existing_content(monkeypatch, tmp_path):
    monkeypatch.setattr(lb, "record_path", lambda: tmp_path / "record")
    res = tmp_path / "res"
    _scripts(res).mkdir(parents=True)
    original = "-- my startup\nreaper.ShowConsoleMsg('hi')\n"
    _startup(res).write_text(original, encoding="utf-8")
    assert lb.enable(str(res)) == "added"
    text = _startup(res).read_text(encoding="utf-8")
    assert text.startswith(original)
    assert text.count(lb.MARK_BEGIN) == 1
    assert text.count(lb.MARK_END) == 1


def test_disable_removes_only_this_block(monkeypatch, tmp_path):
    monkeypatch.setattr(lb, "record_path", lambda: tmp_path / "record")
    res = tmp_path / "res"
    _scripts(res).mkdir(parents=True)
    original = "-- my startup\nreaper.ShowConsoleMsg('hi')\n"
    _startup(res).write_text(original, encoding="utf-8")
    lb.enable(str(res))
    assert lb.disable() == "removed"
    assert _startup(res).read_text(encoding="utf-8").rstrip("\n").endswith("hi')")
    assert lb.MARK_BEGIN not in _startup(res).read_text(encoding="utf-8")


COMMAND_BLOCK = (
    "-- >>> reaper-mcp autostart (reaper-mcp install-bridge が管理。手で消してもよい)\n"
    'dofile(reaper.GetResourcePath() .. "/Scripts/reaper_mcp_bridge.lua")\n'
    "-- <<< reaper-mcp autostart\n"
)


def _write_startup(res: Path, data: bytes) -> None:
    _scripts(res).mkdir(parents=True, exist_ok=True)
    _startup(res).write_bytes(data)


def _isolate(monkeypatch, tmp_path, *resources: Path) -> None:
    """記録と標準の REAPER の場所を差し替える（実物の __startup.lua に触れない）。"""
    monkeypatch.setattr(lb, "record_path", lambda: tmp_path / "record")
    _, paths = lb._load_core()
    monkeypatch.setattr(paths, "reaper_resource_dirs", lambda: list(resources))


def test_enable_replaces_command_autostart(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    res = tmp_path / "res"
    before, after = b"-- \x81u mine\r\n", b"print(1)\r\n"
    command = COMMAND_BLOCK.replace("\n", "\r\n").encode("utf-8")
    _write_startup(res, before + command + after)
    assert lb.enable(str(res)) == "migrated"
    raw = _startup(res).read_bytes()
    assert raw.startswith(before + after)
    assert command not in raw
    assert raw.count(lb.MARK_BEGIN.encode("utf-8")) == 1
    assert lb.enable(str(res)) == "already"
    assert lb.disable() == "removed"
    assert _startup(res).read_bytes() == before + after


def test_enable_removes_command_block_beside_own_block(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    res = tmp_path / "res"
    lb.enable(str(res))
    own = _startup(res).read_bytes()
    _write_startup(res, own + COMMAND_BLOCK.encode("utf-8"))
    assert lb.enable(str(res)) == "migrated"
    assert _startup(res).read_bytes() == own


def test_disable_command_removes_both_kinds(monkeypatch, tmp_path, capsys):
    """記録が無い標準の場所も、記録にあるポータブル版も外す。"""
    std, portable = tmp_path / "std", tmp_path / "portable"
    _isolate(monkeypatch, tmp_path, std)
    mine = b"-- mine\n"
    _write_startup(std, mine + COMMAND_BLOCK.encode("utf-8"))
    copied = _scripts(std) / "reaper_mcp_bridge.lua"
    copied.write_text("-- bridge", encoding="utf-8")
    _write_startup(portable, mine)
    lb.enable(str(portable))
    with _startup(portable).open("ab") as f:
        f.write(COMMAND_BLOCK.encode("utf-8"))

    assert lb.main(["local_bridge.py", "disable"]) == 0
    assert _startup(std).read_bytes() == mine
    assert _startup(portable).read_bytes() == mine
    assert copied.is_file()
    assert str(copied) in capsys.readouterr().out

    assert lb.main(["local_bridge.py", "disable"]) == 0
    assert "見つかりません" in capsys.readouterr().out


def test_unclosed_command_block_is_left_alone(monkeypatch, tmp_path):
    res = tmp_path / "res"
    _isolate(monkeypatch, tmp_path, res)
    lines = COMMAND_BLOCK.splitlines(keepends=True)
    broken = (lines[2] + lines[0] + lines[1] + "print('mine')\n").encode("utf-8")
    _write_startup(res, broken)
    assert lb.main(["local_bridge.py", "enable", str(res)]) == 1
    assert lb.main(["local_bridge.py", "disable"]) == 1
    assert _startup(res).read_bytes() == broken


def test_disable_idempotent_and_tolerates_repeat(monkeypatch, tmp_path):
    monkeypatch.setattr(lb, "record_path", lambda: tmp_path / "record")
    res = tmp_path / "res"
    lb.enable(str(res))
    assert lb.disable() == "removed"
    # 記録は残っていても専用ブロックが消えた後は absent（再実行に寛容）
    assert lb.disable() == "absent"


def test_disable_when_no_record(monkeypatch, tmp_path):
    monkeypatch.setattr(lb, "record_path", lambda: tmp_path / "record")
    assert lb.disable() == "absent"


def test_crlf_and_bom_preserved(monkeypatch, tmp_path):
    monkeypatch.setattr(lb, "record_path", lambda: tmp_path / "record")
    res = tmp_path / "res"
    _scripts(res).mkdir(parents=True)
    original = "﻿-- a\r\n-- b\r\n".encode("utf-8")
    _startup(res).write_bytes(original)
    lb.enable(str(res))
    raw = _startup(res).read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert b"\n" not in raw.replace(b"\r\n", b""), "LF だけの行が混ざった"
    lb.disable()
    assert _startup(res).read_bytes() == original


def test_no_final_newline_after_reinstall(monkeypatch, tmp_path):
    monkeypatch.setattr(lb, "record_path", lambda: tmp_path / "record")
    res = tmp_path / "res"
    _scripts(res).mkdir(parents=True)
    original = b"\r\n-- existing code\r\nprint(42)"
    _startup(res).write_bytes(original)
    assert lb.enable(str(res)) == "added"
    assert lb.enable(str(res)) == "already"
    assert lb.disable() == "removed"
    assert _startup(res).read_bytes() == original


def test_modified_startup_is_not_removed(monkeypatch, tmp_path):
    import pytest

    monkeypatch.setattr(lb, "record_path", lambda: tmp_path / "record")
    res = tmp_path / "res"
    lb.enable(str(res))
    edited = _startup(res).read_bytes().replace(b"dofile", b"custom")
    _startup(res).write_bytes(edited)
    with pytest.raises(OSError):
        lb.disable()
    assert _startup(res).read_bytes() == edited


def test_cp932_bytes_preserved_across_repeated_enable_disable(monkeypatch, tmp_path):
    """cp932 由来の 0x81 など無効な UTF-8 バイトも、enable/disable を繰り返して
    元のバイト列そのままに戻る（surrogateescape で完全復元）。"""
    monkeypatch.setattr(lb, "record_path", lambda: tmp_path / "record")
    res = tmp_path / "res"
    _scripts(res).mkdir(parents=True)
    # 0x8f 0x81 0x81 は cp932 の非 UTF-8 バイト列（utf-8 では無効）。
    original = b"-- \x81u\x82\xcccomment\r\nreaper.ShowConsoleMsg('hi')\r\n"
    _startup(res).write_bytes(original)
    assert lb.enable(str(res)) == "added"
    assert lb.enable(str(res)) == "already"
    assert lb.disable() == "removed"
    assert _startup(res).read_bytes() == original


def test_utf16_and_nul_binary_are_rejected(monkeypatch, tmp_path):
    import pytest

    monkeypatch.setattr(lb, "record_path", lambda: tmp_path / "record")
    res = tmp_path / "res"
    _scripts(res).mkdir(parents=True)
    for raw in (b"\xff\xfe-- startup\x00\x00", b"-- a\x00-- b"):
        _startup(res).write_bytes(raw)
        with pytest.raises(UnicodeDecodeError):
            lb.enable(str(res))
        assert _startup(res).read_bytes() == raw

