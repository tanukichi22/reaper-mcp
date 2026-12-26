"""MCP サーバ層のテスト。

**ここは「LLM に何がどう見えるか」を守る層。**
ops が正しくても、エラーメッセージが握り潰されれば LLM は次の手を打てない。
実際、実機のテストで、曖昧なトラック名のエラーが
"Error executing tool set_track" に化けて候補が LLM に届かない不具合が出た。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ResourceError, ToolError, UnexpectedToolError

from reaper_mcp.server import build_server
from reaper_mcp.transport.base import BridgeNotRunning, LuaError, Transport
from tests.fakes import lua_body


class RaisingTransport(Transport):
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def call(self, lua: str, *, undo: str | None = None, timeout: float | None = None) -> Any:
        raise self.exc

    def is_alive(self) -> bool:
        return True


class StubTransport(Transport):
    def __init__(self, result: Any) -> None:
        self.result = result

    def call(self, lua: str, *, undo: str | None = None, timeout: float | None = None) -> Any:
        return self.result

    def is_alive(self) -> bool:
        return True


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------- エラーの伝達


class TestErrorsReachTheModel:
    """SDK は ToolError 以外のメッセージをサーバ側に残し、クライアントには渡さない。

    つまり ToolError を投げ損ねると、LLM は「失敗した」としか分からず
    同じ呼び出しを繰り返すことになる。
    """

    def _call(self, exc: Exception, name: str = "set_track", args: dict | None = None):
        mcp = build_server(RaisingTransport(exc))
        return run(mcp.call_tool(name, args if args is not None else {"track": "gtr", "mute": True}))

    def test_ambiguous_track_candidates_reach_the_model(self):
        exc = LuaError("ambiguous track 'gtr' -> 3:Bass Gtr, 4:Gtr L, 5:Gtr R")
        with pytest.raises(ToolError) as caught:
            self._call(exc)

        message = str(caught.value)
        assert "ambiguous" in message
        assert "Bass Gtr" in message and "Gtr L" in message and "Gtr R" in message

    def test_error_is_not_the_generic_wrapper(self):
        """UnexpectedToolError になると詳細が消える。これが実際に踏んだ不具合。"""
        with pytest.raises(ToolError) as caught:
            self._call(LuaError("no track matching 'piano'"))
        assert not isinstance(caught.value, UnexpectedToolError), (
            "UnexpectedToolError はメッセージをサーバ側に残す。詳細が LLM に届かない"
        )

    def test_bridge_not_running_hint_reaches_the_model(self):
        """起動手順がそのまま LLM に届けば、ユーザーに案内できる。"""
        with pytest.raises(ToolError) as caught:
            self._call(BridgeNotRunning("REAPER 側のブリッジが動いていません。\n  1. ..."))
        assert "ブリッジが動いていません" in str(caught.value)

    def test_bad_unit_message_reaches_the_model(self):
        """引数の直し方が分かる形で届くこと。"""
        mcp = build_server(StubTransport({}))
        with pytest.raises(ToolError) as caught:
            run(mcp.call_tool("set_track", {"track": 0, "volume": "loud"}))
        message = str(caught.value)
        assert "引数エラー" in message
        assert "-6dB" in message, "正しい書き方の例が含まれていない"

    def test_no_attribute_specified_message_reaches_the_model(self):
        mcp = build_server(StubTransport({}))
        with pytest.raises(ToolError) as caught:
            run(mcp.call_tool("set_track", {"track": 0}))
        assert "1 つも指定されていません" in str(caught.value)

    def test_resource_errors_use_resource_error(self):
        mcp = build_server(RaisingTransport(BridgeNotRunning("停止中")))
        with pytest.raises(ResourceError):
            run(mcp.read_resource("reaper://project/state"))


# ----------------------------------------------------------------- 正常系


class TestHappyPath:
    def test_ping_returns_payload(self):
        mcp = build_server(StubTransport({"reaper_version": "7.62/x64", "track_count": 3}))
        result = run(mcp.call_tool("ping", {}))
        payload = json.loads(result.content[0].text)
        assert payload["reaper_version"] == "7.62/x64"
        assert result.is_error is False

    def test_resource_returns_json(self):
        mcp = build_server(StubTransport({"track_count": 2, "tracks": []}))
        contents = list(run(mcp.read_resource("reaper://project/state")))
        payload = json.loads(contents[0].content)
        assert payload["track_count"] == 2

    def test_omitted_arguments_are_not_sent(self):
        """None のまま ops に渡すと「明示的に None を指定した」と区別できなくなる。"""
        captured: dict[str, Any] = {}

        class Recording(StubTransport):
            def call(self, lua: str, *, undo: str | None = None, timeout: float | None = None):
                captured["lua"] = lua
                captured["undo"] = undo
                return {"index": 0, "name": "Kick"}

        mcp = build_server(Recording({}))
        run(mcp.call_tool("set_track", {"track": 0, "mute": True}))

        body = lua_body(captured["lua"])
        assert "B_MUTE" in body
        assert "D_VOL" not in body, "指定していない volume が書き込まれている"
        assert captured["undo"] == "MCP: set track (mute)"


# ------------------------------------------------------- ツール数の歯止め


class TestToolSurface:
    """L2 の露出が LLM にどう見えるか。

    ツール数そのものは検査しない。~20 は目安であって上限ではない。
   数個の増減は実害がなく、
    CI で止めると必要な機能追加を妨げるだけになる。
    ここで守るのは「1 つ 1 つのツールが LLM にとって使える形か」。
    """

    def test_every_tool_has_a_description(self):
        mcp = build_server(StubTransport({}))
        for tool in run(mcp.list_tools()):
            assert tool.description, f"{tool.name} に説明がない"

    def test_read_only_tools_are_annotated(self):
        """読み取り専用の注釈があると、クライアントが確認なしで実行できる。"""
        mcp = build_server(StubTransport({}))
        by_name = {t.name: t for t in run(mcp.list_tools())}

        for name in ("ping", "get_project_state"):
            assert by_name[name].annotations.read_only_hint is True, f"{name} が読み取り専用でない"
        assert by_name["set_track"].annotations.read_only_hint is False

    def test_instructions_mention_the_resource(self):
        """Resource の存在を伝えないと、LLM はツール呼び出しで済ませてしまう。"""
        mcp = build_server(StubTransport({}))
        assert "reaper://project/state" in (mcp.instructions or "")


# ------------------------------------------------------------- 計測値の扱い


class TestTimingKeys:
    """計測値は `ping` にだけ残す。

    `FileboxTransport` は全レスポンスに `_timing_ms` / `_reaper_ms` を足す。
    L1（ops）ではそのままにしておく —— `bench` が読んでいて、
    レイテンシは**人間が**気にする値だから。
    だが 18 ツール全部の返り値に乗ると、LLM が読む JSON に毎回 2 キーのノイズが載る。
    **L2 で落とす。** 例外はレイテンシの報告そのものが仕事の `ping` だけ。
    """

    PAYLOAD = {"track_count": 1, "tracks": [], "_timing_ms": 12.3, "_reaper_ms": 1.0}

    def test_ping_keeps_timing(self):
        mcp = build_server(StubTransport(dict(self.PAYLOAD, reaper_version="7.62/x64")))
        payload = json.loads(run(mcp.call_tool("ping", {})).content[0].text)
        assert payload["_timing_ms"] == 12.3
        assert payload["_reaper_ms"] == 1.0

    def test_other_tools_drop_timing(self):
        mcp = build_server(StubTransport(dict(self.PAYLOAD)))
        payload = json.loads(run(mcp.call_tool("get_project_state", {})).content[0].text)
        assert "_timing_ms" not in payload
        assert "_reaper_ms" not in payload
        assert payload["track_count"] == 1, "計測値以外まで落としている"

    def test_resource_drops_timing(self):
        mcp = build_server(StubTransport(dict(self.PAYLOAD)))
        contents = list(run(mcp.read_resource("reaper://project/state")))
        payload = json.loads(contents[0].content)
        assert "_timing_ms" not in payload
        assert payload["track_count"] == 1

    def test_ops_keep_timing(self):
        """L1 は落とさない。ops を直接呼ぶスクリプトが計測値を読めなくなる。"""
        from reaper_mcp.ops import project as project_ops

        state = project_ops.project_state(StubTransport(dict(self.PAYLOAD)))
        assert state["_timing_ms"] == 12.3

    def test_only_ping_opts_in(self):
        """`timing=True` を足すときは、ここを見て意図的にやること。"""
        from reaper_mcp.tools.registry import registered_tools

        assert [s.name for s in registered_tools() if s.timing] == ["ping"]


# --------------------------------------------------------------- registry


class TestRegistry:
    """`ctx` の束縛と、起動オプションによる露出の切り替え。

    ツールをモジュールに分けたことで、`ctx` が LLM に漏れる／
    `--read-only` が素通しになる、という新しい壊れ方が生まれた。
    """

    def test_ctx_is_not_visible_to_the_model(self):
        mcp = build_server(StubTransport({}))
        for tool in run(mcp.list_tools()):
            assert "ctx" not in tool.input_schema.get("properties", {}), (
                f"{tool.name} の入力スキーマに ctx が漏れている"
            )

    def test_read_only_hides_write_tools(self):
        """引数で弾くのではなく、そもそも一覧に出さない。"""
        mcp = build_server(StubTransport({}), read_only=True)
        names = {t.name for t in run(mcp.list_tools())}
        assert "set_track" not in names
        assert {"ping", "get_project_state"} <= names

    def test_read_only_still_serves_the_resource(self):
        mcp = build_server(StubTransport({"track_count": 0, "tracks": []}), read_only=True)
        contents = list(run(mcp.read_resource("reaper://project/state")))
        assert json.loads(contents[0].content)["track_count"] == 0

    def test_tool_requires_ctx_as_first_argument(self):
        from reaper_mcp.tools.registry import tool

        with pytest.raises(TypeError, match="ctx"):

            @tool()
            def broken(track: str) -> dict:
                """説明はある。"""
                return {}

    def test_tool_requires_a_docstring(self):
        """docstring は LLM が読む唯一の説明。無いまま登録されると選べない。"""
        from reaper_mcp.tools.registry import ToolContext, tool

        with pytest.raises(TypeError, match="docstring"):

            @tool()
            def undocumented(ctx: ToolContext) -> dict:
                return {}


class TestBatching:
    """「1 往復でまとめて変える」を L2 で守れているか。"""

    def _capture(self, args: dict) -> dict:
        captured: dict[str, Any] = {}

        class Recording(StubTransport):
            def call(self, lua: str, *, undo: str | None = None, timeout: float | None = None):
                captured["lua"] = lua
                captured["undo"] = undo
                return {"tracks": [], "count": 0}

        mcp = build_server(Recording({}))
        run(mcp.call_tool("set_track", args))
        return captured

    def test_multiple_tracks_are_one_call(self):
        captured = self._capture({"track": ["gtr l", "gtr r"], "volume": "-3dB"})
        assert captured["undo"] == "MCP: set track (volume) x2"
        assert 'resolve_tracks({"gtr l", "gtr r"})' in lua_body(captured["lua"])

    def test_single_track_label_is_unchanged(self):
        captured = self._capture({"track": "bass", "volume": "-3dB"})
        assert captured["undo"] == "MCP: set track (volume)"

    def test_relative_is_marked_in_the_undo_label(self):
        """undo 履歴を見て「相対で下げた」と分かること。"""
        captured = self._capture({"track": "bass", "volume": "-3dB", "relative": True})
        assert captured["undo"] == "MCP: set track (volume, relative)"
        assert "add_db(tr, -3.0)" in lua_body(captured["lua"])

    def test_renaming_many_tracks_at_once_is_refused(self):
        """全部同じ名前になるだけなので、黙って実行しない。"""
        mcp = build_server(StubTransport({}))
        with pytest.raises(ToolError) as caught:
            run(mcp.call_tool("set_track", {"track": ["kick", "snare"], "name": "Drums"}))
        assert "1 本ずつ" in str(caught.value)


# ------------------------------------------------------------ 入力スキーマ


class TestInputSchema:
    """署名から生成される JSON スキーマが、LLM にとって使える形になっているか。"""

    def _schema(self, name: str) -> dict:
        mcp = build_server(StubTransport({}))
        by_name = {t.name: t for t in run(mcp.list_tools())}
        return by_name[name].input_schema

    def test_module_level_constants_in_annotations_are_resolved(self):
        """注釈を文字列のままラッパに移すとサーバごと起動しなくなる。

        `from __future__ import annotations` で注釈は文字列になり、pydantic は
        それをツールの定義モジュールではない名前空間で解決しようとする。
        `Literal[...]` やモジュール定数を書いた瞬間に "is not fully defined" で
        `list_tools` が例外になる（実際に踏んだ）。
        """
        properties = self._schema("transport")["properties"]
        assert "bar 5" in properties["position"]["description"]

    def test_enum_choices_are_visible_to_the_model(self):
        """選択肢がスキーマに出ていれば、LLM は説明文を読まなくても外さない。"""
        action = json.dumps(self._schema("transport")["properties"]["action"])
        for choice in ("play", "stop", "pause", "record"):
            assert choice in action

    def test_markers_action_is_required(self):
        schema = self._schema("markers")
        assert "action" in schema.get("required", [])


# --------------------------------------------------------- 時間まわりの 2 ツール


class TestTimeTools:
    def _capture(self, name: str, args: dict) -> dict:
        captured: dict[str, Any] = {}

        class Recording(StubTransport):
            def call(self, lua: str, *, undo: str | None = None, timeout: float | None = None):
                captured["lua"] = lua
                captured["undo"] = undo
                return {}

        mcp = build_server(Recording({}))
        run(mcp.call_tool(name, args))
        return captured

    def test_loop_a_range_and_play_is_one_round_trip(self):
        """範囲指定と再生を分けると 2 往復になる。"""
        captured = self._capture(
            "transport",
            {"action": "play", "time_selection": ["bar 5", "bar 9"], "loop": True},
        )
        body = lua_body(captured["lua"])
        assert "GetSet_LoopTimeRange(true" in body
        assert "GetSetRepeat(1)" in body
        assert "OnPlayButton()" in body

    def test_playback_does_not_pollute_the_undo_history(self):
        captured = self._capture("transport", {"action": "play", "position": "bar 2"})
        assert captured["undo"] is None

    def test_time_selection_is_undoable(self):
        captured = self._capture("transport", {"time_selection": ["bar 1", "bar 5"]})
        assert captured["undo"] == "MCP: set time selection"

    def test_positions_are_sent_as_specs_not_seconds(self):
        """秒に直すのは Lua 側。Python が直すとテンポ変化で壊れる。"""
        captured = self._capture("transport", {"position": "bar 5"})
        body = lua_body(captured["lua"])
        assert 'kind = "bar"' in body and "value = 5" in body

    def test_set_tempo_is_one_round_trip(self):
        captured = self._capture("set_tempo", {"bpm": 140, "time_sig": "6/8"})
        body = lua_body(captured["lua"])
        assert "SetTempoTimeSigMarker" in body
        assert captured["undo"] == "MCP: set tempo 140, 6/8"

    def test_set_tempo_nothing_specified_says_what_is_missing(self):
        mcp = build_server(StubTransport({}))
        with pytest.raises(ToolError) as caught:
            run(mcp.call_tool("set_tempo", {}))
        assert "bpm" in str(caught.value)

    def test_adding_a_region_needs_only_a_length(self):
        captured = self._capture(
            "markers", {"action": "add", "name": "Chorus", "at": "bar 5", "length": "8 bars"}
        )
        body = lua_body(captured["lua"])
        assert "local is_region = true" in body
        assert captured["undo"] == "MCP: add region 'Chorus'"

    def test_add_without_a_position_says_what_is_missing(self):
        mcp = build_server(StubTransport({}))
        with pytest.raises(ToolError) as caught:
            run(mcp.call_tool("markers", {"action": "add", "name": "Verse"}))
        assert 'at="bar 5"' in str(caught.value)

    def test_remove_without_a_target_says_what_is_missing(self):
        mcp = build_server(StubTransport({}))
        with pytest.raises(ToolError) as caught:
            run(mcp.call_tool("markers", {"action": "remove"}))
        assert "target" in str(caught.value)

    def test_bad_position_message_shows_the_accepted_forms(self):
        mcp = build_server(StubTransport({}))
        with pytest.raises(ToolError) as caught:
            run(mcp.call_tool("transport", {"position": "soon"}))
        message = str(caught.value)
        assert "引数エラー" in message
        assert "bar 5" in message and "5.1.0" in message

    def test_read_only_hides_both_tools(self):
        mcp = build_server(StubTransport({}), read_only=True)
        names = {t.name for t in run(mcp.list_tools())}
        assert "transport" not in names and "markers" not in names
        assert "set_tempo" not in names

    def test_annotations_match_what_the_tools_actually_do(self):
        """同じ引数で 2 回呼んだときの結果が変わるかどうかを注釈が表している。"""
        mcp = build_server(StubTransport({}))
        by_name = {t.name: t for t in run(mcp.list_tools())}
        assert by_name["transport"].annotations.idempotent_hint is True
        assert by_name["markers"].annotations.idempotent_hint is False
        assert by_name["set_tempo"].annotations.read_only_hint is False
        assert by_name["set_tempo"].annotations.idempotent_hint is True


class TestMidiTools:
    """MIDI の 3 ツールが LLM にどう見えるか。"""

    def _capture(self, name: str, args: dict) -> dict:
        captured: dict[str, Any] = {}

        class Recording(StubTransport):
            def call(self, lua, *, undo=None, timeout=None):
                captured["lua"] = lua
                captured["undo"] = undo
                return {"items": [], "count": 0}

        mcp = build_server(Recording({}))
        run(mcp.call_tool(name, args))
        return captured

    def test_all_three_are_registered(self):
        mcp = build_server(StubTransport({}))
        names = {t.name for t in run(mcp.list_tools())}
        assert {"write_midi", "read_midi", "edit_midi"} <= names

    def test_read_only_keeps_the_reader_and_hides_the_writers(self):
        mcp = build_server(StubTransport({}), read_only=True)
        names = {t.name for t in run(mcp.list_tools())}
        assert "read_midi" in names
        assert "write_midi" not in names and "edit_midi" not in names

    def test_annotations_match_what_the_tools_actually_do(self):
        mcp = build_server(StubTransport({}))
        by_name = {t.name: t for t in run(mcp.list_tools())}
        assert by_name["read_midi"].annotations.read_only_hint is True
        # 同じノートを書き直しても結果は同じ（アイテムは増えない）
        assert by_name["write_midi"].annotations.idempotent_hint is True
        # 移調を 2 回かけると 2 回上がる
        assert by_name["edit_midi"].annotations.idempotent_hint is False

    def test_description_states_the_note_convention(self):
        """C3 = 60 は LLM が知らないと 1 オクターブずれる。"""
        mcp = build_server(StubTransport({}))
        by_name = {t.name: t for t in run(mcp.list_tools())}
        notes = by_name["write_midi"].input_schema["properties"]["notes"]
        assert "C3" in notes["description"] and "60" in notes["description"]

    def test_mode_choices_are_visible_to_the_model(self):
        """Literal は enum としてスキーマに出る（注釈解決の回帰も兼ねる）。"""
        mcp = build_server(StubTransport({}))
        by_name = {t.name: t for t in run(mcp.list_tools())}
        mode = by_name["write_midi"].input_schema["properties"]["mode"]
        assert set(mode.get("enum", [])) == {"replace", "merge", "append"}

    def test_required_arguments(self):
        mcp = build_server(StubTransport({}))
        by_name = {t.name: t for t in run(mcp.list_tools())}
        assert set(by_name["write_midi"].input_schema["required"]) == {"track", "notes"}
        assert by_name["read_midi"].input_schema["required"] == ["track"]

    def test_a_bad_note_name_reaches_the_model(self):
        """エラーが握り潰されると LLM は同じ呼び出しを繰り返す。"""
        mcp = build_server(StubTransport({}))
        with pytest.raises(ToolError) as caught:
            run(mcp.call_tool("write_midi", {"track": "Bass", "notes": [{"note": "H3"}]}))
        message = str(caught.value)
        assert "引数エラー" in message
        assert "H3" in message and "C3" in message

    def test_velocity_zero_explains_itself_to_the_model(self):
        mcp = build_server(StubTransport({}))
        with pytest.raises(ToolError) as caught:
            run(
                mcp.call_tool(
                    "write_midi",
                    {"track": "Bass", "notes": [{"note": "C3", "vel": 0}]},
                )
            )
        assert "書いても消えます" in str(caught.value)

    def test_omitted_arguments_are_not_sent(self):
        body = lua_body(self._capture("write_midi", {"track": "Bass", "notes": [{"note": "C3"}]})["lua"])
        assert "local at_spec = nil" in body
        assert "local len_spec = nil" in body
        assert "local item_spec = nil" in body

    def test_writing_is_one_undo_block(self):
        captured = self._capture(
            "write_midi", {"track": "Bass", "notes": [{"note": "C3"}, {"note": "E3"}]}
        )
        assert captured["undo"] == "MCP: replace 2 notes"

    def test_reading_makes_no_undo_block(self):
        assert self._capture("read_midi", {"track": "Bass"})["undo"] is None

    def test_several_tracks_are_one_call(self):
        """1 往復でまとめて変えられること。"""
        captured = self._capture(
            "write_midi", {"track": ["Bass", "Synth"], "notes": [{"note": "C3"}]}
        )
        body = lua_body(captured["lua"])
        assert 'resolve_tracks({"Bass", "Synth"})' in body
        assert captured["undo"].endswith("x2")


class TestFxTools:
    """FX の 2 ツールが LLM にどう見えるか。"""

    def _tool(self, name: str, read_only: bool = False):
        mcp = build_server(StubTransport({}), read_only=read_only)
        return {t.name: t for t in run(mcp.list_tools())}[name]

    def _error(self, name: str, args: dict) -> str:
        mcp = build_server(StubTransport({}))
        with pytest.raises(ToolError) as caught:
            run(mcp.call_tool(name, args))
        return str(caught.value)

    def test_both_are_registered(self):
        mcp = build_server(StubTransport({}))
        assert {"add_fx", "set_fx"} <= {t.name for t in run(mcp.list_tools())}

    def test_read_only_hides_both(self):
        """FX の読み取りは `reaper://project/state` が担う。書き込み専用の 2 つ。"""
        mcp = build_server(StubTransport({}), read_only=True)
        names = {t.name for t in run(mcp.list_tools())}
        assert "add_fx" not in names and "set_fx" not in names

    def test_annotations_match_what_the_tools_actually_do(self):
        # 同じ add_fx を 2 回呼ぶと FX が 2 個になる。しかも消す手段は set_fx 側
        assert self._tool("add_fx").annotations.idempotent_hint is False
        assert self._tool("add_fx").annotations.destructive_hint is True
        # 同じ値を 2 回設定しても結果は同じ
        assert self._tool("set_fx").annotations.idempotent_hint is True

    def test_module_level_constants_in_annotations_are_resolved(self):
        """説明を定数に括り出した箇所が文字列注釈のまま残っていないこと。"""
        properties = self._tool("set_fx").input_schema["properties"]
        assert "80Hz" in properties["params"]["description"]
        assert "guid" in properties["fx"]["description"]

    def test_required_arguments(self):
        # add_fx は fx か chain のどちらか。排他はツールの中で見る
        # アイテムの FX は item だけで指せるので track も必須にしない（track か item かはツールの中で見る）
        assert self._tool("add_fx").input_schema.get("required", []) == []
        assert self._tool("set_fx").input_schema["required"] == ["fx"]
        assert "track か item" in self._error("add_fx", {"fx": "ReaEQ"})
        assert set(self._tool("save_chain").input_schema["required"]) == {"track", "name"}

    def test_fx_or_chain_is_required(self):
        message = self._error("add_fx", {"track": "Bass"})
        assert "fx" in message and "chain" in message

    def test_chain_cannot_be_combined_with_fx_settings(self):
        for extra in ({"fx": "ReaEQ"}, {"preset": "Classic"}, {"params": {"freq": "80Hz"}}):
            message = self._error("add_fx", {"track": "Bass", "chain": "vocal", **extra})
            assert "引数エラー" in message and "同時に指定できません" in message

    def test_save_chain_writes_a_file_so_it_is_not_undoable(self):
        annotations = self._tool("save_chain").annotations
        assert annotations.read_only_hint is False and annotations.destructive_hint is True
        assert "undo" in (self._tool("save_chain").description or "")

    def test_read_only_hides_save_chain(self):
        mcp = build_server(StubTransport({}), read_only=True)
        assert "save_chain" not in {t.name for t in run(mcp.list_tools())}

    def test_save_chain_takes_one_track(self):
        # スキーマ（str | int）の段階で弾かれる。ops 側でも配列は拒否する（test_bridge_lua）
        message = self._error("save_chain", {"track": ["Bass", "Gtr"], "name": "x"})
        assert "track" in message

    def test_bad_chain_names_are_refused_before_reaper(self):
        for bad in ("../x", "/abs", "a:b", "", "a//b"):
            message = self._error("save_chain", {"track": "Bass", "name": bad})
            assert "引数エラー" in message, bad

    def test_chains_are_announced_only_with_find_fx_and_save_chain(self):
        from reaper_mcp.server import build_instructions
        from reaper_mcp.tools.registry import registered_tools

        specs = {spec.name: spec for spec in registered_tools()}
        with_find = build_instructions([specs["find_fx"], specs["add_fx"]])
        assert 'add_fx(chain="名前")' in with_find and "save_chain" not in with_find
        assert "save_chain" in build_instructions([specs["save_chain"]])

    def test_the_display_value_convention_is_in_the_description(self):
        """内部値で書かれると単位も範囲も合わない。ここが伝わらないと全部外れる。"""
        description = self._tool("add_fx").input_schema["properties"]["params"]["description"]
        assert "表示値" in description

    def test_the_index_key_syntax_is_in_the_description(self):
        """同名パラメータのエラーは index を案内する。JSON で書ける形が伝わっていないと詰む。"""
        for name in ("add_fx", "set_fx"):
            description = self._tool(name).input_schema["properties"]["params"]["description"]
            assert '{"9"' in description

    def test_the_time_budget_is_in_the_description(self):
        """打ち切りをエラーにしない以上、説明で伝わっていないと気づけない。"""
        assert "3 秒" in (self._tool("add_fx").description or "")

    def test_the_escape_hatch_is_in_the_description(self):
        assert "normalized=true" in (self._tool("set_fx").description or "")

    def test_a_missing_plugin_name_reaches_the_model(self):
        assert "fx" in self._error("add_fx", {"track": "Bass"})

    def test_an_index_cannot_name_a_plugin_to_insert(self):
        """set_fx の fx は index で指せるが、まだ無いものは index では指せない。

        同じ名前の引数で意味が違うので、スキーマの側で分けておく。
        """
        assert "integer" not in json.dumps(self._tool("add_fx").input_schema["properties"]["fx"])
        assert "integer" in json.dumps(self._tool("set_fx").input_schema["properties"]["fx"])

    def test_delete_cannot_be_combined(self):
        message = self._error("set_fx", {"track": "Bass", "fx": 0, "delete": True, "at": 1})
        assert "引数エラー" in message and "delete" in message

    def test_no_attribute_specified_message_reaches_the_model(self):
        message = self._error("set_fx", {"track": "Bass", "fx": "ReaEQ"})
        assert "1 つも指定されていません" in message

    def test_a_bad_parameter_value_reaches_the_model(self):
        message = self._error(
            "set_fx", {"track": "Bass", "fx": "ReaEQ", "params": {"freq": None}}
        )
        assert "引数エラー" in message
        assert "80Hz" in message, "正しい書き方の例が含まれていない"

    def test_a_normalized_value_out_of_range_reaches_the_model(self):
        message = self._error(
            "set_fx",
            {"track": "Bass", "fx": "ReaEQ", "params": {"freq": 80}, "normalized": True},
        )
        assert "0.0" in message and "1.0" in message

    def test_omitted_arguments_are_not_sent(self):
        captured: dict[str, Any] = {}

        class Recording(StubTransport):
            def call(self, lua, *, undo=None, timeout=None):
                captured["lua"] = lua
                captured["undo"] = undo
                return {"fx": [], "count": 0}

        mcp = build_server(Recording({}))
        run(mcp.call_tool("set_fx", {"track": "Bass", "fx": "ReaEQ", "enabled": False}))

        body = lua_body(captured["lua"])
        assert "SetEnabled" in body
        assert "SetOffline" not in body, "指定していない offline が書き込まれている"
        assert captured["undo"] == "MCP: set fx (enabled)"

    def test_raw_parameter_writes_never_leave_the_server(self):
        """`TrackFX_SetParam` は範囲外を黙って丸める。要求値をそのまま渡してはいけない。

        呼ぶのは [min, max] 内の位置から書く param_write だけ（ReaEQ の Gain の目盛り対策）。
        """
        captured: dict[str, Any] = {}

        class Recording(StubTransport):
            def call(self, lua, *, undo=None, timeout=None):
                captured["lua"] = lua
                return {"fx": [], "count": 0}

        mcp = build_server(Recording({}))
        run(mcp.call_tool("add_fx", {"track": "Bass", "fx": "ReaEQ", "params": {"freq": 80}}))
        calls = [ln.strip() for ln in captured["lua"].splitlines() if "TrackFX_SetParam(" in ln]
        assert calls == ["_R.TrackFX_SetParam(tr, j, p, lo + (hi - lo) * t)"]


class TestItemTools:
    """アイテムの 3 ツールが LLM にどう見えるか。"""

    def _tool(self, name: str, read_only: bool = False):
        mcp = build_server(StubTransport({}), read_only=read_only)
        return {t.name: t for t in run(mcp.list_tools())}[name]

    def _error(self, name: str, args: dict) -> str:
        mcp = build_server(StubTransport({}))
        with pytest.raises(ToolError) as caught:
            run(mcp.call_tool(name, args))
        return str(caught.value)

    def test_all_three_are_registered(self):
        mcp = build_server(StubTransport({}))
        assert {"list_items", "add_item", "edit_item"} <= {t.name for t in run(mcp.list_tools())}

    def test_read_only_keeps_the_reader_and_hides_the_writers(self):
        mcp = build_server(StubTransport({}), read_only=True)
        names = {t.name for t in run(mcp.list_tools())}
        assert "list_items" in names
        assert "add_item" not in names and "edit_item" not in names

    def test_annotations_match_what_the_tools_actually_do(self):
        # 同じ add_item を 2 回呼ぶとアイテムが 2 個になる
        assert self._tool("add_item").annotations.idempotent_hint is False
        assert self._tool("add_item").annotations.destructive_hint is True
        # edit_item は消す・割るも持つので破壊的側
        assert self._tool("edit_item").annotations.destructive_hint is True
        assert self._tool("list_items").annotations.read_only_hint is True

    def test_module_level_constants_in_annotations_are_resolved(self):
        """説明を定数に括り出した箇所が文字列注釈のまま残っていないこと。"""
        properties = self._tool("edit_item").input_schema["properties"]
        assert "guid" in properties["item"]["description"]
        assert "丸めて" in properties["fade_in"]["description"]

    def test_literal_annotations_are_visible_to_the_model(self):
        kinds = self._tool("list_items").input_schema["properties"]["kind"]
        assert "audio" in json.dumps(kinds)

    def test_required_arguments(self):
        # file を省くと空アイテム（メモの札）になるので、必須は track だけ
        assert self._tool("add_item").input_schema["required"] == ["track"]
        # 読み取りと編集は「全部」「選択中」も指せるので必須引数を持たない
        assert self._tool("list_items").input_schema.get("required", []) == []
        assert self._tool("edit_item").input_schema.get("required", []) == []

    def test_the_default_position_is_in_the_description(self):
        """at 省略時にどこへ置かれるかが分からないと、LLM は毎回カーソルを読みに行く。"""
        at = self._tool("add_item").input_schema["properties"]["at"]["description"]
        assert "カーソル" in at

    def test_the_playrate_trap_is_in_the_description(self):
        """速度を変えてもアイテム長は追従しない（実測）。黙っていると後半が無音になる。"""
        description = self._tool("edit_item").input_schema["properties"]["playrate"]
        assert "追従しない" in description["description"]

    def test_a_missing_file_argument_reaches_the_model(self):
        assert "file" in self._error("add_item", {"track": "Kick"})

    def test_a_bad_fade_shape_reaches_the_model(self):
        message = self._error(
            "edit_item", {"track": "Kick", "fade_in_shape": "fast start"}
        )
        assert "linear" in message

    def test_delete_cannot_be_combined(self):
        message = self._error("edit_item", {"track": "Kick", "delete": True, "gain": "-6dB"})
        assert "delete" in message

    def test_no_target_message_reaches_the_model(self):
        assert "track か item" in self._error("edit_item", {"gain": "-6dB"})

    def test_omitted_arguments_are_not_sent(self):
        """指定しなかった属性に触らないこと（触ると既定値で上書きしてしまう）。"""
        calls: list[str] = []

        class Recording(StubTransport):
            def call(self, lua: str, *, undo: str | None = None, timeout: float | None = None):
                calls.append(lua)
                return {}

        mcp = build_server(Recording({}))
        run(mcp.call_tool("edit_item", {"track": "Kick", "gain": "-6dB"}))
        body = lua_body(calls[-1])
        assert "gain = -6.0" in body
        for key in ("fade_in", "mute", "playrate", "name"):
            assert f"{key} =" not in body

    def test_reading_makes_no_undo_block(self):
        calls: list[dict] = []

        class Recording(StubTransport):
            def call(self, lua: str, *, undo: str | None = None, timeout: float | None = None):
                calls.append({"lua": lua, "undo": undo})
                return {}

        mcp = build_server(Recording({}))
        run(mcp.call_tool("list_items", {"track": "Kick"}))
        assert calls[-1]["undo"] is None


# ------------------------------------------------------- 仕上げの 2 つ


class TestAutomationTool:
    """write_automation が LLM にどう見えるか。"""

    def test_is_registered(self):
        mcp = build_server(StubTransport({}))
        names = {t.name for t in run(mcp.list_tools())}
        assert "write_automation" in names

    def test_read_only_hides_it(self):
        mcp = build_server(StubTransport({}), read_only=True)
        names = {t.name for t in run(mcp.list_tools())}
        assert "write_automation" not in names

    def test_description_says_values_are_display_units(self):
        """生の値を入れると音が消える。LLM が読む唯一の説明で釘を刺す。"""
        mcp = build_server(StubTransport({}))
        by_name = {t.name: t for t in run(mcp.list_tools())}
        points = by_name["write_automation"].input_schema["properties"]["points"]
        assert "-6dB" in points["description"]
        assert "画面に出ている単位" in points["description"]

    def test_argument_errors_reach_the_model(self):
        mcp = build_server(StubTransport({}))
        with pytest.raises(ToolError) as caught:
            run(mcp.call_tool(
                "write_automation",
                {"track": "Bass", "points": [{"at": "bar 1", "value": "0dB", "vel": 96}]},
            ))
        assert "知らないキー" in str(caught.value)


class TestRenderTool:
    """render は undo で戻らないツール。"""

    def test_is_registered_with_irreversible_annotations(self):
        mcp = build_server(StubTransport({}))
        by_name = {t.name: t for t in run(mcp.list_tools())}
        assert "render" in by_name
        annotations = by_name["render"].annotations
        assert annotations.read_only_hint is False
        assert annotations.destructive_hint is True
        # ファイルシステムに触る = 外の世界に出る唯一のツール
        assert annotations.open_world_hint is True

    def test_no_render_hides_only_render(self):
        mcp = build_server(StubTransport({}), allow_render=False)
        names = {t.name for t in run(mcp.list_tools())}
        assert "render" not in names
        assert {"write_midi", "add_fx", "write_automation"} <= names

    def test_read_only_hides_it_too(self):
        mcp = build_server(StubTransport({}), read_only=True)
        names = {t.name for t in run(mcp.list_tools())}
        assert "render" not in names

    def test_description_warns_that_the_ui_freezes(self):
        """レンダ中は REAPER が完全に止まる（実測）。説明に書く。"""
        mcp = build_server(StubTransport({}))
        by_name = {t.name: t for t in run(mcp.list_tools())}
        assert "止まる" in (by_name["render"].description or "")

    def test_wildcards_are_refused_before_reaper_is_touched(self):
        """$ はファイル名ではなくワイルドカード。触る前に止める。"""
        mcp = build_server(StubTransport({}))
        with pytest.raises(ToolError) as caught:
            run(mcp.call_tool("render", {"output": "D:/mix/$project.wav"}))
        assert "ワイルドカード" in str(caught.value)


class TestAnalyzeAudioTool:
    """analyze_audio。読むだけで、依存が無いときの直し方が LLM に届くこと。"""

    #: 解決の往復とラウドネスの往復の両方に同じ dict を返す（それぞれ自分のキーだけ読む）
    PAYLOAD = {
        "sources": [{"file": "C:/ref/song.mp3", "length": 214.3, "samplerate": 44100,
                     "channels": 2, "offset": 0.0}],
        "levels": {"lufs_i": -8.9, "lufs_s_max": -6.8, "lufs_m_max": -5.1, "true_peak_dbtp": -0.2},
        "sections": [],
    }

    @pytest.fixture(autouse=True)
    def _fresh_cache(self):
        from reaper_mcp.ops import analyze as analyze_ops

        analyze_ops.clear_cache()
        yield
        analyze_ops.clear_cache()

    def test_is_read_only_and_stays_in_restricted_modes(self):
        by_name = {t.name: t for t in run(build_server(StubTransport({})).list_tools())}
        assert by_name["analyze_audio"].annotations.read_only_hint is True
        for options in ({"read_only": True}, {"allow_render": False}):
            names = {t.name for t in run(build_server(StubTransport({}), **options).list_tools())}
            assert "analyze_audio" in names, options

    def test_description_explains_the_numbers(self):
        by_name = {t.name: t for t in run(build_server(StubTransport({})).list_tools())}
        description = by_name["analyze_audio"].description or ""
        assert "double_or_half" in description
        assert "source − compare" in description
        assert "止まる" in description

    def test_missing_packages_reach_the_model(self, monkeypatch):
        from reaper_mcp.analysis import INSTALL_HINT
        from reaper_mcp.ops import analyze as analyze_ops

        monkeypatch.setattr(analyze_ops, "missing_dependency", lambda: INSTALL_HINT)
        mcp = build_server(StubTransport(self.PAYLOAD))
        with pytest.raises(ToolError) as caught:
            run(mcp.call_tool("analyze_audio", {"source": "song.mp3", "measure": ["spectrum"]}))
        assert 'uv pip install -e ".[analysis]"' in str(caught.value)

    def test_skipped_reaches_the_model(self, monkeypatch):
        from reaper_mcp.analysis import INSTALL_HINT
        from reaper_mcp.ops import analyze as analyze_ops

        monkeypatch.setattr(analyze_ops, "missing_dependency", lambda: INSTALL_HINT)
        mcp = build_server(StubTransport(self.PAYLOAD))
        payload = json.loads(run(mcp.call_tool("analyze_audio", {"source": "song.mp3"})).content[0].text)
        assert payload["loudness"]["lufs_i"] == -8.9
        assert [s["measure"] for s in payload["skipped"]] == ["spectrum", "tempo", "key"]
        assert "uv pip install" in payload["skipped"][0]["reason"]

    def test_bar_range_error_reaches_the_model(self):
        mcp = build_server(StubTransport(self.PAYLOAD))
        with pytest.raises(ToolError) as caught:
            run(mcp.call_tool("analyze_audio", {"source": "song.mp3", "range": ["bar 1", "bar 9"]}))
        assert "小節" in str(caught.value)
