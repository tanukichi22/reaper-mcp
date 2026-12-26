"""``install-bridge --autostart``。__startup.lua の利用者の中身には触らない。"""

from __future__ import annotations

from pathlib import Path

from reaper_mcp import cli
from reaper_mcp.core import autostart

BRIDGE = "reaper_mcp_bridge.lua"


def _startup(scripts: Path) -> Path:
    return scripts / autostart.STARTUP_FILENAME


def test_creates_the_file_when_missing(tmp_path):
    assert autostart.enable(tmp_path, BRIDGE) == "created"
    text = _startup(tmp_path).read_text(encoding="utf-8")
    assert autostart.BEGIN in text and autostart.END in text
    assert f'"/Scripts/{BRIDGE}"' in text
    assert autostart.is_enabled(tmp_path)


def test_keeps_existing_content_and_does_not_add_twice(tmp_path):
    original = "-- my startup\nreaper.ShowConsoleMsg('hi')\n"
    _startup(tmp_path).write_text(original, encoding="utf-8")
    assert autostart.enable(tmp_path, BRIDGE) == "added"
    assert autostart.enable(tmp_path, BRIDGE) == "already"
    text = _startup(tmp_path).read_text(encoding="utf-8")
    assert text.startswith(original)
    assert text.count(autostart.BEGIN) == 1


def test_disable_removes_only_the_block(tmp_path):
    original = "-- my startup\nreaper.ShowConsoleMsg('hi')\n"
    _startup(tmp_path).write_text(original, encoding="utf-8")
    autostart.enable(tmp_path, BRIDGE)
    assert autostart.disable(tmp_path) == "removed"
    assert _startup(tmp_path).read_text(encoding="utf-8") == original
    assert not autostart.is_enabled(tmp_path)
    assert autostart.disable(tmp_path) == "absent"


def test_crlf_and_bom_are_kept(tmp_path):
    original = "﻿-- a\r\n-- b\r\n".encode("utf-8")
    _startup(tmp_path).write_bytes(original)
    autostart.enable(tmp_path, BRIDGE)
    raw = _startup(tmp_path).read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert b"\n" not in raw.replace(b"\r\n", b""), "LF だけの行が混ざった"
    autostart.disable(tmp_path)
    assert _startup(tmp_path).read_bytes() == original


def test_file_without_trailing_newline(tmp_path):
    _startup(tmp_path).write_text("-- last line", encoding="utf-8")
    autostart.enable(tmp_path, BRIDGE)
    text = _startup(tmp_path).read_text(encoding="utf-8")
    assert text.startswith("-- last line\n")
    autostart.disable(tmp_path)
    assert _startup(tmp_path).read_text(encoding="utf-8").rstrip("\n") == "-- last line"


def test_missing_file_is_not_enabled(tmp_path):
    assert not autostart.is_enabled(tmp_path)
    assert autostart.disable(tmp_path) == "absent"
    assert not _startup(tmp_path).exists(), "消すときにファイルを作ってはいけない"


def test_cli_flags(tmp_path, capsys):
    assert cli.main(["install-bridge", "--resource-dir", str(tmp_path), "--autostart"]) == 0
    scripts = tmp_path / "Scripts"
    assert (scripts / BRIDGE).is_file()
    assert autostart.is_enabled(scripts)
    assert cli.main(["install-bridge", "--resource-dir", str(tmp_path), "--no-autostart"]) == 0
    assert not autostart.is_enabled(scripts)
    # 何も付けなければ触らない
    autostart.enable(scripts, BRIDGE)
    assert cli.main(["install-bridge", "--resource-dir", str(tmp_path)]) == 0
    assert autostart.is_enabled(scripts)
    capsys.readouterr()
