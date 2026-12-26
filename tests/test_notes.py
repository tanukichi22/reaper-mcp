"""設定メモ。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from reaper_mcp.core import notes
from reaper_mcp.server import build_server
from tests.fakes import FakeTransport

MIX = """\
---
description: ミックス作業の前に読む。FX の選び方
---
## EQ
- 基本は Pro-Q 3
"""


def run(coro):
    return asyncio.run(coro)


def _put(base: Path, name: str, text: str) -> Path:
    path = base / "notes" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class TestCore:
    def test_nothing(self, tmp_path: Path):
        assert notes.list_notes(tmp_path) == []
        assert notes.list_notes(None) == []
        assert notes.index_text([]) is None

    def test_description_from_front_matter_or_first_line(self, tmp_path: Path):
        _put(tmp_path, "mix.md", MIX)
        _put(tmp_path, "Compose.md", "# 作曲するとき\n本文\n")
        _put(tmp_path, "empty.md", "")
        _put(tmp_path, "skip.txt", "x")
        found = notes.list_notes(tmp_path)
        assert [(n.name, n.description) for n in found] == [
            ("Compose", "作曲するとき"),
            ("empty", ""),
            ("mix", "ミックス作業の前に読む。FX の選び方"),
        ]

    def test_long_description_is_cut(self, tmp_path: Path):
        _put(tmp_path, "a.md", "---\ndescription: " + "あ" * 500 + "\n---\n")
        assert len(notes.list_notes(tmp_path)[0].description) == notes.DESCRIPTION_LIMIT

    def test_read_strips_front_matter(self, tmp_path: Path):
        _put(tmp_path, "mix.md", MIX)
        got = notes.read_note(tmp_path, "MIX.md")
        assert got["name"] == "mix"
        assert got["content"].startswith("## EQ")
        assert "truncated" not in got

    def test_bom_is_ignored(self, tmp_path: Path):
        (tmp_path / "notes").mkdir()
        (tmp_path / "notes" / "a.md").write_bytes("﻿---\ndescription: x\n---\nbody".encode())
        assert notes.list_notes(tmp_path)[0].description == "x"

    def test_long_content_is_truncated(self, tmp_path: Path):
        _put(tmp_path, "big.md", "x" * (notes.CONTENT_LIMIT + 5))
        got = notes.read_note(tmp_path, "big")
        assert got["truncated"] is True and len(got["content"]) == notes.CONTENT_LIMIT

    def test_unknown_name_lists_candidates(self, tmp_path: Path):
        _put(tmp_path, "mix.md", MIX)
        _put(tmp_path, "mix-vocal.md", MIX)
        with pytest.raises(ValueError, match="候補: mix / mix-vocal"):
            notes.read_note(tmp_path, "mi")
        with pytest.raises(ValueError, match="あるメモ: mix / mix-vocal"):
            notes.read_note(tmp_path, "master")
        with pytest.raises(ValueError, match="1 つもありません"):
            notes.read_note(tmp_path / "none", "mix")

    def test_index(self, tmp_path: Path):
        _put(tmp_path, "mix.md", MIX)
        text = notes.index_text(notes.list_notes(tmp_path))
        assert "read_notes" in text
        assert "  - mix: ミックス作業の前に読む。FX の選び方" in text


class TestServer:
    def test_only_the_index_goes_into_the_instructions(self, tmp_path: Path):
        _put(tmp_path, "mix.md", MIX)
        mcp = build_server(FakeTransport(), personal_dir=tmp_path)
        text = mcp.instructions or ""
        assert "mix: ミックス作業の前に読む" in text
        assert "Pro-Q 3" not in text, "本文まで説明文に入った"

    def test_no_notes_no_paragraph(self, tmp_path: Path):
        text = build_server(FakeTransport(), personal_dir=tmp_path).instructions or ""
        assert "設定メモ" not in text

    def test_other_users_notes_do_not_leak_into_tests(self):
        """personal_dir を渡さなければ、その PC のメモは説明文に入らない。"""
        assert "設定メモ" not in (build_server(FakeTransport()).instructions or "")

    def test_read_only_still_reads_notes(self, tmp_path: Path):
        mcp = build_server(FakeTransport(), read_only=True, personal_dir=tmp_path)
        assert "read_notes" in {t.name for t in run(mcp.list_tools())}

    def test_tool(self, tmp_path: Path):
        mcp = build_server(FakeTransport(), personal_dir=tmp_path)
        empty = run(mcp.call_tool("read_notes", {}))
        assert "description" in str(empty) and "hint" in str(empty)

        _put(tmp_path, "mix.md", MIX)  # 起動後に足したものも一覧と本文には出る
        listed = run(mcp.call_tool("read_notes", {}))
        assert "mix" in str(listed)
        body = run(mcp.call_tool("read_notes", {"name": "mix"}))
        assert "Pro-Q 3" in str(body)

        with pytest.raises(ToolError, match="引数エラー"):
            run(mcp.call_tool("read_notes", {"name": "master"}))
