"""reaper_eval（脱出ハッチ）のテスト。

守るものは 3 つ:

* **undo から逃げる経路が無いこと**（label を省いても空にしても必ずブロックになる）
* **エラーの行番号が LLM の書いたコードの行番号であること**（prelude 込みの 2200 行台を返さない）
* **起動フラグ無しでは一覧に出ないこと**（--read-only とプロファイルとの組み合わせも含む）
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from reaper_mcp.ops import eval as eval_ops
from reaper_mcp.server import build_server
from reaper_mcp.transport.base import LuaError, Transport
from tests.fakes import FakeTransport


def run(coro):
    return asyncio.run(coro)


class RaisingTransport(Transport):
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def call(self, lua: str, *, undo: str | None = None, timeout: float | None = None) -> Any:
        raise self.exc

    def is_alive(self) -> bool:
        return True


# ------------------------------------------------------------------ 生成


class TestChunk:
    def test_default_label_is_still_an_undo_block(self):
        fake = FakeTransport({"result": 1})
        eval_ops.eval_lua(fake, "return 1")
        assert fake.last_undo == "MCP: eval", "label を省いたら undo ブロックが消えた"

    @pytest.mark.parametrize("label", ["", "   ", "\n"])
    def test_blank_label_cannot_turn_undo_off(self, label):
        fake = FakeTransport({"result": 1})
        eval_ops.eval_lua(fake, "return 1", label=label)
        assert fake.last_undo == "MCP: eval"

    def test_label_is_shown_in_the_history(self):
        fake = FakeTransport({})
        out = eval_ops.eval_lua(fake, "return 1", label="  選択アイテムを\n逆再生 ")
        assert fake.last_undo == "MCP: eval: 選択アイテムを 逆再生"
        assert out["undo"] == "MCP: eval: 選択アイテムを 逆再生", "何を戻せばよいか返り値で分からない"

    def test_long_label_is_cut(self):
        fake = FakeTransport({})
        eval_ops.eval_lua(fake, "return 1", label="あ" * 500)
        assert len(fake.last_undo) <= len("MCP: eval: ") + eval_ops.MAX_LABEL_CHARS

    def test_code_is_sent_after_the_prelude(self):
        fake = FakeTransport({})
        eval_ops.eval_lua(fake, "return resolve_track('bass')")
        assert "local function resolve_track" in fake.last_lua
        assert fake.last_body.rstrip().endswith("return { result = __mcp_eval() }")

    def test_missing_result_becomes_null(self):
        """return しなかったコードは Lua 側で result キーが無い table になる。"""
        out = eval_ops.eval_lua(FakeTransport({}), "reaper.UpdateArrange()")
        assert out["result"] is None

    def test_timeout_is_passed_through(self):
        fake = FakeTransport({})
        eval_ops.eval_lua(fake, "return 1", timeout=12.5)
        assert fake.calls[-1]["timeout"] == 12.5

    @pytest.mark.parametrize("code", ["", "   \n\t"])
    def test_empty_code_is_refused(self, code):
        with pytest.raises(ValueError, match="空"):
            eval_ops.eval_lua(FakeTransport(), code)

    def test_non_string_code_is_refused(self):
        with pytest.raises(TypeError, match="文字列"):
            eval_ops.eval_lua(FakeTransport(), ["return 1"])

    def test_huge_code_is_refused_before_reaper(self):
        fake = FakeTransport()
        with pytest.raises(ValueError, match="文字まで"):
            eval_ops.eval_lua(fake, "-" * (eval_ops.MAX_CODE_CHARS + 1))
        assert fake.calls == []


class TestErrorLines:
    """offset=10, 3 行のコードで読み替えの規則だけを見る。"""

    def test_runtime_error_line_is_the_users_line(self):
        assert eval_ops.rewrite_error("mcp_chunk:12: boom", 10, 3) == "eval:2: boom"

    def test_compile_error_keeps_its_prefix(self):
        msg = eval_ops.rewrite_error("lua compile error: mcp_chunk:11: unexpected symbol", 10, 3)
        assert msg == "lua compile error: eval:1: unexpected symbol"

    def test_wrapper_lines_are_folded_into_the_code(self):
        """閉じ忘れは包みの行（header / footer）で報告される。範囲外の番号を見せない。"""
        msg = eval_ops.rewrite_error(
            "mcp_chunk:15: 'end' expected (to close 'function' at line 10) near <eof>", 10, 3
        )
        assert msg == "eval:3: 'end' expected (to close 'function' at line 1) near <eof>"

    def test_prelude_lines_are_labelled_as_prelude(self):
        assert eval_ops.rewrite_error("mcp_chunk:5: boom", 10, 3) == "prelude:5: boom"

    def test_calling_a_missing_function_gets_a_hint(self):
        msg = eval_ops.rewrite_error("mcp_chunk:11: attempt to call a nil value (field 'countTracks')", 10, 1)
        assert "大文字小文字" in msg

    def test_offset_is_measured_from_the_real_chunk(self):
        """prelude の行数を定数にしない。ヘルパを足すと全エラーの行が黙ってずれる。"""
        chunk, offset, lines = eval_ops.build_eval_chunk("a\nb")
        assert lines == 2
        assert chunk.split("\n")[offset] == "a", "offset の次の行がコードの 1 行目になっていない"

    def test_lua_error_is_rewritten_by_the_op(self):
        _, offset, _ = eval_ops.build_eval_chunk("x")
        with pytest.raises(LuaError, match=r"^eval:1: boom$"):
            eval_ops.eval_lua(RaisingTransport(LuaError(f"mcp_chunk:{offset + 1}: boom")), "x")


# ---------------------------------------------------------------- 実行（lupa）


lupa = pytest.importorskip("lupa", reason="lupa（組み込み Lua）が必要")

from tests.test_bridge_lua import Bridge  # noqa: E402


class BridgeTransport(Transport):
    """bridge.lua の全経路（ファイル → handle → JSON）を Transport として使う。"""

    def __init__(self, bridge: Bridge) -> None:
        self.bridge = bridge

    def call(self, lua: str, *, undo: str | None = None, timeout: float | None = None) -> Any:
        obj = self.bridge.round_trip(lua, undo=undo)
        if not obj["ok"]:
            raise LuaError(obj["error"])
        return obj["result"]

    def is_alive(self) -> bool:
        return True


@pytest.fixture
def bridge(tmp_path: Path) -> Bridge:
    return Bridge(tmp_path)


class TestRunsInTheBridge:
    def _eval(self, bridge: Bridge, code: str, **kw) -> dict:
        return eval_ops.eval_lua(BridgeTransport(bridge), code, **kw)

    def test_returns_the_value(self, bridge: Bridge):
        assert self._eval(bridge, "return 1 + 1")["result"] == 2

    def test_no_return_is_null(self, bridge: Bridge):
        assert self._eval(bridge, "local x = 1")["result"] is None

    def test_prelude_helpers_are_usable(self, bridge: Bridge):
        bridge.add_track("Kick")
        bridge.add_track("Bass Gtr")
        out = self._eval(bridge, 'local tr, i = resolve_track("bass")\nreturn { name = track_name(tr), index = i }')
        assert out["result"] == {"name": "Bass Gtr", "index": 1}

    def test_arrays_need_arr(self, bridge: Bridge):
        assert self._eval(bridge, "return { xs = arr({}) }")["result"] == {"xs": []}

    def test_reading_still_makes_one_block(self, bridge: Bridge):
        """包まない経路を作らない。空のブロックが履歴に積まれないことは実機で確認した。"""
        self._eval(bridge, "return reaper.CountTracks(0)", label="数える")
        assert bridge.undo_blocks == ["MCP: eval: 数える"]
        assert bridge.open_undo == 0

    def test_runtime_error_reports_the_users_line(self, bridge: Bridge):
        with pytest.raises(LuaError) as caught:
            self._eval(bridge, "local a = 1\nlocal b = nil\nreturn b.x")
        assert str(caught.value).startswith("eval:3:"), str(caught.value)
        assert bridge.open_undo == 0, "エラーで undo ブロックが開いたまま"

    def test_compile_error_reports_the_users_line(self, bridge: Bridge):
        with pytest.raises(LuaError) as caught:
            self._eval(bridge, "local a = 1\nlocal b = = 2")
        message = str(caught.value)
        assert "eval:2:" in message, message
        assert "mcp_chunk" not in message

    def test_unclosed_block_does_not_leak_prelude_lines(self, bridge: Bridge):
        with pytest.raises(LuaError) as caught:
            self._eval(bridge, "if true then\n  return 1")
        message = str(caught.value)
        assert "eval:" in message and "mcp_chunk" not in message, message
        assert not any(int(n) > 2 for n in __import__("re").findall(r"line (\d+)", message)), message

    def test_many_locals_do_not_hit_the_prelude_limit(self, bridge: Bridge):
        """包まないと prelude の 144 個と合わせて Lua の上限 200 に当たる。"""
        code = "\n".join(f"local v{i} = {i}" for i in range(100)) + "\nreturn v99"
        assert self._eval(bridge, code)["result"] == 99

    def test_globals_do_not_leak_into_the_next_call(self, bridge: Bridge):
        self._eval(bridge, "leaked = 42")
        assert self._eval(bridge, "return leaked")["result"] is None


# ------------------------------------------------------------------ MCP 層


def _names(**kw) -> set[str]:
    return {t.name for t in run(build_server(FakeTransport(), **kw).list_tools())}


class TestExposure:
    def test_hidden_by_default(self):
        assert "reaper_eval" not in _names()

    def test_shown_with_the_flag(self):
        assert "reaper_eval" in _names(allow_eval=True)

    def test_read_only_wins_over_the_flag(self):
        assert "reaper_eval" not in _names(allow_eval=True, read_only=True)

    def test_profiles_do_not_hide_it(self):
        """フラグは明示的な同意。プロファイルで二重に選ばせない。"""
        assert "reaper_eval" in _names(allow_eval=True, profile="deliver")

    def test_no_render_does_not_hide_it(self):
        assert "reaper_eval" in _names(allow_eval=True, allow_render=False)

    def test_annotations_say_it_can_do_anything(self):
        mcp = build_server(FakeTransport(), allow_eval=True)
        tool = {t.name: t for t in run(mcp.list_tools())}["reaper_eval"]
        assert tool.annotations.read_only_hint is False
        assert tool.annotations.destructive_hint is True
        assert tool.annotations.open_world_hint is True

    def test_description_warns_about_freezing_and_dedicated_tools(self):
        mcp = build_server(FakeTransport(), allow_eval=True)
        tool = {t.name: t for t in run(mcp.list_tools())}["reaper_eval"]
        assert "専用ツール" in tool.description
        assert "止まり" in tool.description
        assert "arr(" in tool.description

    def test_instructions_mention_it_only_when_exposed(self):
        assert "reaper_eval" not in (build_server(FakeTransport()).instructions or "")
        assert "reaper_eval" in (build_server(FakeTransport(), allow_eval=True).instructions or "")

    def test_rewritten_error_reaches_the_model(self):
        _, offset, _ = eval_ops.build_eval_chunk("return nil + 1")
        mcp = build_server(RaisingTransport(LuaError(f"mcp_chunk:{offset + 1}: attempt to perform arithmetic")), allow_eval=True)
        with pytest.raises(ToolError, match=r"eval:1:"):
            run(mcp.call_tool("reaper_eval", {"code": "return nil + 1"}))

    def test_timing_is_dropped_but_undo_is_kept(self):
        import json

        mcp = build_server(FakeTransport({"result": 3, "_timing_ms": 1.0, "_reaper_ms": 0.1}), allow_eval=True)
        payload = json.loads(run(mcp.call_tool("reaper_eval", {"code": "return 3"})).content[0].text)
        assert payload == {"result": 3, "undo": "MCP: eval"}
