"""bridge.lua の実コードを Lua 5.4 上で動かすテスト。

REAPER は不要。fake な ``reaper`` テーブルを注入し、
**Python が生成した Lua チャンクが実際に走って正しい JSON を返すこと** を確認する。

ここが通れば、REAPER に持っていって落ちる余地は
「fake と本物の ReaScript API の差異」だけに絞られる。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

lupa = pytest.importorskip("lupa", reason="lupa（組み込み Lua）が必要")
from lupa import lua54  # noqa: E402

from reaper_mcp.ops import automation as automation_ops  # noqa: E402
from reaper_mcp.ops import chain as chain_ops  # noqa: E402
from reaper_mcp.ops import fx as fx_ops  # noqa: E402
from reaper_mcp.ops import item as item_ops  # noqa: E402
from reaper_mcp.ops import marker as marker_ops  # noqa: E402
from reaper_mcp.ops import midi as midi_ops  # noqa: E402
from reaper_mcp.ops import plugin as plugin_ops  # noqa: E402
from reaper_mcp.ops import project as project_ops  # noqa: E402
from reaper_mcp.ops import render as render_ops  # noqa: E402
from reaper_mcp.ops import time as time_ops  # noqa: E402
from reaper_mcp.ops import track as track_ops  # noqa: E402
from reaper_mcp.transport.base import LuaError, Transport  # noqa: E402
from tests.fakes import FakeTransport, ScriptedTransport  # noqa: E402

BRIDGE_LUA = Path(__file__).resolve().parents[1] / "bridge" / "reaper_mcp_bridge.lua"
FAKE_REAPER_LUA = Path(__file__).resolve().parent / "fake_reaper.lua"


class Bridge:
    """bridge.lua を fake REAPER の上でロードしたもの。"""

    def __init__(self, tmp_path: Path):
        self.rt = lua54.LuaRuntime(unpack_returned_tuples=True)
        g = self.rt.globals()
        g["__FAKE_RESOURCE_PATH"] = str(tmp_path).replace("\\", "/")
        g["__FAKE_ENUMERATE"] = self._enumerate
        g["__FAKE_FILE_EXISTS"] = self._file_exists

        self.fake = self.rt.execute(FAKE_REAPER_LUA.read_text(encoding="utf-8"))
        g["reaper"] = self.fake.reaper
        self.mod = self.rt.execute(BRIDGE_LUA.read_text(encoding="utf-8"))
        assert self.mod is not None, "bridge.lua がテスト seam を返さなかった"

        # ディレクトリは bridge.lua が自分で決めた場所を使う（推測しない）
        self.req_dir = Path(self.mod.req_dir)
        self.res_dir = Path(self.mod.res_dir)
        self.req_dir.mkdir(parents=True, exist_ok=True)
        self.res_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _file_exists(path) -> bool:
        try:
            return Path(path).is_file()
        except OSError:
            return False

    @staticmethod
    def _enumerate(directory, index):
        try:
            names = sorted(p.name for p in Path(directory).iterdir() if p.is_file())
        except OSError:
            return None
        return names[index] if index < len(names) else None

    # -- 実行経路 ------------------------------------------------------------

    def run(self, lua: str, undo: str | None = None):
        """bridge.lua の execute() をそのまま呼ぶ。"""
        return self.mod.execute(lua, undo or "")

    def round_trip(self, lua: str, undo: str | None = None) -> dict:
        """リクエストファイル書き込み → handle() → レスポンス読み取り の全経路。"""
        request_id = "testreq001"
        payload = f"{request_id}\n{undo or ''}\n{lua}"
        (self.req_dir / f"{request_id}.req").write_bytes(payload.encode("utf-8"))

        self.mod.handle(f"{request_id}.req")

        response = self.res_dir / f"{request_id}.res"
        assert response.is_file(), "レスポンスファイルが書かれていない"
        obj = json.loads(response.read_text(encoding="utf-8"))
        assert obj["id"] == request_id
        return obj

    @property
    def undo_blocks(self) -> list[str]:
        blocks = self.fake.state.undo_blocks
        return [blocks[i].desc for i in range(1, len(blocks) + 1)]

    @property
    def open_undo(self) -> int:
        return int(self.fake.state.open_undo)

    @property
    def last_undo_block(self) -> dict:
        """直近の undo ブロック。`items_dirtied` は MarkTrackItemsDirty の回数。"""
        blocks = self.fake.state.undo_blocks
        block = blocks[len(blocks)]
        return {
            "desc": block["desc"],
            "flags": block["flags"],
            "items_dirtied": int(block["items_dirtied"]),
        }

    def add_track(self, name: str, **opts):
        return self.fake.add_track(name, self.rt.table_from(opts))

    def add_media(self, path: str, **opts) -> str:
        """fake に「読めるメディアファイル」を登録する（実体は要らない）。"""
        return self.fake.add_media_file(path, self.rt.table_from(opts))

    def add_unreadable(self, path: str) -> str:
        """存在するが音として読めないファイル（実機ではソース長 0 になる）。"""
        return self.fake.add_unreadable_file(path)

    def add_audio_item(self, track, pos: float, length: float, path: str | None = None):
        return self.fake.add_audio_item(track, pos, length, path)

    def set_tempo_map(self, segments: list[dict]) -> None:
        """テンポ／拍子の区間を差し替える。measure は 0 始まり。"""
        rows = [self.rt.table_from(seg) for seg in segments]
        self.fake.set_tempo_map(self.rt.table_from(rows))

    def eval(self, expression: str):
        """prelude 込みで式を 1 つ評価する（ops を経由せず Lua ヘルパを直接叩く）。"""
        from reaper_mcp.core.luagen import build_chunk

        obj = self.round_trip(build_chunk(f"return {expression}"))
        assert obj["ok"] is True, obj.get("error")
        return obj["result"]

    @property
    def render_settings(self) -> dict:
        """レンダ設定のスナップショット（借りて返しているかの検証に使う）。"""
        r = self.fake.state.render
        keys = ("RENDER_FILE", "RENDER_PATTERN", "RENDER_BOUNDSFLAG",
                "RENDER_STARTPOS", "RENDER_ENDPOS", "RENDER_ADDTOPROJ", "renders")
        return {k: r[k] for k in keys}

    @property
    def markers(self) -> list:
        markers = self.fake.state.markers
        return [markers[i] for i in range(1, len(markers) + 1)]


@pytest.fixture
def bridge(tmp_path: Path) -> Bridge:
    return Bridge(tmp_path)


# ---------------------------------------------------------------- JSON encoder


class TestJsonEncoder:
    @pytest.mark.parametrize(
        "expr,expected",
        [
            ("nil", None),
            ("true", True),
            ("false", False),
            ("0", 0),
            ("-42", -42),
            ("1.5", 1.5),
            ('"hello"', "hello"),
            ('""', ""),
            ("{1, 2, 3}", [1, 2, 3]),
            ("{a = 1}", {"a": 1}),
            ("{}", {}),
        ],
    )
    def test_scalars_and_containers(self, bridge: Bridge, expr, expected):
        obj = bridge.round_trip(f"return {expr}")
        assert obj["ok"] is True
        assert obj["result"] == expected

    def test_arr_marker_forces_json_array(self, bridge: Bridge):
        """空リストがオブジェクト {} ではなく配列 [] になること。"""
        obj = bridge.round_trip("return { xs = arr({}) }")
        assert obj["result"] == {"xs": []}

    def test_string_escaping_round_trips(self, bridge: Bridge):
        hostile = 'quote " backslash \\ newline \n tab \t ctrl \x01'
        chunk = f"return {{ s = {_lua(hostile)} }}"
        obj = bridge.round_trip(chunk)
        assert obj["result"]["s"] == hostile

    @pytest.mark.parametrize(
        "text",
        [
            "ベース ギター",
            "Café",
            "混合 mixed 文字列",
            "🥁 drums",
            # UTF-8 の継続バイトが 0x80 ちょうどになる文字。
            # Lua の %c は isctrl() 依存でこのバイトに一致してしまい、
            # JSON が壊れる（実際に踏んだ）。
            "送れません",
            "金額",
            "Kick から Drum Bus へ送る",
        ],
    )
    def test_utf8_round_trips(self, bridge: Bridge, text):
        """日本語のトラック名が Python → Lua → JSON → Python で無傷で戻ること。"""
        obj = bridge.round_trip(f"return {{ s = {_lua(text)} }}")
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["s"] == text

    def test_continuation_byte_0x80_is_not_escaped(self, bridge: Bridge):
        """0x80 を \\u0080 に置き換えると UTF-8 の並びが壊れる。生バイトで確認する。"""
        bridge.round_trip('return { s = "送" }')
        raw = (bridge.res_dir / "testreq001.res").read_bytes()
        assert b"\\u0080" not in raw, "継続バイトがエスケープされている"
        assert "送".encode("utf-8") in raw

    def test_real_control_characters_are_still_escaped(self, bridge: Bridge):
        """0x00-0x1F は JSON で必ずエスケープが要る。直したついでに壊していないこと。"""
        obj = bridge.round_trip('return { s = "a\\1b\\31c" }')
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["s"] == "a\x01b\x1fc"
        raw = (bridge.res_dir / "testreq001.res").read_bytes()
        assert b"\\u0001" in raw and b"\\u001f" in raw

    def test_non_finite_becomes_null(self, bridge: Bridge):
        obj = bridge.round_trip("return { inf = math.huge, nan = 0/0 }")
        assert obj["result"] == {"inf": None, "nan": None}

    def test_integers_stay_integers(self, bridge: Bridge):
        """3.0 ではなく 3 で返ること（LLM に見せる JSON が汚れない）。"""
        raw = bridge.res_dir / "testreq001.res"
        bridge.round_trip("return { n = 3 }")
        assert '"n":3' in raw.read_text(encoding="utf-8")


def _lua(value: str) -> str:
    from reaper_mcp.core.luagen import lua_literal

    return lua_literal(value)


# ------------------------------------------------------------------- sandbox


class TestSandbox:
    @pytest.mark.parametrize("name", ["io", "require", "package", "dofile", "loadfile", "debug"])
    def test_dangerous_globals_are_absent(self, bridge: Bridge, name):
        obj = bridge.round_trip(f"return {name} == nil")
        assert obj["result"] is True, f"{name} がサンドボックスから見えている"

    def test_os_execute_is_absent(self, bridge: Bridge):
        obj = bridge.round_trip("return os.execute == nil and os.remove == nil")
        assert obj["result"] is True

    def test_reaper_is_available(self, bridge: Bridge):
        obj = bridge.round_trip("return type(reaper)")
        assert obj["result"] == "table"

    def test_chunk_cannot_pollute_next_chunk(self, bridge: Bridge):
        """1 つのチャンクが書いたグローバルが次のチャンクに漏れないこと。"""
        bridge.round_trip("leaked = 42 return true")
        obj = bridge.round_trip("return leaked")
        assert obj["result"] is None

    def test_chunk_cannot_break_helpers_for_later_chunks(self, bridge: Bridge):
        """チャンクが arr / reaper を潰しても、次のチャンクは無傷であること。"""
        bridge.round_trip("arr = nil reaper = nil return true")
        obj = bridge.round_trip("return { xs = arr({}), r = type(reaper) }")
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"] == {"xs": [], "r": "table"}


# --------------------------------------------------------------------- errors


class TestErrors:
    def test_syntax_error_is_reported(self, bridge: Bridge):
        obj = bridge.round_trip("this is not lua")
        assert obj["ok"] is False
        assert "compile error" in obj["error"]

    def test_runtime_error_is_reported(self, bridge: Bridge):
        obj = bridge.round_trip('error("boom", 0)')
        assert obj["ok"] is False
        assert "boom" in obj["error"]

    def test_undo_block_is_closed_even_on_error(self, bridge: Bridge):
        """エラー時に undo ブロックが開きっぱなしにならないこと。最重要の不変条件。"""
        obj = bridge.round_trip('error("boom", 0)', undo="MCP: test")
        assert obj["ok"] is False
        assert bridge.open_undo == 0, "undo ブロックが開いたまま残っている"
        assert bridge.undo_blocks == ["MCP: test"]

    def test_no_undo_block_for_read_only(self, bridge: Bridge):
        bridge.round_trip("return 1")
        assert bridge.undo_blocks == []


# ------------------------------------------------------- 実際に生成されるチャンク


class TestGeneratedChunksActuallyRun:
    """Python の ops が生成した Lua を、そのまま fake REAPER 上で実行する。"""

    def _lua_for(self, fn, *args, **kwargs) -> tuple[str, str | None]:
        fake = FakeTransport()
        fn(fake, *args, **kwargs)
        return fake.last_lua, fake.last_undo

    def test_ping(self, bridge: Bridge):
        bridge.add_track("Kick")
        lua, undo = self._lua_for(project_ops.ping)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["track_count"] == 1
        assert obj["result"]["tempo"] == 120.0
        assert obj["result"]["reaper_version"] == "7.22/win64"

    def test_project_state(self, bridge: Bridge):
        bridge.add_track("Kick", vol=1.0, pan=0.0)
        bridge.add_track("Bass Gtr", vol=0.5, pan=-0.25, mute=True)
        lua, undo = self._lua_for(project_ops.project_state)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")

        state = obj["result"]
        assert state["track_count"] == 2
        assert isinstance(state["tracks"], list)
        assert [t["name"] for t in state["tracks"]] == ["Kick", "Bass Gtr"]
        assert state["tracks"][0]["volume_db"] == pytest.approx(0.0)
        assert state["tracks"][1]["volume_db"] == pytest.approx(-6.0206, abs=1e-3)
        assert state["tracks"][1]["mute"] is True
        assert state["time_sig"] == [4, 4]
        assert state["tempo"] == pytest.approx(120.0)
        assert state["tempo_map"][0]["at"] == "1.1.0"
        assert state["tempo_map"][0]["bpm"] == pytest.approx(120.0)
        assert state["tempo_map"][0]["time_sig"] == [4, 4]
        assert state["time_selection"] == [0.0, 0.0]

    def test_project_state_with_no_tracks(self, bridge: Bridge):
        lua, undo = self._lua_for(project_ops.project_state)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["tracks"] == []  # {} ではなく [] であること

    def test_project_state_includes_fx(self, bridge: Bridge):
        rt = bridge.rt
        fx = rt.table_from([rt.table_from({"name": "VST: ReaEQ", "enabled": True})])
        bridge.fake.add_track("Gtr", rt.table_from({"fx": fx}))

        lua, undo = self._lua_for(project_ops.project_state, include_fx=True)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        listed = obj["result"]["tracks"][0]["fx"]
        assert len(listed) == 1
        # guid が無いと、同名の FX が 2 つあるときに LLM が指し分けられない。
        #取っ手は見えていて初めて取っ手になる。
        assert listed[0]["guid"].startswith("{")
        listed[0].pop("guid")
        assert listed[0] == {
            "index": 0, "name": "VST: ReaEQ", "enabled": True, "offline": False
        }

    def test_set_track_by_name(self, bridge: Bridge):
        bridge.add_track("Kick")
        bridge.add_track("Bass Gtr")

        lua, undo = self._lua_for(
            track_ops.set_track, "bass", volume="-6dB", pan="L50", mute=True
        )
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")

        result = obj["result"]
        assert result["count"] == 1
        assert result["changed"] == ["volume", "pan", "mute"]

        track = result["tracks"][0]
        assert track["index"] == 1
        assert track["name"] == "Bass Gtr"
        assert track["volume_db"] == pytest.approx(-6.0, abs=1e-6)
        assert track["pan"] == pytest.approx(-0.5)
        assert track["mute"] is True
        assert bridge.undo_blocks == ["MCP: set track (volume, pan, mute)"]

    def test_set_track_by_index(self, bridge: Bridge):
        bridge.add_track("Kick")
        lua, undo = self._lua_for(track_ops.set_track, 0, name="Kick In")
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["tracks"][0]["name"] == "Kick In"

    def test_set_track_leaves_other_attributes_alone(self, bridge: Bridge):
        bridge.add_track("Kick", vol=0.25, pan=0.75)
        lua, undo = self._lua_for(track_ops.set_track, "kick", mute=True)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        track = obj["result"]["tracks"][0]
        assert track["pan"] == pytest.approx(0.75)
        assert track["volume_db"] == pytest.approx(-12.041, abs=1e-3)

    def test_multiple_tracks_in_one_chunk(self, bridge: Bridge):
        """「ギター 2 本を下げて」が 1 往復 1 undo で済むこと。"""
        bridge.add_track("Gtr L")
        bridge.add_track("Gtr R")
        bridge.add_track("Vox")

        lua, undo = self._lua_for(track_ops.set_track, ["gtr l", "gtr r"], volume="-3dB")
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")

        result = obj["result"]
        assert result["count"] == 2
        assert [t["name"] for t in result["tracks"]] == ["Gtr L", "Gtr R"]
        assert all(t["volume_db"] == pytest.approx(-3.0, abs=1e-6) for t in result["tracks"])
        assert bridge.undo_blocks == ["MCP: set track (volume) x2"], "undo が 1 つにまとまっていない"

    def _depths(self, bridge: Bridge) -> list[int]:
        return [int(t.I_FOLDERDEPTH) for t in _tracks(bridge)]

    def test_folder_children_makes_an_existing_track_a_parent(self, bridge: Bridge):
        for name in ("Drums", "Kick", "Snare", "Bass"):
            bridge.add_track(name)
        lua, undo = self._lua_for(track_ops.set_track, "drums", folder_children=2)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["children"] == ["Kick", "Snare"]
        assert self._depths(bridge) == [1, 0, -1, 0], "Bass までフォルダに吸い込まれている"

    def test_folder_children_regroups_and_zero_unfolds(self, bridge: Bridge):
        bridge.add_track("Drums", depth=1)
        bridge.add_track("Kick")
        bridge.add_track("Snare", depth=-1)
        bridge.add_track("Hat")
        lua, undo = self._lua_for(track_ops.set_track, "drums", folder_children=3)
        assert bridge.round_trip(lua, undo)["ok"] is True
        assert self._depths(bridge) == [1, 0, 0, -1]

        lua, undo = self._lua_for(track_ops.set_track, "drums", folder_children=0)
        assert bridge.round_trip(lua, undo)["ok"] is True
        assert self._depths(bridge) == [0, 0, 0, 0]

    def test_folder_children_inside_an_outer_folder_keeps_it_closed(self, bridge: Bridge):
        bridge.add_track("Band", depth=1)
        bridge.add_track("Drums")
        bridge.add_track("Kick", depth=-1)
        bridge.add_track("Vox")
        lua, undo = self._lua_for(track_ops.set_track, "drums", folder_children=1)
        assert bridge.round_trip(lua, undo)["ok"] is True
        assert self._depths(bridge) == [1, 1, -2, 0]

    def test_folder_children_wraps_a_nested_folder_whole(self, bridge: Bridge):
        bridge.add_track("All")
        bridge.add_track("Drums", depth=1)
        bridge.add_track("Kick", depth=-1)
        bridge.add_track("Vox")
        lua, undo = self._lua_for(track_ops.set_track, "all", folder_children=2)
        assert bridge.round_trip(lua, undo)["ok"] is True
        assert self._depths(bridge) == [1, 1, -2, 0]

    def test_folder_children_refuses_to_split_a_folder_and_changes_nothing(self, bridge: Bridge):
        bridge.add_track("All")
        bridge.add_track("Drums", depth=1)
        bridge.add_track("Kick")
        bridge.add_track("Snare", depth=-1)
        lua, undo = self._lua_for(track_ops.set_track, "all", folder_children=2)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is False
        assert "途中で割れます" in obj["error"]
        assert self._depths(bridge) == [0, 1, 0, -1]

    def test_folder_children_refuses_to_leave_the_enclosing_folder(self, bridge: Bridge):
        bridge.add_track("Band", depth=1)
        bridge.add_track("Drums", depth=-1)
        bridge.add_track("Vox")
        lua, undo = self._lua_for(track_ops.set_track, "drums", folder_children=1)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is False
        assert "はみ出します" in obj["error"]
        assert self._depths(bridge) == [1, -1, 0]

    def test_folder_children_beyond_the_end_is_refused(self, bridge: Bridge):
        bridge.add_track("Drums")
        bridge.add_track("Kick")
        lua, undo = self._lua_for(track_ops.set_track, "drums", folder_children=3)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is False
        assert "1 本しかありません" in obj["error"]

    def test_folder_children_takes_one_track_only(self, bridge: Bridge):
        with pytest.raises(ValueError):
            track_ops.set_track(None, ["a", "b"], folder_children=1)

    def test_same_track_listed_twice_is_applied_once(self, bridge: Bridge):
        bridge.add_track("Kick")
        lua, undo = self._lua_for(track_ops.set_track, ["kick", 0], volume="-3dB")
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["count"] == 1

    def test_relative_volume_reads_before_writing(self, bridge: Bridge):
        """相対指定は read→modify→write を 1 チャンクに閉じる。"""
        bridge.add_track("Bass", vol=0.5)  # = -6.02dB
        lua, undo = self._lua_for(
            track_ops.set_track, "bass", volume="-6dB", relative=True
        )
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["tracks"][0]["volume_db"] == pytest.approx(-12.02, abs=1e-2)

    def test_relative_pan_is_clamped(self, bridge: Bridge):
        bridge.add_track("Bass", pan=0.8)
        lua, undo = self._lua_for(track_ops.set_track, "bass", pan=0.5, relative=True)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["tracks"][0]["pan"] == pytest.approx(1.0)

    def test_ambiguous_name_fails_with_candidates(self, bridge: Bridge):
        bridge.add_track("Gtr L")
        bridge.add_track("Gtr R")
        lua, undo = self._lua_for(track_ops.set_track, "gtr", mute=True)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is False
        assert "ambiguous" in obj["error"]
        assert "0:Gtr L" in obj["error"] and "1:Gtr R" in obj["error"]

    def test_identical_names_hand_out_guids(self, bridge: Bridge):
        """同名では「もっと具体的な名前」が存在しない。取っ手を出さないと LLM が詰む。

        出すのは index ではなく guid。index はこの後の 1 回の挿入でずれるうえ、
        ずれても別のトラックに当たって**成功してしまう**。
        """
        bridge.add_track("Drum Bus")  # 既存プロジェクトに同名が 2 本ある場合
        bridge.add_track("Drum Bus")

        lua, undo = self._lua_for(track_ops.set_track, "drum bus", volume="-6dB")
        obj = bridge.round_trip(lua, undo)

        assert obj["ok"] is False
        assert "guid で指定してください" in obj["error"]
        # index=guid の対で出すので、そのままどちらかを選んで呼び直せる
        for i in (0, 1):
            guid = bridge.eval(f"track_summary(_R.GetTrack(0, {i}), {i})")["guid"]
            assert f"{i}={guid}" in obj["error"]

    def test_guid_is_returned_with_every_track(self, bridge: Bridge):
        """名前も index も当てにならない場面のための取っ手。"""
        bridge.add_track("Kick")
        lua, undo = self._lua_for(track_ops.set_track, "kick", mute=True)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")

        guid = obj["result"]["tracks"][0]["guid"]
        assert guid.startswith("{") and guid.endswith("}")

    def test_guid_resolves_a_track(self, bridge: Bridge):
        bridge.add_track("Kick")
        bridge.add_track("Snare")
        state = bridge.eval("track_summary(_R.GetTrack(0, 1), 1)")

        lua, undo = self._lua_for(track_ops.set_track, state["guid"], volume="-6dB")
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["tracks"][0]["name"] == "Snare"

    def test_guid_survives_renaming_and_reordering(self, bridge: Bridge):
        """名前が変わっても index がずれても同じトラックを指し続けること。"""
        bridge.add_track("Snare")
        guid = bridge.eval("track_summary(_R.GetTrack(0, 0), 0)")["guid"]

        # 先頭に 1 本挿し込んで index をずらし、名前も変える
        lua, undo = self._lua_for(track_ops.add_track, "Kick", at=0)
        bridge.round_trip(lua, undo)
        lua, undo = self._lua_for(track_ops.set_track, guid, name="スネア")
        bridge.round_trip(lua, undo)

        lua, undo = self._lua_for(track_ops.set_track, guid, volume="-6dB")
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["tracks"][0]["name"] == "スネア"
        assert obj["result"]["tracks"][0]["index"] == 1, "index は動いている"

    def test_guid_picks_one_of_two_identically_named_tracks(self, bridge: Bridge):
        """同名 2 本を index なしで指し分けられること（index はずれるが GUID はずれない）。"""
        bridge.add_track("Dup")
        bridge.add_track("Dup")
        second = bridge.eval("track_summary(_R.GetTrack(0, 1), 1)")["guid"]

        lua, undo = self._lua_for(track_ops.set_track, second, volume="-6dB")
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["tracks"][0]["index"] == 1

    def test_stale_guid_fails_loudly(self, bridge: Bridge):
        """index と違い、古い GUID が**別のトラックに当たることはない**。"""
        bridge.add_track("Kick")
        lua, undo = self._lua_for(
            track_ops.set_track, "{DEADBEEF-0000-0000-0000-000000000000}", mute=True
        )
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is False
        assert "のトラックはありません" in obj["error"]

    def test_a_braced_name_that_is_not_a_guid_stays_a_name(self, bridge: Bridge):
        """{...} でも中身が 16 進でなければ名前として扱う。

        逆に**本物の GUID そのものの名前**を付けたトラックは名前では指せない。
        現実的でないケースなので、形で判別する単純さを取る。
        """
        bridge.add_track("{NOT-A-GUID}")  # 16 進以外を含むので GUID の形ではない
        lua, undo = self._lua_for(track_ops.set_track, "{NOT-A-GUID}", mute=True)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["tracks"][0]["name"] == "{NOT-A-GUID}"

    def test_exact_match_wins_over_partial(self, bridge: Bridge):
        bridge.add_track("Bass")
        bridge.add_track("Bass Sub")
        lua, undo = self._lua_for(track_ops.set_track, "bass", mute=True)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["tracks"][0]["index"] == 0

    def test_unknown_name_fails_cleanly(self, bridge: Bridge):
        bridge.add_track("Kick")
        lua, undo = self._lua_for(track_ops.set_track, "vocals", mute=True)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is False
        assert "no track matching 'vocals'" in obj["error"]

    def test_index_out_of_range_fails_cleanly(self, bridge: Bridge):
        bridge.add_track("Kick")
        lua, undo = self._lua_for(track_ops.set_track, 5, mute=True)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is False
        assert "out of range" in obj["error"]

    def test_hostile_track_name_is_not_executed(self, bridge: Bridge):
        """トラック名として渡した Lua コードが実行されないこと。"""
        bridge.add_track("Kick")
        hostile = '"); reaper.Main_OnCommand(40004, 0); ("'

        lua, undo = self._lua_for(track_ops.set_track, 0, name=hostile)
        obj = bridge.round_trip(lua, undo)

        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["tracks"][0]["name"] == hostile  # 名前として保存されただけ
        console = bridge.fake.state.console
        executed = [console[i] for i in range(1, len(console) + 1)]
        assert not any("Main_OnCommand" in line for line in executed), "コードが実行された"

    def test_unicode_track_name_resolves(self, bridge: Bridge):
        bridge.add_track("ベース")
        lua, undo = self._lua_for(track_ops.set_track, "ベース", volume="-3dB")
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["tracks"][0]["name"] == "ベース"
        assert obj["result"]["tracks"][0]["volume_db"] == pytest.approx(-3.0, abs=1e-6)


def test_bridge_version_matches_the_declared_expectation(bridge: Bridge):
    """bridge.lua の版は **パッケージの版とは別に動く**。

    ここで縛るのは「同梱の bridge.lua」と「パッケージが前提にしている版」の一致。
    パッケージの版に縛ると、Python だけの修正でも bridge.lua を書き換える羽目になり、
    `doctor` が不要な再インストールを促してしまう。
    """
    import reaper_mcp

    assert bridge.mod.version == reaper_mcp.BRIDGE_VERSION


class TestRelaunch:
    """アクションのブリッジを再実行するとタスクコントロールのダイアログで止まった。

    アクションとして動いているときだけ set_action_options(1)（再実行で自分を終える）を立てる。
    """

    def _install(self, bridge: Bridge) -> list:
        calls: list = []
        bridge.fake.reaper["set_action_options"] = lambda flag: calls.append(int(flag))
        return calls

    @pytest.mark.parametrize(
        "script",
        [
            r"C:\Users\me\AppData\Roaming\REAPER\Scripts\reaper_mcp_bridge.lua",
            "/home/me/.config/REAPER/Scripts/reaper_mcp_bridge.lua",
            "C:/REAPER/Scripts/Reaper_MCP_Bridge.lua",
        ],
    )
    def test_action_run_sets_relaunch_to_stop(self, bridge: Bridge, script: str):
        calls = self._install(bridge)
        assert bridge.mod.set_relaunch_stops(script) is True
        assert calls == [1]

    def test_startup_dofile_is_left_alone(self, bridge: Bridge):
        """__startup.lua から dofile したときの主は __startup.lua。他人のスクリプトの設定は変えない。"""
        calls = self._install(bridge)
        assert bridge.mod.set_relaunch_stops("C:/REAPER/Scripts/__startup.lua") is False
        assert bridge.mod.set_relaunch_stops("") is False
        assert calls == []

    def test_old_reaper_without_the_api(self, bridge: Bridge):
        bridge.fake.reaper["set_action_options"] = None
        assert bridge.mod.set_relaunch_stops("C:/REAPER/Scripts/reaper_mcp_bridge.lua") is False


class TestDirectoryScanning:
    """REAPER の EnumerateFiles はディレクトリ一覧をキャッシュする。

    fileindex = -1 で明示的に破棄しないと、後から書かれたリクエストに気づけない。
    これを踏むとレイテンシが跳ね上がる（実機計測で ~530ms を観測した）。
    """

    def _names(self, bridge: Bridge) -> list[str]:
        got = bridge.mod.pending_requests()
        return sorted(got[i] for i in range(1, len(got) + 1))

    def test_sees_files_written_after_first_scan(self, bridge: Bridge):
        (bridge.req_dir / "a.req").write_text("x", encoding="utf-8")
        assert self._names(bridge) == ["a.req"]

        # 1 度スキャンした後に増えたファイルも見えること
        (bridge.req_dir / "b.req").write_text("x", encoding="utf-8")
        assert self._names(bridge) == ["a.req", "b.req"]

    def test_sees_files_removed_after_first_scan(self, bridge: Bridge):
        (bridge.req_dir / "a.req").write_text("x", encoding="utf-8")
        (bridge.req_dir / "b.req").write_text("x", encoding="utf-8")
        assert self._names(bridge) == ["a.req", "b.req"]

        (bridge.req_dir / "a.req").unlink()
        assert self._names(bridge) == ["b.req"]

    def test_ignores_non_req_files(self, bridge: Bridge):
        (bridge.req_dir / "a.req").write_text("x", encoding="utf-8")
        (bridge.req_dir / "a.req.part").write_text("x", encoding="utf-8")
        assert self._names(bridge) == ["a.req"]


class TestTrackLifecycle:
    """add_track / delete_track / route を fake REAPER 上で実行する。"""

    def _lua_for(self, op, *args, **kwargs) -> tuple[str, str | None]:
        fake = FakeTransport()
        op(fake, *args, **kwargs)
        return fake.last_lua, fake.last_undo

    def test_add_tracks_with_numbered_names(self, bridge: Bridge):
        lua, undo = self._lua_for(track_ops.add_track, "Drum", count=3)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")

        result = obj["result"]
        assert result["count"] == 3
        assert [t["name"] for t in result["tracks"]] == ["Drum 1", "Drum 2", "Drum 3"]
        assert [t["index"] for t in result["tracks"]] == [0, 1, 2]
        assert bridge.undo_blocks == ["MCP: add 3 tracks"]

    def test_add_track_at_position_shifts_the_rest(self, bridge: Bridge):
        bridge.add_track("Kick")
        bridge.add_track("Vox")
        lua, undo = self._lua_for(track_ops.add_track, "Snare", at=1)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["tracks"][0]["index"] == 1

        names = [t.name for t in _tracks(bridge)]
        assert names == ["Kick", "Snare", "Vox"]

    def test_add_track_beyond_the_end_lands_at_the_end(self, bridge: Bridge):
        bridge.add_track("Kick")
        lua, undo = self._lua_for(track_ops.add_track, "Late", at=99)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["tracks"][0]["index"] == 1

    def test_folder_wraps_the_new_tracks(self, bridge: Bridge):
        lua, undo = self._lua_for(track_ops.add_track, ["Kick", "Snare", "Hat"], folder=True)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        depths = [t["folder_depth"] for t in obj["result"]["tracks"]]
        assert depths == [1, 0, -1], "フォルダの開閉が対になっていない"

    def test_duplicate_name_is_refused_and_hands_back_the_existing_track(self, bridge: Bridge):
        """同名を作らせない。

        このとき LLM が欲しいのは 2 本目ではなく既にある 1 本なので、
        エラーに index と guid を入れて往復を増やさずに済ませる。
        """
        bridge.add_track("Drum Bus")
        guid = bridge.eval("track_summary(_R.GetTrack(0, 0), 0)")["guid"]

        lua, undo = self._lua_for(track_ops.add_track, "Drum Bus")
        obj = bridge.round_trip(lua, undo)

        assert obj["ok"] is False
        assert "既にあります (index 0" in obj["error"]
        assert guid in obj["error"], "既存トラックの guid を返していない"
        assert len(_tracks(bridge)) == 1, "失敗したのにトラックが増えている"

    def test_duplicate_name_is_case_insensitive(self, bridge: Bridge):
        """解決が大小無視なので、判定も揃えないと ambiguous で詰む。"""
        bridge.add_track("Drum Bus")
        lua, undo = self._lua_for(track_ops.add_track, "drum bus")
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is False
        assert "既にあります" in obj["error"]

    def test_nothing_is_created_when_one_name_of_a_batch_collides(self, bridge: Bridge):
        """3 本中 1 本が衝突したら 0 本。中途半端に作ると後始末が LLM に回る。"""
        bridge.add_track("Snare")

        lua, undo = self._lua_for(track_ops.add_track, ["Kick", "Snare", "Hat"])
        obj = bridge.round_trip(lua, undo)

        assert obj["ok"] is False
        assert [t.name for t in _tracks(bridge)] == ["Snare"]

    def test_duplicate_names_inside_one_call_are_refused(self):
        """既存との衝突は Lua 側、呼び出し内の重複は Python 側で弾く。"""
        with pytest.raises(ValueError, match="2 本作ろうとしています"):
            track_ops.add_track(FakeTransport(), ["Bus", "bus"])

    def test_unnamed_tracks_do_not_collide(self, bridge: Bridge):
        """名前なしは何本でも作れる（空文字は名前で指す対象にならない）。"""
        lua, undo = self._lua_for(track_ops.add_track, count=3)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["count"] == 3

    def test_delete_multiple_tracks_in_one_undo(self, bridge: Bridge):
        for name in ("Kick", "Snare", "Vox"):
            bridge.add_track(name)

        lua, undo = self._lua_for(track_ops.delete_track, ["kick", "vox"])
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")

        result = obj["result"]
        assert [t["name"] for t in result["deleted"]] == ["Kick", "Vox"]
        assert result["track_count"] == 1
        assert [t.name for t in _tracks(bridge)] == ["Snare"]
        assert bridge.undo_blocks == ["MCP: delete 2 tracks"]

    def test_delete_reports_what_was_there_before_removal(self, bridge: Bridge):
        """消した後では読めない。記録は削除前に取っていること。"""
        bridge.add_track("Kick", vol=0.5)
        lua, undo = self._lua_for(track_ops.delete_track, "kick")
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["deleted"][0]["volume_db"] == pytest.approx(-6.02, abs=1e-2)

    def test_route_creates_one_send(self, bridge: Bridge):
        bridge.add_track("Kick")
        bridge.add_track("Drum Bus")

        lua, undo = self._lua_for(track_ops.route, "kick", "drum bus", volume="-3dB")
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")

        send = obj["result"]["sends"][0]
        assert send["created"] is True
        assert send["dest"] == "Drum Bus"
        assert send["dest_index"] == 1
        assert send["volume_db"] == pytest.approx(-3.0, abs=1e-6)
        assert send["mode"] == "post-fader"
        assert bridge.undo_blocks == ["MCP: send (volume)"]

    def test_route_twice_does_not_duplicate(self, bridge: Bridge):
        """CreateTrackSend は重複を許す。既存を探してから作ること。"""
        bridge.add_track("Kick")
        bridge.add_track("Drum Bus")

        lua, undo = self._lua_for(track_ops.route, "kick", "drum bus", volume="-3dB")
        bridge.round_trip(lua, undo)

        lua, undo = self._lua_for(track_ops.route, "kick", "drum bus", volume="-6dB")
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")

        send = obj["result"]["sends"][0]
        assert send["created"] is False, "2 回目で send を作り直している"
        assert send["volume_db"] == pytest.approx(-6.0, abs=1e-6)

        kick = _tracks(bridge)[0]
        assert len(_sends(bridge, kick)) == 1, "send が重複している"

    def test_route_many_sources_to_one_bus(self, bridge: Bridge):
        for name in ("Kick", "Snare", "Hat"):
            bridge.add_track(name)
        bridge.add_track("Drum Bus")

        lua, undo = self._lua_for(
            track_ops.route, ["kick", "snare", "hat"], "drum bus", mode="pre-fx"
        )
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["count"] == 3
        assert all(s["mode"] == "pre-fx" for s in obj["result"]["sends"])
        assert bridge.undo_blocks == ["MCP: send (mode) x3"]

    def test_route_midi_only_cuts_audio(self, bridge: Bridge):
        bridge.add_track("Keys")
        bridge.add_track("Synth")
        lua, undo = self._lua_for(track_ops.route, "keys", "synth", midi_only=True)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["sends"][0]["midi_only"] is True

    def test_route_remove(self, bridge: Bridge):
        bridge.add_track("Kick")
        bridge.add_track("Drum Bus")
        lua, undo = self._lua_for(track_ops.route, "kick", "drum bus")
        bridge.round_trip(lua, undo)

        lua, undo = self._lua_for(track_ops.route, "kick", "drum bus", remove=True)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert len(_sends(bridge, _tracks(bridge)[0])) == 0

    def test_removing_a_missing_send_says_so(self, bridge: Bridge):
        bridge.add_track("Kick")
        bridge.add_track("Drum Bus")
        lua, undo = self._lua_for(track_ops.route, "kick", "drum bus", remove=True)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is False
        assert "センドはありません" in obj["error"]
        assert "Kick" in obj["error"] and "Drum Bus" in obj["error"]

    def test_routing_a_track_to_itself_is_refused(self, bridge: Bridge):
        bridge.add_track("Kick")
        lua, undo = self._lua_for(track_ops.route, "kick", "kick")
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is False
        assert "自分自身" in obj["error"]

    def test_deleting_a_track_drops_sends_pointing_at_it(self, bridge: Bridge):
        bridge.add_track("Kick")
        bridge.add_track("Drum Bus")
        lua, undo = self._lua_for(track_ops.route, "kick", "drum bus")
        bridge.round_trip(lua, undo)

        lua, undo = self._lua_for(track_ops.delete_track, "drum bus")
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        assert len(_sends(bridge, _tracks(bridge)[0])) == 0

    # ---- サイドチェイン

    def _sidechain(self, bridge: Bridge, *args, **kwargs) -> dict:
        lua, undo = self._lua_for(track_ops.route, *args, **kwargs)
        obj = bridge.round_trip(lua, undo)
        assert obj["ok"] is True, obj.get("error")
        result = obj["result"]
        sc = result.get("sidechain")
        if isinstance(sc, dict):
            hint = track_ops.sidechain_hint(sc)
            if hint:
                sc["hint"] = hint
        return result

    def _add_fx(self, bridge: Bridge, track_index: int, name: str) -> None:
        bridge.eval(f'_R.TrackFX_AddByName(_R.GetTrack(0, {track_index}), "{name}", false, -1)')

    def test_sidechain_goes_to_3_4_and_widens_the_dest(self, bridge: Bridge):
        """送り先が 2ch のまま 3/4ch に送っても届かない。増やすのはこちら。"""
        bridge.add_track("Kick")
        bridge.add_track("Bass")
        result = self._sidechain(bridge, "kick", "bass", sidechain=True)

        send = result["sends"][0]
        assert send["dest_channels"] == "3/4"
        assert send["mode"] == "post-fx", "新しいサイドチェインはプリフェーダー"
        assert result["sidechain"]["nchan"] == [2, 4]
        assert _sends(bridge, _tracks(bridge)[0])[0].I_DSTCHAN == 2
        assert _tracks(bridge)[1].I_NCHAN == 4

    def test_sidechain_without_a_compressor_is_not_effective(self, bridge: Bridge):
        """先にセンドを張って後からコンプを挿すのは普通の手順。エラーにはしない。"""
        bridge.add_track("Kick")
        bridge.add_track("Bass")
        sc = self._sidechain(bridge, "kick", "bass", sidechain=True)["sidechain"]
        assert sc["listeners"] == []
        assert sc["effective"] is False
        assert "まだありません" in sc["hint"]

    def test_reacomp_with_main_detector_is_reported_not_switched(self, bridge: Bridge):
        """検出入力を勝手に切り替えない。直し方は hint に set_fx の形で書く。"""
        bridge.add_track("Kick")
        bridge.add_track("Bass")
        self._add_fx(bridge, 1, "ReaComp")
        sc = self._sidechain(bridge, "kick", "bass", sidechain=True)["sidechain"]

        assert sc["listeners"] == [{"fx": "VST: ReaComp (Cockos)", "index": 0, "detector": "main"}]
        assert sc["effective"] is False
        assert '"SignIn": 2' in sc["hint"]
        signin = bridge.eval("_R.TrackFX_GetParamNormalized(_R.GetTrack(0, 1), 0, 5)")
        assert signin == 0.0, "検出入力を書き換えている"

    def test_reacomp_with_aux_detector_is_effective(self, bridge: Bridge):
        bridge.add_track("Kick")
        bridge.add_track("Bass")
        self._add_fx(bridge, 1, "ReaComp")
        bridge.eval("_R.TrackFX_SetParam(_R.GetTrack(0, 1), 0, 5, 2 / 1084)")
        sc = self._sidechain(bridge, "kick", "bass", sidechain="3/4")["sidechain"]
        assert sc["listeners"][0]["detector"] == "aux"
        assert sc["effective"] is True
        assert "hint" not in sc

    def test_reacomp_does_not_hear_5_6_through_its_default_pins(self, bridge: Bridge):
        """5/6ch に送っても、ピン 3/4 が 3/4ch のままなら届かない（実測）。"""
        bridge.add_track("Kick")
        bridge.add_track("Bass")
        self._add_fx(bridge, 1, "ReaComp")
        result = self._sidechain(bridge, "kick", "bass", sidechain="5/6")
        assert result["sends"][0]["dest_channels"] == "5/6"
        assert result["sidechain"]["nchan"] == [2, 6]
        assert result["sidechain"]["listeners"] == []

    def test_plugin_without_detector_param_is_judged_by_pins(self, bridge: Bridge):
        bridge.add_track("Kick")
        bridge.add_track("Bass")
        self._add_fx(bridge, 1, "Pro-Q 3")
        sc = self._sidechain(bridge, "kick", "bass", sidechain=True)["sidechain"]
        assert sc["listeners"][0]["detector"] == "pins"
        assert sc["effective"] is True

    def test_two_pin_plugin_is_not_a_listener(self, bridge: Bridge):
        """ReaEQ のような 2 ピンのプラグインはサイドチェインを受けない。"""
        bridge.add_track("Kick")
        bridge.add_track("Bass")
        self._add_fx(bridge, 1, "ReaEQ")
        sc = self._sidechain(bridge, "kick", "bass", sidechain=True)["sidechain"]
        assert sc["listeners"] == []

    def test_existing_send_keeps_its_mode_and_nchan_is_not_shrunk(self, bridge: Bridge):
        bridge.add_track("Kick")
        bridge.add_track("Bass", nchan=8)
        self._sidechain(bridge, "kick", "bass", mode="post-fader")
        result = self._sidechain(bridge, "kick", "bass", sidechain=True)
        assert result["sends"][0]["mode"] == "post-fader", "既存センドの mode を変えている"
        assert "nchan" not in result["sidechain"]
        assert _tracks(bridge)[1].I_NCHAN == 8

    def test_sidechain_false_returns_to_1_2(self, bridge: Bridge):
        bridge.add_track("Kick")
        bridge.add_track("Bass")
        self._sidechain(bridge, "kick", "bass", sidechain=True)
        result = self._sidechain(bridge, "kick", "bass", sidechain=False)
        assert result["sends"][0]["dest_channels"] == "1/2"
        assert "sidechain" not in result

    def test_sidechain_turns_a_midi_only_send_back_into_audio(self, bridge: Bridge):
        bridge.add_track("Kick")
        bridge.add_track("Bass")
        self._sidechain(bridge, "kick", "bass", midi_only=True)
        result = self._sidechain(bridge, "kick", "bass", sidechain=True)
        assert result["sends"][0]["midi_only"] is False

    def test_sidechain_with_midi_only_is_refused(self):
        with pytest.raises(ValueError, match="同時に指定できません"):
            track_ops.route(FakeTransport(), "kick", "bass", sidechain=True, midi_only=True)

    def test_sidechain_with_remove_is_refused(self):
        with pytest.raises(ValueError, match="同時に指定できません"):
            track_ops.route(FakeTransport(), "kick", "bass", sidechain=True, remove=True)

    @pytest.mark.parametrize(
        ("value", "pos"), [(True, 2), (False, 0), ("3/4", 2), ("5/6", 4), (" 1 / 2 ", 0)]
    )
    def test_parse_sidechain(self, value, pos):
        assert track_ops.parse_sidechain(value) == pos

    @pytest.mark.parametrize("value", ["4/5", "3", "3/5", "129/130", 2, "aux"])
    def test_parse_sidechain_rejects(self, value):
        with pytest.raises(ValueError, match="sidechain を解釈できません"):
            track_ops.parse_sidechain(value)


# ----------------------------------------------------------------- 時間

#: 既定のテンポマップ（120bpm 4/4）での秒数。1 QN = 0.5s、1 小節 = 2.0s。
BAR = 2.0


class TestTimeResolution:
    """Lua の `to_time` / `to_len` が spec を秒に直せるか。

    **最も踏みやすい地雷がここ。** 小節は画面表示が 1 始まりで API が 0 始まりなので、
    1 つ間違えると以降の MIDI が全部 1 小節ずれる。
    """

    @pytest.mark.parametrize(
        "spec,seconds",
        [
            ({"kind": "sec", "value": 12.5}, 12.5),
            ({"kind": "bar", "value": 1}, 0.0),  # 先頭。ここが 2.0 になったら 0/1 の取り違え
            ({"kind": "bar", "value": 2}, BAR),
            ({"kind": "bar", "value": 5}, 4 * BAR),
            ({"kind": "mbt", "bar": 1, "beat": 1, "ticks": 0}, 0.0),
            ({"kind": "mbt", "bar": 1, "beat": 2, "ticks": 0}, 0.5),
            ({"kind": "mbt", "bar": 1, "beat": 1, "ticks": 480}, 0.25),
            ({"kind": "mbt", "bar": 2, "beat": 3, "ticks": 0}, BAR + 1.0),
            ({"kind": "mbt", "bar": 5, "beat": 1, "ticks": 0}, 4 * BAR),
        ],
    )
    def test_to_time(self, bridge: Bridge, spec, seconds):
        assert bridge.eval(f"to_time({_lua_table(spec)})") == pytest.approx(seconds)

    def test_bar_1_and_bar_2_are_one_bar_apart(self, bridge: Bridge):
        """境界値。必ず置くテスト。"""
        first = bridge.eval('to_time({kind = "bar", value = 1})')
        second = bridge.eval('to_time({kind = "bar", value = 2})')
        assert first == pytest.approx(0.0)
        assert second - first == pytest.approx(BAR)

    @pytest.mark.parametrize(
        "spec,seconds",
        [
            ({"kind": "sec", "value": 3.0}, 3.0),
            ({"kind": "bars", "value": 1}, BAR),
            ({"kind": "bars", "value": 8}, 8 * BAR),
            ({"kind": "bars", "value": 0.5}, BAR / 2),
            ({"kind": "note", "num": 1, "den": 4, "mult": 1.0}, 0.5),
            ({"kind": "note", "num": 1, "den": 1, "mult": 1.0}, 2.0),
            ({"kind": "note", "num": 1, "den": 8, "mult": 1.5}, 0.375),  # 付点 8 分
            ({"kind": "note", "num": 1, "den": 4, "mult": 2 / 3}, 1 / 3),  # 4 分 3 連
            ({"kind": "beats", "value": 2}, 1.0),
        ],
    )
    def test_to_len(self, bridge: Bridge, spec, seconds):
        assert bridge.eval(f"to_len({_lua_table(spec)}, 0.0)") == pytest.approx(seconds)

    def test_length_depends_on_where_you_measure_from(self, bridge: Bridge):
        """同じ "1 bar" でもテンポが変われば秒数が変わる。

        だから長さの解決は Python ではなく Lua でやる。
        """
        bridge.set_tempo_map(
            [
                {"measure": 0, "bpm": 120.0, "num": 4, "den": 4},
                {"measure": 2, "bpm": 60.0, "num": 4, "den": 4},
            ]
        )
        spec = _lua_table({"kind": "bars", "value": 1})
        assert bridge.eval(f"to_len({spec}, 0.0)") == pytest.approx(2.0)
        assert bridge.eval(f"to_len({spec}, 4.0)") == pytest.approx(4.0)

    def test_tempo_change_moves_later_bars(self, bridge: Bridge):
        bridge.set_tempo_map(
            [
                {"measure": 0, "bpm": 120.0, "num": 4, "den": 4},
                {"measure": 2, "bpm": 60.0, "num": 4, "den": 4},
            ]
        )
        # 120bpm で 2 小節（4 秒）→ 以降は 1 小節 4 秒
        assert bridge.eval('to_time({kind = "bar", value = 3})') == pytest.approx(4.0)
        assert bridge.eval('to_time({kind = "bar", value = 4})') == pytest.approx(8.0)

    class TestCompoundMeter:
        """6/8 の実測値（REAPER 7.62）をそのまま期待値にする。

        `TimeMap2_beatsToTime` の「拍」は QN ではなく **拍子の分母の単位**。
        ここを QU と取り違えると x/8 拍子の曲が全部ずれる。
        """

        @pytest.fixture
        def six_eight(self, bridge: Bridge) -> Bridge:
            bridge.set_tempo_map([{"measure": 0, "bpm": 120.0, "num": 6, "den": 8}])
            return bridge

        def test_bar_is_three_quarter_notes(self, six_eight: Bridge):
            """6/8 の 1 小節 = 3 QN = 1.5 秒（120bpm）。実機で測った値。"""
            assert six_eight.eval('to_time({kind = "bar", value = 2})') == pytest.approx(1.5)

        def test_one_beat_is_an_eighth_not_a_quarter(self, six_eight: Bridge):
            """実機で 0.25 秒（8 分音符）だった。QN なら 0.5 秒になってしまう。"""
            spec = {"kind": "mbt", "bar": 1, "beat": 2, "ticks": 0}
            assert six_eight.eval(f"to_time({_lua_table(spec)})") == pytest.approx(0.25)

        def test_beats_duration_follows_the_denominator(self, six_eight: Bridge):
            spec = _lua_table({"kind": "beats", "value": 1})
            assert six_eight.eval(f"to_len({spec}, 0.0)") == pytest.approx(0.25)

        def test_a_quarter_note_is_still_a_quarter_note(self, six_eight: Bridge):
            """音価は拍子に左右されない。"1/4" は 6/8 でも 1 QN。"""
            spec = _lua_table({"kind": "note", "num": 1, "den": 4, "mult": 1.0})
            assert six_eight.eval(f"to_len({spec}, 0.0)") == pytest.approx(0.5)


class TestTimeToMbt:
    """秒 → "5.1.0"。write と read で表記が揃うことの土台。"""

    @pytest.mark.parametrize(
        "seconds,mbt",
        [
            (0.0, "1.1.0"),
            (0.5, "1.2.0"),
            (0.25, "1.1.480"),
            (BAR, "2.1.0"),
            (4 * BAR, "5.1.0"),
        ],
    )
    def test_round_numbers(self, bridge: Bridge, seconds, mbt):
        assert bridge.eval(f"time_to_mbt({seconds})") == mbt

    def test_bar_line_is_not_reported_as_the_previous_bar(self, bridge: Bridge):
        """小節線上の「小節内の拍」は厳密に 0 にならない（実機 1e-11）。

        丸めを間違えると 2 小節目の頭が "1.5.0" のような存在しない拍になる。
        """
        for bar in range(1, 6):
            seconds = bridge.eval(f'to_time({{kind = "bar", value = {bar}}})')
            assert bridge.eval(f"time_to_mbt({seconds!r})") == f"{bar}.1.0"


def _lua_table(spec: dict) -> str:
    from reaper_mcp.core.luagen import lua_literal

    return lua_literal(spec)


# --------------------------------------------------------- トランスポート


class TestTransport:
    def _run(self, bridge: Bridge, **kwargs):
        fake = FakeTransport()
        time_ops.transport(fake, **kwargs)
        obj = bridge.round_trip(fake.last_lua, fake.last_undo)
        assert obj["ok"] is True, obj.get("error")
        return obj["result"], fake.last_undo

    def test_loop_a_bar_range_and_play_in_one_call(self, bridge: Bridge):
        """「5 小節目から 9 小節目をループ再生」が 1 往復で通る。"""
        result, _ = self._run(
            bridge, action="play", time_selection=["bar 5", "bar 9"], loop=True
        )
        assert result["time_selection"] == [pytest.approx(8.0), pytest.approx(16.0)]
        assert result["time_selection_mbt"] == ["5.1.0", "9.1.0"]
        assert result["loop"] is True
        assert result["state"] == "playing"

    def test_play_starts_at_the_selection_when_no_position_given(self, bridge: Bridge):
        result, _ = self._run(bridge, action="play", time_selection=["bar 5", "bar 9"])
        assert result["cursor"] == pytest.approx(8.0)
        assert result["cursor_mbt"] == "5.1.0"

    def test_explicit_position_wins_over_the_selection(self, bridge: Bridge):
        result, _ = self._run(
            bridge, action="play", position="bar 2", time_selection=["bar 5", "bar 9"]
        )
        assert result["cursor"] == pytest.approx(BAR)

    def test_reversed_range_is_swapped(self, bridge: Bridge):
        result, _ = self._run(bridge, time_selection=["bar 9", "bar 5"])
        assert result["time_selection"] == [pytest.approx(8.0), pytest.approx(16.0)]

    def test_cursor_only_move_does_not_start_playback(self, bridge: Bridge):
        result, _ = self._run(bridge, position="2:30")
        assert result["cursor"] == pytest.approx(150.0)
        assert result["state"] == "stopped"

    @pytest.mark.parametrize(
        "action,state",
        [("play", "playing"), ("stop", "stopped"), ("record", "recording")],
    )
    def test_actions(self, bridge: Bridge, action, state):
        result, _ = self._run(bridge, action=action)
        assert result["state"] == state

    def test_recording_reports_both_flags(self, bridge: Bridge):
        result, _ = self._run(bridge, action="record")
        assert result["recording"] is True and result["playing"] is True

    def test_loop_can_be_turned_off(self, bridge: Bridge):
        self._run(bridge, loop=True)
        result, _ = self._run(bridge, loop=False)
        assert result["loop"] is False

    def test_only_the_time_selection_creates_an_undo_point(self, bridge: Bridge):
        """再生やカーソル移動で undo 履歴を汚さない。"""
        self._run(bridge, action="play", position="bar 2", loop=True)
        assert bridge.undo_blocks == []

        self._run(bridge, time_selection=["bar 1", "bar 2"])
        assert bridge.undo_blocks == ["MCP: set time selection"]

    def test_nothing_specified_is_refused(self):
        with pytest.raises(ValueError, match="何も指定されていません"):
            time_ops.transport(FakeTransport())

    def test_unknown_action_lists_the_valid_ones(self):
        with pytest.raises(ValueError, match="play"):
            time_ops.transport(FakeTransport(), action="rewind")

    def test_time_selection_needs_two_elements(self):
        with pytest.raises(ValueError, match="2 要素"):
            time_ops.transport(FakeTransport(), time_selection=["bar 5"])


# ------------------------------------------------------------- テンポ／拍子


class TestSetTempo:
    def _run(self, bridge: Bridge, **kwargs):
        fake = FakeTransport()
        time_ops.set_tempo(fake, **kwargs)
        obj = bridge.round_trip(fake.last_lua, fake.last_undo)
        assert obj["ok"] is True, obj.get("error")
        return obj["result"], fake.last_undo

    def test_set_bpm_at_the_start(self, bridge: Bridge):
        result, undo = self._run(bridge, bpm=140)
        assert result["tempo"] == pytest.approx(140.0)
        assert result["time_sig"] == [4, 4]
        assert result["changed"]["at"] == "1.1.0"
        assert result["changed"]["bpm"] == pytest.approx(140.0)
        assert undo == "MCP: set tempo 140"
        assert bridge.undo_blocks == ["MCP: set tempo 140"]

    def test_set_time_sig(self, bridge: Bridge):
        result, undo = self._run(bridge, time_sig="3/4")
        assert result["time_sig"] == [3, 4]
        assert result["tempo"] == pytest.approx(120.0)
        assert undo == "MCP: set tempo 3/4"

    def test_bpm_and_time_sig_in_one_call(self, bridge: Bridge):
        result, undo = self._run(bridge, bpm=90, time_sig=[6, 8])
        assert result["tempo"] == pytest.approx(90.0)
        assert result["time_sig"] == [6, 8]
        assert undo == "MCP: set tempo 90, 6/8"
        # 6/8・90bpm の 1 小節 = 3 QN * (60/90) = 2 秒
        assert bridge.eval('to_time({kind = "bar", value = 2})') == pytest.approx(2.0)

    def test_marker_at_a_later_bar(self, bridge: Bridge):
        result, undo = self._run(bridge, bpm=60, at="bar 3")
        assert result["tempo"] == pytest.approx(120.0), "先頭は変えない"
        assert len(result["tempo_map"]) == 2
        later = result["tempo_map"][1]
        assert later["at"] == "3.1.0"
        assert later["bpm"] == pytest.approx(60.0)
        assert "time_sig" not in later, "拍子を指定しなければテンポだけ"
        assert undo == "MCP: set tempo 60 at bar 3"
        # 120bpm で 2 小節（4 秒）→ 以降は 1 小節 4 秒
        assert bridge.eval('to_time({kind = "bar", value = 4})') == pytest.approx(8.0)

    def test_overwrite_existing_marker(self, bridge: Bridge):
        self._run(bridge, bpm=60, at="bar 3")
        result, _ = self._run(bridge, bpm=90, at="bar 3")
        assert len(result["tempo_map"]) == 2
        assert result["tempo_map"][1]["bpm"] == pytest.approx(90.0)

    def test_remove_later_marker(self, bridge: Bridge):
        self._run(bridge, bpm=60, at="bar 3")
        result, undo = self._run(bridge, at="bar 3", remove=True)
        assert result["removed"]["at"] == "3.1.0"
        assert len(result["tempo_map"]) == 1
        assert undo == "MCP: remove tempo at bar 3"

    def test_cannot_remove_the_start(self, bridge: Bridge):
        fake = FakeTransport()
        time_ops.set_tempo(fake, at="bar 1", remove=True)
        obj = bridge.round_trip(fake.last_lua, fake.last_undo)
        assert obj["ok"] is False
        assert "先頭" in obj["error"]

    def test_inserts_when_the_map_is_empty(self, bridge: Bridge):
        """実機の新規プロジェクトはマーカー 0 件（2026-09-15 実測）。"""
        bridge.set_tempo_map([])
        result, _ = self._run(bridge, bpm=140, time_sig="4/4")
        assert result["tempo"] == pytest.approx(140.0)
        assert len(result["tempo_map"]) == 1
        assert result["tempo_map"][0]["at"] == "1.1.0"

    def test_nothing_specified_is_refused(self):
        with pytest.raises(ValueError, match="何も指定されていません"):
            time_ops.set_tempo(FakeTransport())

    def test_remove_needs_a_position(self):
        with pytest.raises(ValueError, match="at"):
            time_ops.set_tempo(FakeTransport(), remove=True)

    def test_remove_cannot_mix_with_values(self):
        with pytest.raises(ValueError, match="同時"):
            time_ops.set_tempo(FakeTransport(), bpm=140, at="bar 9", remove=True)


# ------------------------------------------------------------- マーカー


class TestMarkers:
    def _run(self, bridge: Bridge, op, *args, **kwargs):
        fake = FakeTransport()
        op(fake, *args, **kwargs)
        obj = bridge.round_trip(fake.last_lua, fake.last_undo)
        return obj

    def test_add_marker_at_a_bar(self, bridge: Bridge):
        obj = self._run(bridge, marker_ops.add_marker, "Verse", at="bar 5")
        assert obj["ok"] is True, obj.get("error")

        marker = obj["result"]["marker"]
        assert marker["name"] == "Verse"
        assert marker["position"] == pytest.approx(8.0)
        assert marker["position_mbt"] == "5.1.0"
        assert marker["region"] is False
        assert "end_position" not in marker
        assert bridge.undo_blocks == ["MCP: add marker 'Verse'"]

    def test_length_makes_a_region(self, bridge: Bridge):
        """`length` があればリージョン。region=True のようなフラグは持たない。"""
        obj = self._run(bridge, marker_ops.add_marker, "Chorus", at="bar 5", length="8 bars")
        assert obj["ok"] is True, obj.get("error")

        region = obj["result"]["marker"]
        assert region["region"] is True
        assert region["position"] == pytest.approx(8.0)
        assert region["end_position"] == pytest.approx(24.0)
        assert region["length"] == pytest.approx(16.0)
        assert bridge.undo_blocks == ["MCP: add region 'Chorus'"]

    def test_end_position_makes_a_region_too(self, bridge: Bridge):
        obj = self._run(bridge, marker_ops.add_marker, "A", at="bar 1", end="bar 3")
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["marker"]["end_position"] == pytest.approx(2 * BAR)

    def test_end_and_length_together_are_refused(self):
        with pytest.raises(ValueError, match="同時に指定できません"):
            marker_ops.add_marker(FakeTransport(), "A", at="bar 1", end="bar 3", length="1 bar")

    def test_markers_are_listed_in_position_order(self, bridge: Bridge):
        """本物は位置順に列挙し、番号は作成順のまま。順序と番号を混同しないこと。"""
        self._run(bridge, marker_ops.add_marker, "Late", at="bar 9")
        obj = self._run(bridge, marker_ops.add_marker, "Early", at="bar 2")
        assert obj["ok"] is True, obj.get("error")

        listed = obj["result"]["markers"]
        assert [m["name"] for m in listed] == ["Early", "Late"]
        assert [m["number"] for m in listed] == [2, 1]

    def test_remove_by_name(self, bridge: Bridge):
        self._run(bridge, marker_ops.add_marker, "Verse", at="bar 1")
        self._run(bridge, marker_ops.add_marker, "Chorus", at="bar 5")

        obj = self._run(bridge, marker_ops.remove_markers, "chorus")
        assert obj["ok"] is True, obj.get("error")
        assert [m["name"] for m in obj["result"]["removed"]] == ["Chorus"]
        assert [m["name"] for m in obj["result"]["markers"]] == ["Verse"]

    def test_remove_several_in_one_undo(self, bridge: Bridge):
        for i, name in enumerate(("A", "B", "C"), start=1):
            self._run(bridge, marker_ops.add_marker, name, at=f"bar {i}")

        obj = self._run(bridge, marker_ops.remove_markers, ["A", "C"])
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["count"] == 2
        assert [m["name"] for m in obj["result"]["markers"]] == ["B"]
        assert bridge.undo_blocks[-1] == "MCP: remove 2 markers"

    def test_remove_by_number(self, bridge: Bridge):
        self._run(bridge, marker_ops.add_marker, "A", at="bar 1")
        self._run(bridge, marker_ops.add_marker, "B", at="bar 2")

        obj = self._run(bridge, marker_ops.remove_markers, 2)
        assert obj["ok"] is True, obj.get("error")
        assert [m["name"] for m in obj["result"]["markers"]] == ["A"]

    def test_a_marker_and_a_region_can_share_a_number(self, bridge: Bridge):
        """番号列はマーカーとリージョンで別。番号だけでは一意に決まらない。"""
        self._run(bridge, marker_ops.add_marker, "Mark", at="bar 1")
        self._run(bridge, marker_ops.add_marker, "Region", at="bar 1", length="1 bar")

        obj = self._run(bridge, marker_ops.remove_markers, 1)
        assert obj["ok"] is False
        assert "複数のマーカーに一致" in obj["error"]
        # 「番号で指定してください」では詰む（番号で指したのだから）。逃げ道を示すこと。
        assert '"marker 1" / "region 1"' in obj["error"]

    def test_kind_qualified_number_resolves_a_collision(self, bridge: Bridge):
        """番号列はマーカーとリージョンで別。種別を付ければ一意に指せる。"""
        self._run(bridge, marker_ops.add_marker, "Mark", at="bar 1")
        self._run(bridge, marker_ops.add_marker, "Region", at="bar 1", length="1 bar")

        obj = self._run(bridge, marker_ops.remove_markers, "region 1")
        assert obj["ok"] is True, obj.get("error")
        assert [m["name"] for m in obj["result"]["removed"]] == ["Region"]
        assert [m["name"] for m in obj["result"]["markers"]] == ["Mark"]

    def test_a_name_still_wins_over_the_kind_qualified_form(self, bridge: Bridge):
        """"marker 1" という名前のマーカーがあれば、そちらが優先される。"""
        self._run(bridge, marker_ops.add_marker, "marker 1", at="bar 3")
        self._run(bridge, marker_ops.add_marker, "Other", at="bar 1")

        obj = self._run(bridge, marker_ops.remove_markers, "marker 1")
        assert obj["ok"] is True, obj.get("error")
        assert [m["name"] for m in obj["result"]["markers"]] == ["Other"]

    def test_ambiguous_name_lists_candidates(self, bridge: Bridge):
        self._run(bridge, marker_ops.add_marker, "Verse 1", at="bar 1")
        self._run(bridge, marker_ops.add_marker, "Verse 2", at="bar 5")

        obj = self._run(bridge, marker_ops.remove_markers, "verse")
        assert obj["ok"] is False
        assert "Verse 1" in obj["error"] and "Verse 2" in obj["error"]
        assert "番号で指定" in obj["error"]

    def test_exact_name_wins_over_partial(self, bridge: Bridge):
        self._run(bridge, marker_ops.add_marker, "Verse", at="bar 1")
        self._run(bridge, marker_ops.add_marker, "Verse 2", at="bar 5")

        obj = self._run(bridge, marker_ops.remove_markers, "Verse")
        assert obj["ok"] is True, obj.get("error")
        assert [m["name"] for m in obj["result"]["markers"]] == ["Verse 2"]

    def test_unknown_name_shows_what_exists(self, bridge: Bridge):
        self._run(bridge, marker_ops.add_marker, "Verse", at="bar 1")
        obj = self._run(bridge, marker_ops.remove_markers, "bridge")
        assert obj["ok"] is False
        assert "現在: 1:Verse" in obj["error"]

    def test_removing_from_an_empty_project_says_so(self, bridge: Bridge):
        obj = self._run(bridge, marker_ops.remove_markers, "Verse")
        assert obj["ok"] is False
        assert "マーカーがありません" in obj["error"]

    def test_unicode_marker_name(self, bridge: Bridge):
        # 「送」は UTF-8 の継続バイトに 0x80 を含む（JSON を壊した文字）
        self._run(bridge, marker_ops.add_marker, "サビ送り", at="bar 5")
        obj = self._run(bridge, marker_ops.remove_markers, "サビ送り")
        assert obj["ok"] is True, obj.get("error")
        assert obj["result"]["removed"][0]["name"] == "サビ送り"

    def test_project_state_lists_markers(self, bridge: Bridge):
        """一覧はツールではなく Resource / project_state 側で読む。"""
        self._run(bridge, marker_ops.add_marker, "Verse", at="bar 5")

        fake = FakeTransport()
        project_ops.project_state(fake)
        obj = bridge.round_trip(fake.last_lua, fake.last_undo)
        assert obj["ok"] is True, obj.get("error")

        state = obj["result"]
        assert [m["name"] for m in state["markers"]] == ["Verse"]
        assert state["markers"][0]["position_mbt"] == "5.1.0"
        assert state["cursor_mbt"] == "1.1.0"

    def test_project_state_with_no_markers_returns_an_array(self, bridge: Bridge):
        fake = FakeTransport()
        project_ops.project_state(fake)
        obj = bridge.round_trip(fake.last_lua, fake.last_undo)
        assert obj["result"]["markers"] == []  # {} ではなく []


def _tracks(bridge: Bridge) -> list:
    tracks = bridge.fake.state.tracks
    return [tracks[i] for i in range(1, len(tracks) + 1)]


def _sends(bridge: Bridge, track) -> list:
    sends = track.sends
    return [sends[i] for i in range(1, len(sends) + 1)]


# --------------------------------------------------------------------- MIDI


def _items(bridge: Bridge, track) -> list:
    # lupa では table.items が Python 側の .items() メソッドに当たる。添字で引くこと。
    items = track["items"]
    return [items[i] for i in range(1, len(items) + 1)]


def _notes(item) -> list[dict]:
    """fake の take から生のノートを取り出す（PPQ のまま）。"""
    notes = item["take"]["notes"]
    out = []
    for i in range(1, len(notes) + 1):
        n = notes[i]
        out.append(
            {"sp": n.sp, "ep": n.ep, "chan": n.chan, "pitch": n.pitch,
             "vel": n.vel, "sel": n.sel, "mute": n.mute}
        )
    return out


class TestNoteName:
    """Lua の `note_name` は Python の `parse_note` と**対で往復する**。

    片方だけ直すと read と write がずれる。C3 = 60 固定。
    """

    @pytest.mark.parametrize(
        "pitch,name",
        [(60, "C3"), (61, "C#3"), (0, "C-2"), (127, "G8"), (72, "C4"), (59, "B2")],
    )
    def test_names(self, bridge: Bridge, pitch, name):
        assert bridge.eval(f"note_name({pitch})") == name

    def test_round_trips_with_python(self, bridge: Bridge):
        from reaper_mcp.core.units import parse_note

        for pitch in range(128):
            assert parse_note(bridge.eval(f"note_name({pitch})")) == pitch


class TestWriteMidi:
    def _write(self, bridge: Bridge, *args, **kwargs):
        fake = FakeTransport()
        midi_ops.write_midi(fake, *args, **kwargs)
        obj = bridge.round_trip(fake.last_lua, fake.last_undo)
        assert obj["ok"] is True, obj.get("error")
        return obj["result"], fake.last_undo

    def _write_error(self, bridge: Bridge, *args, **kwargs) -> str:
        fake = FakeTransport()
        midi_ops.write_midi(fake, *args, **kwargs)
        obj = bridge.round_trip(fake.last_lua, fake.last_undo)
        assert obj["ok"] is False, "失敗するはずの呼び出しが通ってしまった"
        return obj["error"]

    @pytest.fixture
    def bass(self, bridge: Bridge) -> Bridge:
        bridge.add_track("Bass")
        return bridge

    def test_creates_an_item_and_writes_notes(self, bass: Bridge):
        result, undo = self._write(
            bass, "Bass", [{"note": "C3", "len": "1/4"}, {"note": "E3", "len": "1/4"}],
            at="bar 1",
        )
        assert result["count"] == 2
        assert result["items"][0]["created"] is True
        assert result["items"][0]["position_mbt"] == "1.1.0"
        assert undo == "MCP: replace 2 notes"

        track = _tracks(bass)[0]
        assert len(_items(bass, track)) == 1
        assert [n["pitch"] for n in _notes(_items(bass, track)[0])] == [60, 64]

    def test_start_may_be_omitted_and_continues_from_the_previous_note(self, bass: Bridge):
        """メロディは len だけ書ければよい。"""
        self._write(
            bass, "Bass",
            [{"note": "C3", "len": "1/4"}, {"note": "E3", "len": "1/4"},
             {"note": "G3", "len": "1/2"}],
            at="bar 1",
        )
        notes = _notes(_items(bass, _tracks(bass)[0])[0])
        assert [n["sp"] for n in notes] == [0, 960, 1920]  # 960 tick / QN
        assert [n["ep"] for n in notes] == [960, 1920, 3840]

    def test_chord_shares_one_start(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": ["C3", "E3", "G3"], "len": "1 bar"}])
        notes = _notes(_items(bass, _tracks(bass)[0])[0])
        assert [n["pitch"] for n in notes] == [60, 64, 67]
        assert {n["sp"] for n in notes} == {0}

    def test_rest_only_moves_the_cursor(self, bass: Bridge):
        self._write(
            bass, "Bass",
            [{"note": "C3", "len": "1/4"}, {"rest": "1/4"}, {"note": "E3", "len": "1/4"}],
        )
        notes = _notes(_items(bass, _tracks(bass)[0])[0])
        assert [n["sp"] for n in notes] == [0, 1920]

    def test_explicit_start_jumps_and_moves_the_cursor(self, bass: Bridge):
        self._write(
            bass, "Bass",
            [{"note": "C3", "len": "1/4"},
             {"note": "E3", "start": "bar 2", "len": "1/4"},
             {"note": "G3", "len": "1/4"}],
            at="bar 1",
        )
        notes = _notes(_items(bass, _tracks(bass)[0])[0])
        assert [n["sp"] for n in notes] == [0, 3840, 4800]

    def test_at_defaults_to_the_first_start(self, bass: Bridge):
        result, _ = self._write(bass, "Bass", [{"note": "C3", "start": "bar 5", "len": "1/4"}])
        assert result["items"][0]["position_mbt"] == "5.1.0"

    def test_length_sets_the_item_and_is_stretched_to_fit_the_notes(self, bass: Bridge):
        result, _ = self._write(
            bass, "Bass", [{"note": "C3", "len": "1/4"}], at="bar 1", length="4 bars"
        )
        assert result["items"][0]["length"] == pytest.approx(8.0)

        result, _ = self._write(
            bass, "Bass", [{"note": "C3", "len": "2 bars"}], at="bar 9", length="1 bar"
        )
        assert result["items"][0]["length"] == pytest.approx(4.0)

    def test_item_is_not_left_looping(self, bass: Bridge):
        """アイテムがソースより長いと中身が繰り返す（実測）。返り値が嘘になる。"""
        self._write(bass, "Bass", [{"note": "C3", "len": "1/4"}], at="bar 1", length="4 bars")
        item = _items(bass, _tracks(bass)[0])[0]
        assert item["B_LOOPSRC"] == 0

    def test_the_written_item_is_marked_dirty(self, bass: Bridge):
        """これを忘れると **Ctrl+Z で戻せない MIDI** になる（実機で踏んだ）。

        `Undo_EndBlock` の flags を -1 にしても、アイテムの変更は
        `MarkTrackItemsDirty` を呼ぶまで undo 履歴に積まれない。
        """
        self._write(bass, "Bass", [{"note": "C3"}])
        assert bass.last_undo_block["items_dirtied"] == 1

    def test_take_can_be_named(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3"}], name="bassline")
        assert _items(bass, _tracks(bass)[0])[0]["take"]["name"] == "bassline"

    def test_velocity_and_channel_survive(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3", "vel": 40, "chan": 3}])
        note = _notes(_items(bass, _tracks(bass)[0])[0])[0]
        assert note["vel"] == 40
        assert note["chan"] == 2  # ReaScript は 0 始まり、ユーザーは 1 始まり

    def test_writing_to_several_tracks_is_one_call(self, bridge: Bridge):
        bridge.add_track("Bass")
        bridge.add_track("Synth")
        result, undo = self._write(bridge, ["Bass", "Synth"], [{"note": "C3"}])
        assert result["count"] == 2
        assert [i["track"] for i in result["items"]] == ["Bass", "Synth"]
        assert undo == "MCP: replace 1 note x2"

    # -- 重なり ------------------------------------------------------------

    def test_overlapping_write_is_refused_before_creating_anything(self, bass: Bridge):
        """同じ位置にアイテムが 2 つできると両方鳴る。耳でしか気づけない。"""
        self._write(bass, "Bass", [{"note": "C3", "len": "1 bar"}], at="bar 1")
        message = self._write_error(bass, "Bass", [{"note": "E3", "len": "1/4"}], at="bar 1")

        assert "既に MIDI アイテムがあります" in message
        assert 'mode="merge"' in message
        guid = _items(bass, _tracks(bass)[0])[0]["guid"]
        assert guid in message  # 次の呼び出しに使える取っ手が入っている
        assert len(_items(bass, _tracks(bass)[0])) == 1  # 何も作られていない

    def test_a_free_position_is_not_refused(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3", "len": "1 bar"}], at="bar 1")
        self._write(bass, "Bass", [{"note": "E3", "len": "1 bar"}], at="bar 5")
        assert len(_items(bass, _tracks(bass)[0])) == 2

    def test_replace_into_an_explicit_item_keeps_the_guid(self, bass: Bridge):
        first, _ = self._write(bass, "Bass", [{"note": "C3", "len": "1 bar"}], at="bar 1")
        guid = first["items"][0]["guid"]

        second, _ = self._write(bass, "Bass", [{"note": "E3", "len": "1/4"}], item=guid)
        assert second["items"][0]["guid"] == guid
        assert second["items"][0]["created"] is False
        assert [n["pitch"] for n in _notes(_items(bass, _tracks(bass)[0])[0])] == [64]

    def test_replace_does_not_shrink_the_item(self, bass: Bridge):
        first, _ = self._write(bass, "Bass", [{"note": "C3", "len": "4 bars"}], at="bar 1")
        guid = first["items"][0]["guid"]
        second, _ = self._write(bass, "Bass", [{"note": "E3", "len": "1/4"}], item=guid)
        assert second["items"][0]["length"] == first["items"][0]["length"]

    def test_merge_keeps_the_existing_notes_and_extents(self, bass: Bridge):
        first, _ = self._write(bass, "Bass", [{"note": "C3", "len": "2 bars"}], at="bar 1")
        second, _ = self._write(
            bass, "Bass", [{"note": "G3", "start": "1.3.0", "len": "1/4"}], mode="merge"
        )
        assert second["items"][0]["guid"] == first["items"][0]["guid"]
        assert second["items"][0]["length"] == pytest.approx(first["items"][0]["length"])
        assert second["items"][0]["note_count"] == 2

    def test_append_continues_from_the_end_of_the_item(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3", "len": "1 bar"}], at="bar 1")
        result, undo = self._write(bass, "Bass", [{"note": "E3", "len": "1/4"}], mode="append")
        assert undo == "MCP: append 1 note"
        notes = _notes(_items(bass, _tracks(bass)[0])[0])
        assert [n["sp"] for n in notes] == [0, 3840]  # 1 小節目の直後から
        assert result["items"][0]["length"] == pytest.approx(2.5)

    def test_merge_with_two_overlapping_items_asks_for_a_guid(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3", "len": "1 bar"}], at="bar 1")
        self._write(bass, "Bass", [{"note": "D3", "len": "1 bar"}], at="bar 2")
        message = self._write_error(
            bass, "Bass", [{"note": "E3", "len": "4 bars"}], at="bar 1", mode="merge"
        )
        assert "2 個重なっています" in message
        assert "item に guid" in message

    def test_notes_before_the_item_are_refused(self, bass: Bridge):
        """アイテムの外に書くと**見えない音**になる。位置を動かすと中身ごとずれる。"""
        first, _ = self._write(bass, "Bass", [{"note": "C3", "len": "1 bar"}], at="bar 5")
        message = self._write_error(
            bass, "Bass", [{"note": "E3", "start": "bar 1", "len": "1/4"}],
            item=first["items"][0]["guid"], mode="merge",
        )
        assert "アイテムより前には書けません" in message

    def test_writing_into_an_audio_item_is_refused(self, bass: Bridge):
        track = _tracks(bass)[0]
        bass.fake.add_audio_item(track, 0.0, 4.0)
        message = self._write_error(bass, "Bass", [{"note": "C3"}], item=0)
        assert "MIDI アイテムではありません" in message

    def test_stale_item_guid_fails_loudly(self, bass: Bridge):
        message = self._write_error(
            bass, "Bass", [{"note": "C3"}], item="{DEADBEEF-0000-0000-0000-000000000000}"
        )
        assert "ありません" in message


class TestReadMidi:
    def _read(self, bridge: Bridge, *args, **kwargs):
        fake = FakeTransport()
        midi_ops.read_midi(fake, *args, **kwargs)
        obj = bridge.round_trip(fake.last_lua, fake.last_undo)
        assert obj["ok"] is True, obj.get("error")
        return obj["result"]

    def _write(self, bridge: Bridge, *args, **kwargs):
        fake = FakeTransport()
        midi_ops.write_midi(fake, *args, **kwargs)
        obj = bridge.round_trip(fake.last_lua, fake.last_undo)
        assert obj["ok"] is True, obj.get("error")
        return obj["result"]

    @pytest.fixture
    def bass(self, bridge: Bridge) -> Bridge:
        bridge.add_track("Bass")
        return bridge

    def test_round_trip(self, bass: Bridge):
        """往復の合格条件（fake 版）。"""
        self._write(
            bass, "Bass",
            [{"note": "C3", "len": "1/4"}, {"note": ["E3", "G3"], "len": "1/2", "vel": 40}],
            at="bar 5",
        )
        result = self._read(bass, "Bass")
        assert result["count"] == 3
        assert result["items"][0]["notes"] == [
            {"note": "C3", "start": "5.1.0", "len": pytest.approx(0.5), "vel": 96, "chan": 1},
            {"note": "E3", "start": "5.2.0", "len": pytest.approx(1.0), "vel": 40, "chan": 1},
            {"note": "G3", "start": "5.2.0", "len": pytest.approx(1.0), "vel": 40, "chan": 1},
        ]

    def test_what_read_returns_can_be_written_back(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3", "len": "1/8."}, {"note": "E3", "len": "1/4t"}])
        first = self._read(bass, "Bass")["items"][0]["notes"]

        bass.add_track("Copy")
        self._write(bass, "Copy", first)
        assert self._read(bass, "Copy")["items"][0]["notes"] == first

    def test_no_undo_block_for_reading(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3"}])
        before = list(bass.undo_blocks)
        self._read(bass, "Bass")
        assert bass.undo_blocks == before

    def test_all_midi_items_are_returned_when_item_is_omitted(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3", "len": "1 bar"}], at="bar 1")
        self._write(bass, "Bass", [{"note": "E3", "len": "1 bar"}], at="bar 5")
        result = self._read(bass, "Bass")
        assert len(result["items"]) == 2
        assert result["count"] == 2

    def test_range_filters_notes(self, bass: Bridge):
        self._write(
            bass, "Bass",
            [{"note": "C3", "len": "1 bar"}, {"note": "D3", "len": "1 bar"},
             {"note": "E3", "len": "1 bar"}],
            at="bar 1",
        )
        result = self._read(bass, "Bass", range=["bar 2", "bar 3"])
        assert [n["note"] for n in result["items"][0]["notes"]] == ["D3"]
        assert result["items"][0]["note_count"] == 3  # アイテム全体の数は変わらない

    def test_reversed_range_is_swapped(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3", "len": "1 bar"}, {"note": "D3", "len": "1 bar"}])
        result = self._read(bass, "Bass", range=["bar 3", "bar 2"])
        assert [n["note"] for n in result["items"][0]["notes"]] == ["D3"]

    def test_selected_and_muted_notes_are_marked(self, bass: Bridge):
        """edit_midi(select="selected") が LLM から見える状態になる。"""
        self._write(
            bass, "Bass",
            [{"note": "C3", "sel": True}, {"note": "E3", "mute": True}, {"note": "G3"}],
        )
        notes = self._read(bass, "Bass")["items"][0]["notes"]
        assert notes[0]["sel"] is True
        assert notes[1]["mute"] is True
        assert "sel" not in notes[2] and "mute" not in notes[2]

    def test_notes_outside_the_item_are_counted(self, bass: Bridge):
        """アイテムを縮めてもノートは消えない。**見えない音**があることを伝える。"""
        result = self._write(bass, "Bass", [{"note": "C3", "len": "4 bars"}], at="bar 1")
        item = _items(bass, _tracks(bass)[0])[0]
        item["D_LENGTH"] = 1.0  # ユーザーがアイテムの端をドラッグして縮めた状況

        read = self._read(bass, "Bass")
        assert read["items"][0]["outside_item"] == 1
        assert read["items"][0]["count"] == 1  # 隠さずに返す
        assert result["items"][0]["note_count"] == 1

    def test_reading_a_track_without_midi_returns_an_array(self, bass: Bridge):
        result = self._read(bass, "Bass")
        assert result["items"] == []  # {} ではなく []
        assert result["count"] == 0


class TestEditMidi:
    def _write(self, bridge: Bridge, *args, **kwargs):
        fake = FakeTransport()
        midi_ops.write_midi(fake, *args, **kwargs)
        obj = bridge.round_trip(fake.last_lua, fake.last_undo)
        assert obj["ok"] is True, obj.get("error")
        return obj["result"]

    def _edit(self, bridge: Bridge, *args, **kwargs):
        fake = FakeTransport()
        midi_ops.edit_midi(fake, *args, **kwargs)
        obj = bridge.round_trip(fake.last_lua, fake.last_undo)
        assert obj["ok"] is True, obj.get("error")
        return obj["result"], fake.last_undo

    def _edit_error(self, bridge: Bridge, *args, **kwargs) -> str:
        fake = FakeTransport()
        midi_ops.edit_midi(fake, *args, **kwargs)
        obj = bridge.round_trip(fake.last_lua, fake.last_undo)
        assert obj["ok"] is False, "失敗するはずの呼び出しが通ってしまった"
        return obj["error"]

    @pytest.fixture
    def bass(self, bridge: Bridge) -> Bridge:
        bridge.add_track("Bass")
        return bridge

    def _pitches(self, bridge: Bridge) -> list[int]:
        return [n["pitch"] for n in _notes(_items(bridge, _tracks(bridge)[0])[0])]

    def test_transpose(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3"}, {"note": "E3"}])
        result, undo = self._edit(bass, "Bass", transpose=12)
        assert self._pitches(bass) == [72, 76]
        assert result["changed"] == 2
        assert undo == "MCP: edit midi (transpose)"

    def test_the_edited_item_is_marked_dirty(self, bass: Bridge):
        """書き込みと同じ理由。dirty にしないと編集が undo 履歴に積まれない。"""
        self._write(bass, "Bass", [{"note": "C3"}])
        self._edit(bass, "Bass", transpose=1)
        assert bass.last_undo_block["items_dirtied"] == 1

    def test_transpose_out_of_range_moves_nothing(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3"}, {"note": "G8"}])
        message = self._edit_error(bass, "Bass", transpose=12)
        assert "範囲外" in message and "までなら通ります" in message
        assert self._pitches(bass) == [60, 127]  # 1 音も動いていない

    def test_velocity_absolute_and_relative(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3", "vel": 100}, {"note": "E3", "vel": 50}])
        self._edit(bass, "Bass", velocity=80)
        assert [n["vel"] for n in _notes(_items(bass, _tracks(bass)[0])[0])] == [80, 80]

        self._edit(bass, "Bass", velocity=-30, relative=True)
        assert [n["vel"] for n in _notes(_items(bass, _tracks(bass)[0])[0])] == [50, 50]

    def test_velocity_is_clamped_not_wrapped(self, bass: Bridge):
        """REAPER は vel を mod 256 する。1 未満に落とすと音が消える。"""
        self._write(bass, "Bass", [{"note": "C3", "vel": 10}])
        self._edit(bass, "Bass", velocity=-100, relative=True)
        assert [n["vel"] for n in _notes(_items(bass, _tracks(bass)[0])[0])] == [1]

    def test_quantize_snaps_starts_and_keeps_lengths(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3", "start": 0.1, "len": "1/4"}], at="bar 1")
        before = _notes(_items(bass, _tracks(bass)[0])[0])[0]
        self._edit(bass, "Bass", quantize="1/4")
        after = _notes(_items(bass, _tracks(bass)[0])[0])[0]
        assert after["sp"] == pytest.approx(0.0, abs=1e-6)
        assert after["ep"] - after["sp"] == pytest.approx(before["ep"] - before["sp"])

    def test_quantize_strength_moves_part_of_the_way(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3", "start": 0.1, "len": "1/8"}], at="bar 1")
        self._edit(bass, "Bass", quantize="1/4", strength=0.5)
        note = _notes(_items(bass, _tracks(bass)[0])[0])[0]
        # 192 tick 遅れていた音が、グリッド(0)まで半分だけ戻って 96 tick になる
        assert note["sp"] == pytest.approx(96.0, abs=1.0)

    def test_swing_delays_every_second_slot(self, bass: Bridge):
        self._write(
            bass, "Bass",
            [{"note": "C3", "len": "1/8"}, {"note": "E3", "len": "1/8"},
             {"note": "G3", "len": "1/8"}],
        )
        self._edit(bass, "Bass", quantize="1/8", swing=1.0)
        starts = [n["sp"] for n in _notes(_items(bass, _tracks(bass)[0])[0])]
        # 1/8 = 480 tick。奇数スロットが 480/3 = 160 tick 遅れる（3 連のハネ）
        assert starts[0] == pytest.approx(0.0, abs=1e-6)
        assert starts[1] == pytest.approx(640.0, abs=1.0)
        assert starts[2] == pytest.approx(960.0, abs=1e-6)

    def test_quantize_never_pushes_a_note_out_of_the_item(self, bass: Bridge):
        """グリッドがアイテムの外に来ることは普通にある。外に出た音は鳴らない。"""
        self._write(bass, "Bass", [{"note": "C3", "len": "1/8"}], at=2.1)
        self._edit(bass, "Bass", quantize="1/4")
        note = _notes(_items(bass, _tracks(bass)[0])[0])[0]
        assert note["sp"] == pytest.approx(0.0, abs=1e-6)  # アイテムの先頭で止まる

    def test_length_scale(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3", "len": "1/4"}])
        self._edit(bass, "Bass", length_scale=0.5)
        note = _notes(_items(bass, _tracks(bass)[0])[0])[0]
        assert note["ep"] - note["sp"] == pytest.approx(480.0)

    def test_pitch_range_filter(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C2"}, {"note": "C3"}, {"note": "C4"}])
        result, _ = self._edit(bass, "Bass", select={"pitch_range": ["C3", "B3"]}, transpose=12)
        assert result["changed"] == 1
        assert self._pitches(bass) == [48, 72, 72]

    def test_time_range_filter(self, bass: Bridge):
        self._write(
            bass, "Bass",
            [{"note": "C3", "len": "1 bar"}, {"note": "E3", "len": "1 bar"}], at="bar 1",
        )
        result, _ = self._edit(
            bass, "Bass", select={"time_range": ["bar 2", "bar 3"]}, velocity=20
        )
        assert result["changed"] == 1
        assert [n["vel"] for n in _notes(_items(bass, _tracks(bass)[0])[0])] == [96, 20]

    # ---- 仕上げ

    def _raw(self, bridge: Bridge) -> list[dict]:
        return _notes(_items(bridge, _tracks(bridge)[0])[0])

    def test_scale_snaps_out_of_scale_notes_and_ties_go_down(self, bass: Bridge):
        # C3 D#3 F#3 C#3 を C major へ。D# は D と E の等距離 → 下の D。
        # F# は F と G の等距離 → F。C# は C と D の等距離 → C
        self._write(bass, "Bass", [{"note": n} for n in ("C3", "D#3", "F#3", "C#3")])
        result, undo = self._edit(bass, "Bass", scale="C major")
        assert self._pitches(bass) == [60, 62, 65, 60]
        assert result["moved"] == {"scale": 3}
        assert undo == "MCP: edit midi (scale)"

    def test_scale_by_note_names(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "F3"}, {"note": "B3"}])
        self._edit(bass, "Bass", scale=["C", "D", "Eb", "G", "A"])
        # F は Eb と G の等距離 → 下の Eb。B は C が近い（A は 2 つ離れている）
        assert self._pitches(bass) == [63, 72]

    def test_scale_after_transpose(self, bass: Bridge):
        """移調 → スケールの順。逆だとスケール外の音が残る。"""
        self._write(bass, "Bass", [{"note": "C3"}])
        self._edit(bass, "Bass", transpose=1, scale="C major")
        assert self._pitches(bass) == [60]  # C#3 → C3

    def test_strum_delays_upper_notes_and_keeps_the_end(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": ["C3", "E3", "G3"], "len": "1/2"}])
        result, _ = self._edit(bass, "Bass", strum="1/32")  # 1/32 = 120 tick
        notes = sorted(self._raw(bass), key=lambda n: n["pitch"])
        assert [n["sp"] for n in notes] == pytest.approx([0.0, 120.0, 240.0], abs=1.0)
        assert [n["ep"] for n in notes] == pytest.approx([1920.0] * 3, abs=1.0)
        assert result["moved"] == {"strum": 2}

    def test_strum_up_starts_from_the_top(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": ["C3", "E3", "G3"], "len": "1/2"}])
        self._edit(bass, "Bass", strum={"time": "1/32", "direction": "up"})
        notes = sorted(self._raw(bass), key=lambda n: n["pitch"])
        assert [n["sp"] for n in notes] == pytest.approx([240.0, 120.0, 0.0], abs=1.0)

    def test_strum_alternate_flips_every_chord(self, bass: Bridge):
        self._write(
            bass, "Bass",
            [{"note": ["C3", "G3"], "len": "1/4"}, {"note": ["C3", "G3"], "len": "1/4"}],
        )
        self._edit(bass, "Bass", strum={"time": "1/32", "direction": "alternate"})
        notes = sorted(self._raw(bass), key=lambda n: (n["sp"] // 960, n["pitch"]))
        # 1 つ目は下から（G が遅れる）、2 つ目は上から（C が遅れる）
        assert [n["sp"] for n in notes] == pytest.approx([0.0, 120.0, 1080.0, 960.0], abs=1.0)

    def test_strum_leaves_single_notes_alone(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3"}, {"note": "E3"}])
        before = self._raw(bass)
        result, _ = self._edit(bass, "Bass", strum="30ms")
        assert self._raw(bass) == before
        assert result["moved"] == {"strum": 0}

    def test_humanize_is_reproducible_with_the_same_seed(self, bass: Bridge):
        notes = [{"note": "C3", "len": "1/8", "vel": 90} for _ in range(16)]
        self._write(bass, "Bass", notes)
        original = self._raw(bass)
        result, _ = self._edit(bass, "Bass", humanize={"timing": "10ms", "velocity": 8, "seed": 7})
        first = self._raw(bass)
        assert result["seed"] == 7
        assert first != original

        # 元に戻して同じ seed でもう一度（戻すクオンタイズで 1e-12 tick ほど丸めが出る）
        self._edit(bass, "Bass", quantize="1/8", velocity=90)
        self._edit(bass, "Bass", humanize={"timing": "10ms", "velocity": 8, "seed": 7})
        second = self._raw(bass)
        assert [n["vel"] for n in second] == [n["vel"] for n in first]
        assert [n["sp"] for n in second] == pytest.approx([n["sp"] for n in first], abs=1e-6)
        assert [n["ep"] for n in second] == pytest.approx([n["ep"] for n in first], abs=1e-6)

    def test_humanize_stays_within_the_range(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3", "len": "1/8", "vel": 64} for _ in range(32)],
                    at="bar 2")
        original = self._raw(bass)
        self._edit(bass, "Bass", humanize={"timing": "10ms", "velocity": 8, "seed": 3})
        # 120bpm で 10ms = 0.02 QN = 19.2 tick
        for a, b in zip(original, self._raw(bass), strict=True):
            assert abs(b["sp"] - a["sp"]) <= 19.3
            assert b["ep"] - b["sp"] == pytest.approx(a["ep"] - a["sp"], abs=1.0)
            assert abs(b["vel"] - a["vel"]) <= 8

    def test_humanize_without_seed_returns_one(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3"}])
        result, _ = self._edit(bass, "Bass", humanize={"velocity": 4})
        assert isinstance(result["seed"], int)

    def test_velocity_ramp_follows_time(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3", "len": "1/4"} for _ in range(5)])
        self._edit(bass, "Bass", velocity=[64, 112])
        assert [n["vel"] for n in self._raw(bass)] == [64, 76, 88, 100, 112]

    def test_quantize_then_humanize_keeps_the_jitter(self, bass: Bridge):
        """クオンタイズしてからヒューマナイズ。逆だと揺れがグリッドに戻る。"""
        self._write(bass, "Bass", [{"note": "C3", "start": 0.6, "len": "1/8"}], at="bar 1")
        self._edit(bass, "Bass", quantize="1/4", humanize={"timing": "10ms", "seed": 11})
        sp = self._raw(bass)[0]["sp"]
        assert sp != pytest.approx(960.0, abs=0.5), "揺れが消えている"
        assert abs(sp - 960.0) <= 19.3

    @pytest.mark.parametrize(
        ("value", "pcs"),
        [
            ("A minor", [0, 2, 4, 5, 7, 9, 11]),
            ("Am", [0, 2, 4, 5, 7, 9, 11]),
            ("C major pentatonic", [0, 2, 4, 7, 9]),
            ("A minor pentatonic", [0, 2, 4, 7, 9]),
            ("D dorian", [0, 2, 4, 5, 7, 9, 11]),
            ("E blues", [2, 4, 7, 9, 10, 11]),
            ("F# major", [1, 3, 5, 6, 8, 10, 11]),
            (["C", "Eb", "G"], [0, 3, 7]),
        ],
    )
    def test_parse_scale(self, value, pcs):
        assert midi_ops.parse_scale(value) == pcs

    @pytest.mark.parametrize("value", ["H minor", "C superlocrian", "", []])
    def test_parse_scale_rejects(self, value):
        with pytest.raises(ValueError):
            midi_ops.parse_scale(value)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"humanize": {"velocity": 8}, "velocity": 100},
            {"humanize": {"velocity": 8}, "velocity": [60, 100]},
            {"velocity": [60, 100], "relative": True},
            {"velocity": [0, 100]},
            {"humanize": {"timing": "2s"}},
            {"humanize": {"timing": "1/2"}},
            {"humanize": {"swing": 1}},
            {"humanize": {}},
            {"strum": {"time": "30ms", "direction": "sideways"}},
            {"strum": "8 bars"},
        ],
    )
    def test_finishing_arguments_are_checked(self, kwargs):
        with pytest.raises((ValueError, TypeError)):
            midi_ops.edit_midi(FakeTransport(), "Bass", **kwargs)

    def test_humanize_velocity_with_relative_velocity_is_allowed(self):
        fake = FakeTransport()
        midi_ops.edit_midi(fake, "Bass", humanize={"velocity": 8, "seed": 1}, velocity=-10,
                           relative=True)
        assert "humanize" in fake.last_undo

    def test_channel_filter(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3", "chan": 1}, {"note": "E3", "chan": 5}])
        result, _ = self._edit(bass, "Bass", select={"chan": 5}, velocity=20)
        assert result["changed"] == 1
        assert [n["vel"] for n in _notes(_items(bass, _tracks(bass)[0])[0])] == [96, 20]

    def test_selected_notes_only(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3", "sel": True}, {"note": "E3"}])
        result, _ = self._edit(bass, "Bass", select="selected", transpose=12)
        assert result["changed"] == 1
        assert self._pitches(bass) == [72, 64]

    def test_several_changes_in_one_call(self, bass: Bridge):
        self._write(
            bass, "Bass", [{"note": "C3", "start": 0.1, "len": "1/4", "vel": 50}], at="bar 1"
        )
        _, undo = self._edit(
            bass, "Bass", quantize="1/4", transpose=-12, velocity=10, relative=True
        )
        note = _notes(_items(bass, _tracks(bass)[0])[0])[0]
        assert (note["pitch"], note["vel"]) == (48, 60)
        assert note["sp"] == pytest.approx(0.0, abs=1e-6)
        assert undo == "MCP: edit midi (quantize, transpose, velocity, relative)"

    def test_two_items_without_a_guid_asks_for_one(self, bass: Bridge):
        self._write(bass, "Bass", [{"note": "C3", "len": "1 bar"}], at="bar 1")
        self._write(bass, "Bass", [{"note": "E3", "len": "1 bar"}], at="bar 5")
        message = self._edit_error(bass, "Bass", transpose=1)
        assert "MIDI アイテムが 2 個あります" in message
        assert "item に guid" in message

    def test_no_midi_item_says_what_to_do(self, bass: Bridge):
        message = self._edit_error(bass, "Bass", transpose=1)
        assert "write_midi で作ってください" in message

    def test_notes_pushed_past_the_item_extend_it(self, bass: Bridge):
        result = self._write(bass, "Bass", [{"note": "C3", "len": "1/4"}], at="bar 1")
        before = result["items"][0]["length"]
        after, _ = self._edit(bass, "Bass", length_scale=4.0)
        assert after["items"][0]["length"] > before


class TestMidiInCompoundMeter:
    """6/8 では MBT の tick（1/960 拍）と PPQ の tick（1/960 QN）が**食い違う**。

    4/4 だと一致するのでテストが通ってしまう。
    6/8・120bpm の 1 小節 = 3 QN = 1.5 秒、1 拍 = 8 分音符 = 0.25 秒。
    """

    @pytest.fixture
    def six_eight(self, bridge: Bridge) -> Bridge:
        bridge.set_tempo_map([{"measure": 0, "bpm": 120.0, "num": 6, "den": 8}])
        bridge.add_track("Bass")
        return bridge

    def _write(self, bridge: Bridge, *args, **kwargs):
        fake = FakeTransport()
        midi_ops.write_midi(fake, *args, **kwargs)
        obj = bridge.round_trip(fake.last_lua, fake.last_undo)
        assert obj["ok"] is True, obj.get("error")
        return obj["result"]

    def _read(self, bridge: Bridge, *args, **kwargs):
        fake = FakeTransport()
        midi_ops.read_midi(fake, *args, **kwargs)
        obj = bridge.round_trip(fake.last_lua, fake.last_undo)
        assert obj["ok"] is True, obj.get("error")
        return obj["result"]

    def test_second_bar_starts_at_one_and_a_half_seconds(self, six_eight: Bridge):
        result = self._write(six_eight, "Bass", [{"note": "C3", "len": "1/8"}], at="bar 2")
        assert result["items"][0]["position"] == pytest.approx(1.5)

    def test_a_beat_is_an_eighth_note_but_a_quarter_note_is_not(self, six_eight: Bridge):
        """長さの「拍」は拍子の分母、音価の "1/4" は拍子に左右されない。"""
        self._write(six_eight, "Bass", [{"note": "C3", "len": "1 beats"}], at="bar 1")
        assert self._read(six_eight, "Bass")["items"][0]["notes"][0]["len"] == pytest.approx(0.25)

        six_eight.add_track("Other")
        self._write(six_eight, "Other", [{"note": "C3", "len": "1/4"}], at="bar 1")
        assert self._read(six_eight, "Other")["items"][0]["notes"][0]["len"] == pytest.approx(0.5)

    def test_mbt_round_trips(self, six_eight: Bridge):
        """MBT で書いた位置が MBT で返る。ここが崩れると x/8 の曲が全部ずれる。"""
        self._write(six_eight, "Bass", [{"note": "C3", "start": "2.4.0", "len": "1/8"}])
        assert self._read(six_eight, "Bass")["items"][0]["notes"][0]["start"] == "2.4.0"


# ------------------------------------------------------------------------ FX


def _fx_run(bridge: Bridge, fn, *args, **kwargs) -> dict:
    fake = FakeTransport()
    fn(fake, *args, **kwargs)
    obj = bridge.round_trip(fake.last_lua, fake.last_undo)
    assert obj["ok"] is True, obj.get("error")
    return obj["result"]


def _fx_error(bridge: Bridge, fn, *args, **kwargs) -> str:
    fake = FakeTransport()
    fn(fake, *args, **kwargs)
    obj = bridge.round_trip(fake.last_lua, fake.last_undo)
    assert obj["ok"] is False, f"失敗するはずが通った: {obj.get('result')}"
    return obj["error"]


def _by_key(rows: list[dict]) -> dict[str, dict]:
    return {row.get("key") or row["name"]: row for row in rows}


@pytest.fixture
def bass_fx(bridge: Bridge) -> Bridge:
    bridge.add_track("Bass")
    return bridge


class TestAddFx:
    """挿入とチェーン操作。"""

    def test_add_by_short_name(self, bass_fx: Bridge):
        result = _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ")
        one = result["fx"][0]
        assert result["count"] == 1 and result["skipped"] == []
        assert one["name"] == "VST: ReaEQ (Cockos)"
        assert one["index"] == 0 and one["track"] == "Bass"
        assert one["guid"].startswith("{")
        assert one["param_count"] == 19
        assert bass_fx.undo_blocks == ["MCP: add fx (ReaEQ)"]

    @pytest.mark.parametrize("name", ["ReaEQ", "reaeq", "VST: ReaEQ (Cockos)"])
    def test_name_forms_that_reaper_itself_accepts(self, bass_fx: Bridge, name):
        assert _fx_run(bass_fx, fx_ops.add_fx, "Bass", name)["count"] == 1

    def test_partial_names_are_not_matched_by_reaper(self, bass_fx: Bridge):
        """`TrackFX_AddByName` は部分一致しない。だから候補出しが実際に効く。"""
        message = _fx_error(bass_fx, fx_ops.add_fx, "Bass", "EQ")
        assert "見つかりません" in message
        assert "VST: ReaEQ (Cockos)" in message
        assert "kHs 3-Band EQ" in message

    def test_a_typo_still_gets_candidates(self, bass_fx: Bridge):
        """"ReaEQQ" は丸ごとでは当たらない。後ろを削りながら探す（走査は失敗時だけ）。"""
        assert "VST: ReaEQ (Cockos)" in _fx_error(bass_fx, fx_ops.add_fx, "Bass", "ReaEQQ")

    def test_nothing_is_inserted_when_the_name_is_wrong(self, bass_fx: Bridge):
        _fx_error(bass_fx, fx_ops.add_fx, "Bass", "ReaQQQ")
        assert bass_fx.eval("_R.TrackFX_GetCount(_R.GetTrack(0, 0))") == 0

    def test_several_plugins_in_one_call(self, bass_fx: Bridge):
        result = _fx_run(bass_fx, fx_ops.add_fx, "Bass", ["ReaComp", "ReaEQ", "ReaDelay"])
        assert [f["index"] for f in result["fx"]] == [0, 1, 2]
        assert bass_fx.undo_blocks == ["MCP: add 3 fx"], "3 個で undo が 1 つになっていない"

    def test_at_inserts_into_the_chain(self, bass_fx: Bridge):
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", ["ReaComp", "ReaDelay"])
        result = _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ", at=1)
        assert result["fx"][0]["index"] == 1
        state = _fx_run(bass_fx, project_ops.project_state)
        assert [f["name"] for f in state["tracks"][0]["fx"]] == [
            "VST: ReaComp (Cockos)", "VST: ReaEQ (Cockos)", "VST: ReaDelay (Cockos)"
        ]

    def test_duplicates_are_allowed_but_reported(self, bass_fx: Bridge):
        """2 段 EQ は正当。ただし以後その名前では指せなくなるので黙ってはいない。"""
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ")
        result = _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ")
        assert result["fx"][0]["duplicate_of"] == [0]

    def test_the_first_one_carries_no_duplicate_flag(self, bass_fx: Bridge):
        result = _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ")
        assert "duplicate_of" not in result["fx"][0]

    def test_an_instrument_is_moved_to_the_top(self, bass_fx: Bridge):
        """末尾のままだと前段の FX に信号が来ず、**誰も気づかない**。"""
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", ["ReaEQ", "ReaComp"])
        result = _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaSynth")
        assert result["fx"][0]["is_instrument"] is True
        assert result["fx"][0]["moved_to_top"] is True
        assert result["fx"][0]["index"] == 0

    def test_an_explicit_position_is_respected_even_for_instruments(self, bass_fx: Bridge):
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ")
        result = _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaSynth", at=1)
        assert result["fx"][0]["moved_to_top"] is False
        assert result["fx"][0]["index"] == 1

    def test_effects_are_not_moved(self, bass_fx: Bridge):
        assert _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ")["fx"][0]["moved_to_top"] is False

    def test_insertion_stops_after_the_time_budget(self, bass_fx: Bridge):
        """個数では縛れない。ReaComp 8 個は ~16ms、Ozone 8 個は ~10 秒。"""
        result = _fx_run(
            bass_fx, fx_ops.add_fx, "Bass",
            ["Ozone 11", "Ozone 11", "Ozone 11", "ReaComp", "ReaEQ"],
        )
        assert result["count"] == 3, "3 秒を超えても挿し続けている"
        assert [s["fx"] for s in result["skipped"]] == ["ReaComp", "ReaEQ"]
        assert result["fx"][0]["elapsed_ms"] == pytest.approx(1300.0, rel=0.1)

    def test_the_first_one_is_always_inserted(self, bass_fx: Bridge):
        """打ち切りを先に見ると、1 個で 1.3 秒かかる Ozone が永久に挿せなくなる。"""
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", ["Ozone 11", "Ozone 11", "Ozone 11"])
        result = _fx_run(bass_fx, fx_ops.add_fx, "Bass", "Ozone 11")
        assert result["count"] == 1 and result["skipped"] == []

    def test_being_cut_short_is_not_an_error(self, bass_fx: Bridge):
        """エラーにすると「エラーなのに FX は増えている」部分適用になる。"""
        result = _fx_run(bass_fx, fx_ops.add_fx, "Bass", ["Ozone 11"] * 4)
        assert result["count"] == 3
        assert bass_fx.eval("_R.TrackFX_GetCount(_R.GetTrack(0, 0))") == 3

    def test_a_preset_is_applied(self, bass_fx: Bridge):
        result = _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ", preset="Classic")
        assert result["fx"][0]["preset"] == "Classic"

    def test_an_unknown_preset_leaves_nothing_behind(self, bass_fx: Bridge):
        """挿した後の失敗でも「エラー = 何も起きていない」を守る。"""
        message = _fx_error(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ", preset="No Such")
        assert "プリセット" in message
        assert bass_fx.eval("_R.TrackFX_GetCount(_R.GetTrack(0, 0))") == 0

    def test_a_bad_parameter_leaves_nothing_behind(self, bass_fx: Bridge):
        message = _fx_error(
            bass_fx, fx_ops.add_fx, "Bass", "ReaEQ", params={"nonexistent": 1}
        )
        assert "ありません" in message
        assert bass_fx.eval("_R.TrackFX_GetCount(_R.GetTrack(0, 0))") == 0

    def test_rollback_only_removes_what_this_call_inserted(self, bass_fx: Bridge):
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaComp")
        _fx_error(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ", preset="No Such")
        assert bass_fx.eval("_R.TrackFX_GetCount(_R.GetTrack(0, 0))") == 1

    def test_several_tracks_in_one_call(self, bass_fx: Bridge):
        bass_fx.add_track("Gtr")
        result = _fx_run(bass_fx, fx_ops.add_fx, ["Bass", "Gtr"], "ReaEQ")
        assert [f["track"] for f in result["fx"]] == ["Bass", "Gtr"]
        assert bass_fx.undo_blocks == ["MCP: add 2 fx"]

    def test_the_parameter_list_comes_back_for_small_plugins(self, bass_fx: Bridge):
        result = _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ")
        one = result["fx"][0]
        assert one["params_omitted"] is False
        names = _by_key(one["params"])
        assert names["freq_low_shelf"]["value"] == "100.0 Hz"
        assert names["bypass"]["name"] == "バイパス", "表示名がローカライズされていない"

    def test_huge_plugins_omit_the_list_instead_of_bursting_the_json(self, bass_fx: Bridge):
        """Ozone の 690 個を返しても LLM は読めない。候補検索に誘導する。"""
        one = _fx_run(bass_fx, fx_ops.add_fx, "Bass", "Ozone 11")["fx"][0]
        assert one["params_omitted"] is True
        assert one["param_count"] == 73
        assert "params" not in one

    def test_parameters_can_be_set_while_inserting(self, bass_fx: Bridge):
        """挿す → 有効化 → 周波数、が 1 往復・1 undo に畳めること。"""
        result = _fx_run(
            bass_fx, fx_ops.add_fx, "Bass", "ReaEQ",
            params={"high_pass_5_enabled": True, "freq_high_pass_5": "80Hz"},
        )
        applied = _by_key(result["fx"][0]["applied"])
        assert applied["high_pass_5_enabled"]["value"] == "Enabled"
        assert applied["freq_high_pass_5"]["value"] == "80.0 Hz"
        assert "effective" not in applied["freq_high_pass_5"]
        assert len(bass_fx.undo_blocks) == 1


class TestFxResolution:
    """FX の指し方。トラックと同じ作法にする。"""

    @pytest.fixture
    def chain(self, bass_fx: Bridge) -> Bridge:
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", ["ReaComp", "ReaEQ"])
        return bass_fx

    def test_by_partial_name(self, chain: Bridge):
        assert _fx_run(chain, fx_ops.set_fx, "Bass", "ReaEQ", enabled=False)["fx"][0][
            "index"
        ] == 1

    def test_by_index(self, chain: Bridge):
        assert _fx_run(chain, fx_ops.set_fx, "Bass", 0, enabled=False)["fx"][0][
            "name"
        ] == "VST: ReaComp (Cockos)"

    def test_by_guid(self, chain: Bridge):
        guid = _fx_run(chain, project_ops.project_state)["tracks"][0]["fx"][1]["guid"]
        assert _fx_run(chain, fx_ops.set_fx, "Bass", guid, enabled=False)["fx"][0][
            "name"
        ] == "VST: ReaEQ (Cockos)"

    def test_a_guid_survives_reordering(self, chain: Bridge):
        """index はずれるが GUID はずれない。**古い index は別の FX に当たって成功する。**"""
        guid = _fx_run(chain, project_ops.project_state)["tracks"][0]["fx"][1]["guid"]
        _fx_run(chain, fx_ops.set_fx, "Bass", guid, at=0)
        assert _fx_run(chain, fx_ops.set_fx, "Bass", guid, enabled=False)["fx"][0][
            "name"
        ] == "VST: ReaEQ (Cockos)"

    def test_a_stale_guid_fails_loudly(self, chain: Bridge):
        message = _fx_error(
            chain, fx_ops.set_fx, "Bass", "{DEADBEEF-0000-4000-A000-000000000000}",
            enabled=False,
        )
        assert "ありません" in message

    def test_two_of_the_same_fx_hand_out_guids(self, chain: Bridge):
        """同名では「もっと具体的な名前」が存在しない。取っ手を出さないと LLM が詰む。"""
        _fx_run(chain, fx_ops.add_fx, "Bass", "ReaEQ")
        message = _fx_error(chain, fx_ops.set_fx, "Bass", "ReaEQ", enabled=False)
        assert "guid で指定してください" in message
        for guid in [f["guid"] for f in
                     _fx_run(chain, project_ops.project_state)["tracks"][0]["fx"][1:]]:
            assert guid in message

    def test_a_missing_fx_lists_the_chain_and_points_at_add_fx(self, chain: Bridge):
        message = _fx_error(chain, fx_ops.set_fx, "Bass", "ReaVerb", enabled=False)
        assert "0:VST: ReaComp (Cockos)" in message and "1:VST: ReaEQ (Cockos)" in message
        assert "add_fx" in message

    def test_an_empty_chain_points_at_add_fx(self, bass_fx: Bridge):
        assert "add_fx" in _fx_error(bass_fx, fx_ops.set_fx, "Bass", "ReaEQ", enabled=False)

    def test_out_of_range_index(self, chain: Bridge):
        assert "範囲外" in _fx_error(chain, fx_ops.set_fx, "Bass", 9, enabled=False)


class TestFxParams:
    """値の設定。

    **生の値は使わない。** 表示値を目標にした二分探索だけで合わせる。
    探索できないパラメータは当てずっぽうで動かさず止まる。
    """

    @pytest.fixture
    def eq(self, bass_fx: Bridge) -> Bridge:
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ")
        return bass_fx

    def _set(self, bridge: Bridge, params, **kwargs) -> dict:
        result = _fx_run(bridge, fx_ops.set_fx, "Bass", 0, params=params, **kwargs)
        return _by_key(result["fx"][0]["params"])

    def test_the_binary_search_converges_on_the_display_value(self, eq: Bridge):
        """完了条件の中核。fake のカーブは対数なので 1 回では当たらない。"""
        row = self._set(eq, {"freq_high_pass_5": "80Hz"})["freq_high_pass_5"]
        assert row["value"] == "80.0 Hz"
        assert row["requested"] == "80Hz"
        assert 0.0 < row["normalized"] < 1.0

    @pytest.mark.parametrize("wanted,shown", [("500Hz", "500.0 Hz"), (2000, "2000.0 Hz")])
    def test_other_targets_converge_too(self, eq: Bridge, wanted, shown):
        assert self._set(eq, {"freq_low_shelf": wanted})["freq_low_shelf"]["value"] == shown

    def test_units_in_the_request_are_ignored(self, eq: Bridge):
        """プラグインが Hz と書くか kHz にするかはこちらでは決められない。"""
        assert self._set(eq, {"gain_low_shelf": "-6dB"})["gain_low_shelf"]["value"] == "-6.0 dB"

    def test_out_of_range_states_the_range(self, eq: Bridge):
        message = _fx_error(eq, fx_ops.set_fx, "Bass", 0, params={"freq_low_shelf": 80000})
        assert "20.0 Hz" in message and "24000.0 Hz" in message

    def test_a_non_monotonic_parameter_refuses_instead_of_guessing(self, bass_fx: Bridge):
        """Waves C1 の Ratio は 0.50 → 4.58 → -5.00 で折り返す。

        ここで "4:1" を二分探索すると**どちらの枝に落ちるかが初期区間まかせ**になる。
        当てずっぽうで動かすくらいなら止まる。
        """
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "C1 comp Mono")
        message = _fx_error(bass_fx, fx_ops.set_fx, "Bass", 0, params={"Ratio": "4.00"})
        assert "単調でない" in message
        assert "0.50:1" in message and "4.58:1" in message and "-5.00:1" in message
        assert "normalized=true" in message

    def test_an_empty_display_value_refuses(self, bass_fx: Bridge):
        """Waves C1 は 143 個中 130 個が空文字。二分探索が原理的に使えない。"""
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "C1 comp Mono")
        message = _fx_error(bass_fx, fx_ops.set_fx, "Bass", 0, params={"Graph 1": 0.5})
        assert "数値として読めない" in message and "normalized=true" in message

    def test_normalized_is_the_way_out(self, bass_fx: Bridge):
        """エラーが案内した道が実際に通ること。Waves では**これが主経路**になる。"""
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "C1 comp Mono")
        row = self._set(bass_fx, {"Ratio": 0.25}, normalized=True)["Ratio"]
        assert row["normalized"] == pytest.approx(0.25)
        assert row["value"] == "2.54:1"

    def test_a_non_numeric_parameter_refuses_but_takes_a_boolean(self, eq: Bridge):
        """bypass の表示は "normal" / "バイパス済"。数として読めないが on/off はできる。"""
        assert "数値として読めない" in _fx_error(
            eq, fx_ops.set_fx, "Bass", 0, params={"bypass": 3}
        )
        assert self._set(eq, {"bypass": True})["bypass"]["value"] == "バイパス済"

    def test_the_endpoint_display_value_can_be_named(self, eq: Bridge):
        assert self._set(eq, {"bypass": "normal"})["bypass"]["value"] == "normal"

    def test_an_unknown_word_lists_both_endpoints(self, eq: Bridge):
        message = _fx_error(eq, fx_ops.set_fx, "Bass", 0, params={"bypass": "maybe"})
        assert "normal" in message and "バイパス済" in message

    def test_minus_infinity_lands_on_the_endpoint(self, bass_fx: Bridge):
        """ReaComp の Threshold は x=0 で "-inf dB"。数として読めないが端は指せる。"""
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaComp")
        row = self._set(bass_fx, {"Threshold": "-inf dB"})["thresh"]
        assert row["value"] == "-inf dB" and row["normalized"] == 0.0

    def test_a_discrete_parameter_reports_what_it_actually_became(self, bass_fx: Bridge):
        """段が足りないだけならエラーにしない。要求と現実を並べて返す。"""
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaComp")
        row = self._set(bass_fx, {"Auto Make Up Gain": 0.4})["auto_make_up"]
        assert row["requested"] == "0.4" and row["value"] == "0"

    def test_the_symbolic_key_wins_over_the_localised_name(self, eq: Bridge):
        """表示名だけで照合していると、日本語環境では "バイパス" としか書けない。"""
        row = self._set(eq, {"bypass": True})["bypass"]
        assert row["name"] == "バイパス" and row["index"] == 16

    def test_the_localised_name_also_works(self, eq: Bridge):
        assert self._set(eq, {"バイパス": True})["bypass"]["value"] == "バイパス済"

    def test_third_party_parameters_have_no_key_but_match_by_name(self, bass_fx: Bridge):
        """ident が "2:2" のようなプラグインでは表示名が唯一の手掛かり。"""
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "Pro-Q 3")
        row = self._set(bass_fx, {"Band 2 Frequency": "1000Hz"})["Band 2 Frequency"]
        assert "key" not in row and row["value"] == "1000.0 Hz"

    def test_duplicate_names_point_at_the_index(self, bass_fx: Bridge):
        """Pro-Q 3 には同名が 130 組ある。パラメータに GUID は無いので逃げ道は index だけ。"""
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "Pro-Q 3")
        message = _fx_error(bass_fx, fx_ops.set_fx, "Bass", 0, params={"MIDI CC": 10})
        assert "index で指定してください" in message
        assert '{"4": 値}' in message, "使える書き方が示されていない"
        assert "4:MIDI CC" in message and "7:MIDI CC" in message

    @pytest.mark.parametrize("key", [4, "4"])
    def test_an_index_resolves_the_ambiguity(self, bass_fx: Bridge, key):
        """MCP の params は JSON なので、キーは "4" のような**文字列**で届く。"""
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "Pro-Q 3")
        assert self._set(bass_fx, {key: 0.0})["MIDI CC"]["index"] == 4

    def test_an_unknown_parameter_suggests_candidates(self, bass_fx: Bridge):
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "Pro-Q 3")
        message = _fx_error(
            bass_fx, fx_ops.set_fx, "Bass", 0, params={"cutoff frequency": 100}
        )
        assert "Band 1 Frequency" in message, "候補が出ていない"
        assert "Hz" in message, "候補に現在の表示値が付いていない"

    def test_parameters_are_applied_in_the_order_given(self, eq: Bridge):
        rows = _fx_run(
            eq, fx_ops.set_fx, "Bass", 0,
            params={"high_pass_5_enabled": True, "freq_high_pass_5": "80Hz"},
        )["fx"][0]["params"]
        assert [r["key"] for r in rows] == ["high_pass_5_enabled", "freq_high_pass_5"]


class TestParamsSharedWithReaper:
    """プラグイン自身のパラメータが REAPER 共通の bypass / wet / delta と同名のとき。

    ReaVerbate は 0:Wet（リバーブの Wet）と 9:Wet（REAPER 共通の Wet/Dry）を持つ。
    以前は "wet" が曖昧エラーになり、案内された index も文字列キーでは通らなかった。
    """

    @pytest.fixture
    def verb(self, bass_fx: Bridge) -> Bridge:
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaVerbate")
        return bass_fx

    def _row(self, bridge: Bridge, params) -> dict:
        return _fx_run(bridge, fx_ops.set_fx, "Bass", 0, params=params)["fx"][0]["params"][0]

    def test_the_name_picks_the_plugins_own_parameter(self, verb: Bridge):
        row = self._row(verb, {"wet": "-12 dB"})
        assert row["index"] == 0 and row["value"] == "-12.0 dB"

    def test_the_reaper_parameter_is_pointed_out(self, verb: Bridge):
        """黙って片方に寄せると、REAPER 側を動かしたかった人が気づけない。"""
        note = self._row(verb, {"wet": "-12 dB"})["note"]
        assert "9:Wet" in note and '{"9": 値}' in note

    def test_a_numeric_string_key_reaches_the_reaper_parameter(self, verb: Bridge):
        row = self._row(verb, {"9": "50%"})
        assert row["index"] == 9 and row["value"] == "50.0 %"
        assert "note" not in row

    def test_a_keyless_plugin_parameter_still_beats_the_reaper_key(self, bass_fx: Bridge):
        """サードパーティの Wet は key を持たない。key 一致だけで決めると REAPER 側に落ちる。"""
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "Plate Verb")
        row = self._row(bass_fx, {"wet": "50%"})
        assert row["index"] == 1 and "key" not in row

    def test_without_a_clash_wet_is_still_reapers(self, bass_fx: Bridge):
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ")
        row = self._row(bass_fx, {"wet": "50%"})
        assert row["index"] == 17 and "note" not in row

    @pytest.mark.parametrize("key,value,index", [("wet", "-12 dB", 0), ("9", "50%", 9)])
    def test_add_fx_resolves_the_same_way(self, bass_fx: Bridge, key, value, index):
        result = _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaVerbate", params={key: value})
        assert result["fx"][0]["applied"][0]["index"] == index


class TestReaEqBands:
    """ReaEQ の帯域の有効/無効。**完了条件そのもの。**

    挿したての ReaEQ はハイパス帯域が無効なので、80Hz に合わせても音は変わらない。
    成功が返り、表示値も 80.0 Hz。**耳でしか気づけない。**
    """

    @pytest.fixture
    def eq(self, bass_fx: Bridge) -> Bridge:
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ")
        return bass_fx

    def test_other_plugins_grow_nothing(self, bass_fx: Bridge):
        listed = _by_key(_fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaComp")["fx"][0]["params"])
        assert listed and not any(k.endswith("_enabled") for k in listed)

    def test_reaeq_grows_one_pseudo_parameter_per_band(self, bass_fx: Bridge):
        listed = _by_key(_fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ")["fx"][0]["params"])
        assert [k for k in listed if k.endswith("_enabled")] == [
            "low_shelf_enabled", "band_2_enabled", "band_3_enabled",
            "high_shelf_4_enabled", "high_pass_5_enabled",
        ]
        assert listed["high_pass_5_enabled"]["value"] == "Disabled"
        assert listed["low_shelf_enabled"]["value"] == "Enabled"

    def test_the_naming_matches_pro_q_3(self, bass_fx: Bridge):
        """あちらは `{"Band 1 Enabled": True}`。書き味を揃えると特例が 1 箇所に閉じる。"""
        listed = _by_key(_fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ")["fx"][0]["params"])
        assert listed["high_pass_5_enabled"]["name"] == "High Pass 5 Enabled"

    def test_setting_a_disabled_band_says_it_does_nothing(self, eq: Bridge):
        """**勝手に有効化はしない。黙ってもいない。**"""
        row = _by_key(
            _fx_run(eq, fx_ops.set_fx, "Bass", 0, params={"freq_high_pass_5": "80Hz"})["fx"][0][
                "params"
            ]
        )["freq_high_pass_5"]
        assert row["value"] == "80.0 Hz", "値そのものは正しく入っている"
        assert row["effective"] is False
        assert "high_pass_5_enabled" in row["note"]

    def test_nothing_was_enabled_behind_our_back(self, eq: Bridge):
        _fx_run(eq, fx_ops.set_fx, "Bass", 0, params={"freq_high_pass_5": "80Hz"})
        listed = _by_key(
            _fx_run(eq, fx_ops.add_fx, "Bass", "ReaEQ")["fx"][0]["params"]
        )
        assert listed["high_pass_5_enabled"]["value"] == "Disabled"

    def test_enabling_the_band_makes_the_setting_effective(self, eq: Bridge):
        """帯域を有効化してから 80Hz が通り、`effective` が消える。"""
        rows = _by_key(
            _fx_run(
                eq, fx_ops.set_fx, "Bass", 0,
                params={"high_pass_5_enabled": True, "freq_high_pass_5": "80Hz"},
            )["fx"][0]["params"]
        )
        assert rows["high_pass_5_enabled"]["value"] == "Enabled"
        assert rows["freq_high_pass_5"]["value"] == "80.0 Hz"
        assert "effective" not in rows["freq_high_pass_5"]

    def test_the_band_can_be_switched_off_again(self, eq: Bridge):
        rows = _by_key(
            _fx_run(eq, fx_ops.set_fx, "Bass", 0,
                    params={"low_shelf_enabled": False})["fx"][0]["params"]
        )
        assert rows["low_shelf_enabled"]["value"] == "Disabled"

    def test_an_enabled_band_carries_no_flag(self, eq: Bridge):
        row = _by_key(
            _fx_run(eq, fx_ops.set_fx, "Bass", 0,
                    params={"freq_low_shelf": "200Hz"})["fx"][0]["params"]
        )["freq_low_shelf"]
        assert "effective" not in row and "note" not in row

    def test_the_flag_is_only_for_reaeq(self, bass_fx: Bridge):
        """Pro-Q 3 は Band 1 Enabled が普通のパラメータなので LLM 自身が読める。"""
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "Pro-Q 3")
        row = _by_key(
            _fx_run(bass_fx, fx_ops.set_fx, "Bass", 0,
                    params={"Band 1 Frequency": "100Hz"})["fx"][0]["params"]
        )["Band 1 Frequency"]
        assert "effective" not in row

    def test_reading_never_instantiates_a_reaeq(self, bass_fx: Bridge):
        """`TrackFX_GetEQ(tr, true)` は ReaEQ を作ってしまう。読み取りで踏まないこと。"""
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaComp")
        _fx_run(bass_fx, project_ops.project_state)
        assert bass_fx.eval("_R.TrackFX_GetCount(_R.GetTrack(0, 0))") == 1


class TestReaEqGainScale:
    """ReaEQ の Gain は正規化値の目盛りで表示を引くと音とずれる（REAPER 7.62 実測）。

    FormatParamValueNormalized(x) は x を生値の線形位置として表示するのに、
    SetParamNormalized は非線形に対応させる。そのため挿したての ReaEQ が
    全 Gain を "6.0 dB" と報告し、"+5dB" を頼むと "5.0 dB" と返しながら
    実際には -1.0 dB になっていた（ドラムの High Shelf が上がらず下がった）。
    **確かめるのは返り値ではなく、REAPER の画面に出る値**（GetFormattedParamValue）。
    """

    REPRO = {
        "freq_low_shelf": "70Hz", "gain_low_shelf": "1dB",
        "freq_band_2": "350Hz", "gain_band_2": "-3dB",
        "freq_band_3": "3500Hz", "gain_band_3": "2dB",
        "freq_high_shelf_4": "8000Hz", "gain_high_shelf_4": "5dB",
        "global_gain": "-1dB",
    }

    @staticmethod
    def _on_screen(bridge: Bridge, index: int) -> float:
        return float(bridge.eval(
            f"select(2, _R.TrackFX_GetFormattedParamValue(_R.GetTrack(0, 0), 0, {index}, \"\"))"
        ))

    def test_the_fake_keeps_the_trap(self, bass_fx: Bridge):
        """fake が REAPER のずれを再現していなければ、以下のテストは何も守らない。"""
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ")
        shown = bass_fx.eval(
            "select(2, _R.TrackFX_FormatParamValueNormalized(_R.GetTrack(0, 0), 0, 1,"
            " _R.TrackFX_GetParamNormalized(_R.GetTrack(0, 0), 0, 1), \"\"))"
        )
        assert shown == "6.0 dB"
        assert self._on_screen(bass_fx, 1) == 0.0

    def test_a_fresh_reaeq_reports_zero_db_gains(self, bass_fx: Bridge):
        listed = _by_key(_fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ")["fx"][0]["params"])
        gains = {k: v["value"] for k, v in listed.items() if "gain" in k}
        assert len(gains) == 6
        assert set(gains.values()) == {"0.0 dB"}

    def test_the_requested_gain_is_the_gain_on_screen(self, bass_fx: Bridge):
        """不具合の再現手順そのもの。"""
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ")
        rows = _by_key(
            _fx_run(bass_fx, fx_ops.set_fx, "Bass", "ReaEQ", params=self.REPRO)["fx"][0]["params"]
        )
        for key, wanted in self.REPRO.items():
            number = float(wanted.rstrip("dBHz"))
            row = rows[key]
            assert float(row["value"].split()[0]) == pytest.approx(number, abs=0.05), key
            assert self._on_screen(bass_fx, row["index"]) == pytest.approx(number, abs=0.05), key

    def test_a_boost_is_a_boost(self, bass_fx: Bridge):
        """+5dB は 0 dB（正規化値 0.5）より上に書かれていなければならない。"""
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ")
        row = _by_key(
            _fx_run(bass_fx, fx_ops.set_fx, "Bass", "ReaEQ",
                    params={"gain_high_shelf_4": "5dB"})["fx"][0]["params"]
        )["gain_high_shelf_4"]
        assert row["normalized"] > 0.5
        assert row["value"] == "5.0 dB"

    def test_add_fx_params_take_the_same_path(self, bass_fx: Bridge):
        result = _fx_run(bass_fx, fx_ops.add_fx, "Bass", "ReaEQ", params={"gain_band_2": "-3dB"})
        row = _by_key(result["fx"][0]["applied"])["gain_band_2"]
        assert row["value"] == "-3.0 dB"
        assert self._on_screen(bass_fx, row["index"]) == pytest.approx(-3.0, abs=0.05)


class TestSetFxChain:
    """チェーンの操作（有効/無効・オフライン・並べ替え・削除）。"""

    @pytest.fixture
    def chain(self, bass_fx: Bridge) -> Bridge:
        _fx_run(bass_fx, fx_ops.add_fx, "Bass", ["ReaComp", "ReaEQ", "ReaDelay"])
        return bass_fx

    def test_enabled_is_the_key_the_model_already_read(self, chain: Bridge):
        """`get_project_state` が `enabled` を返しているので、同じ名前で書ける。"""
        assert _fx_run(chain, fx_ops.set_fx, "Bass", "ReaEQ", enabled=False)["fx"][0][
            "enabled"
        ] is False
        state = _fx_run(chain, project_ops.project_state)
        assert state["tracks"][0]["fx"][1]["enabled"] is False

    def test_offline(self, chain: Bridge):
        assert _fx_run(chain, fx_ops.set_fx, "Bass", "ReaEQ", offline=True)["fx"][0][
            "offline"
        ] is True

    def test_moving_within_the_chain(self, chain: Bridge):
        _fx_run(chain, fx_ops.set_fx, "Bass", "ReaEQ", at=0)
        state = _fx_run(chain, project_ops.project_state)
        assert [f["name"] for f in state["tracks"][0]["fx"]] == [
            "VST: ReaEQ (Cockos)", "VST: ReaComp (Cockos)", "VST: ReaDelay (Cockos)"
        ]

    def test_several_changes_are_one_undo_block(self, chain: Bridge):
        result = _fx_run(
            chain, fx_ops.set_fx, "Bass", "ReaEQ", enabled=False, offline=True,
            params={"freq_low_shelf": "200Hz"},
        )
        assert result["fx"][0]["changed"] == ["params", "enabled", "offline"]
        assert chain.undo_blocks[-1] == "MCP: set fx (params, enabled, offline)"

    def test_delete(self, chain: Bridge):
        result = _fx_run(chain, fx_ops.set_fx, "Bass", "ReaEQ", delete=True)
        assert result["count"] == 1
        assert result["deleted"][0]["name"] == "VST: ReaEQ (Cockos)"
        state = _fx_run(chain, project_ops.project_state)
        assert [f["name"] for f in state["tracks"][0]["fx"]] == [
            "VST: ReaComp (Cockos)", "VST: ReaDelay (Cockos)"
        ]

    def test_deleting_several_at_once(self, chain: Bridge):
        """前から消すと残りの index がずれる。後ろから消すこと。"""
        result = _fx_run(chain, fx_ops.set_fx, "Bass", [0, 1, 2], delete=True)
        assert result["count"] == 3
        assert chain.eval("_R.TrackFX_GetCount(_R.GetTrack(0, 0))") == 0

    def test_several_fx_in_one_call(self, chain: Bridge):
        result = _fx_run(chain, fx_ops.set_fx, "Bass", ["ReaComp", "ReaDelay"], enabled=False)
        assert result["count"] == 2
        assert len(chain.undo_blocks) == 2, "1 呼び出し = 1 undo になっていない"

    def test_the_same_fx_twice_is_handled_once(self, chain: Bridge):
        assert _fx_run(chain, fx_ops.set_fx, "Bass", ["ReaEQ", 1], enabled=False)["count"] == 1

    def test_an_unknown_preset_changes_nothing(self, chain: Bridge):
        """preset を先に当てるので、失敗しても他の設定は動いていない。"""
        _fx_error(chain, fx_ops.set_fx, "Bass", "ReaEQ", preset="No Such", enabled=False)
        state = _fx_run(chain, project_ops.project_state)
        assert state["tracks"][0]["fx"][1]["enabled"] is True


# ------------------------------------------------------------------- アイテム
#
# アイテム操作。特に「静かに間違える」経路:
#   * 存在しないファイルでもソース生成は成功する（長さ 0 でしか分からない）
#   * 生まれたてのアイテムは長さ 0 / LOOP 1（見えないか、中身が繰り返す）
#   * 範囲外の値は黙って通る（フェードはこちらで丸める）

MEDIA_DIR = "C:/projects/Test Project/Media"


def _item_run(bridge: Bridge, fn, *args, **kwargs) -> tuple[dict, str | None]:
    fake = FakeTransport()
    fn(fake, *args, **kwargs)
    obj = bridge.round_trip(fake.last_lua, fake.last_undo)
    assert obj["ok"] is True, obj.get("error")
    return obj["result"], fake.last_undo


def _item_error(bridge: Bridge, fn, *args, **kwargs) -> str:
    fake = FakeTransport()
    fn(fake, *args, **kwargs)
    obj = bridge.round_trip(fake.last_lua, fake.last_undo)
    assert obj["ok"] is False, f"失敗するはずが通った: {obj.get('result')}"
    return obj["error"]


@pytest.fixture
def studio(bridge: Bridge) -> Bridge:
    """Kick / Bass の 2 トラックと、読めるメディアファイルが 3 つある状態。"""
    bridge.add_track("Kick")
    bridge.add_track("Bass")
    bridge.add_media(f"{MEDIA_DIR}/kick.wav", length=2.0)
    bridge.add_media(f"{MEDIA_DIR}/snare.wav", length=0.5)
    bridge.add_media(f"{MEDIA_DIR}/loop.mid", length=1.0, is_qn=True)
    bridge.add_unreadable(f"{MEDIA_DIR}/notes.txt")
    return bridge


class TestAddItem:
    def test_places_a_file_at_the_source_length(self, studio: Bridge):
        result, undo = _item_run(
            studio, item_ops.add_item, "Kick", f"{MEDIA_DIR}/kick.wav", at="bar 2"
        )
        assert result["count"] == 1
        row = result["items"][0]
        assert row["created"] is True
        assert row["kind"] == "audio"
        assert row["position_mbt"] == "2.1.0"
        assert row["length"] == pytest.approx(2.0)
        assert row["source_length"] == pytest.approx(2.0)
        assert row["name"] == "kick.wav"      # take 名が空ならファイル名を出す
        assert undo == "MCP: add 1 item"

    def test_new_item_is_not_left_looping(self, studio: Bridge):
        """既定の B_LOOPSRC = 1 のままだと中身が黙って繰り返す。"""
        _item_run(studio, item_ops.add_item, "Kick", f"{MEDIA_DIR}/kick.wav", at="bar 1")
        item = _items(studio, _tracks(studio)[0])[0]
        assert item["B_LOOPSRC"] == 0
        assert item["D_LENGTH"] == pytest.approx(2.0)   # 長さ 0 のまま生まれない

    def test_longer_than_source_reports_tail_silence(self, studio: Bridge):
        result, _ = _item_run(
            studio, item_ops.add_item, "Kick", f"{MEDIA_DIR}/kick.wav",
            at="bar 1", length="4 bars",
        )
        row = result["items"][0]
        assert row["length"] == pytest.approx(8.0)
        assert row["tail_silence"] == pytest.approx(6.0)
        assert "repeats" not in row

    def test_loop_reports_repeats(self, studio: Bridge):
        result, _ = _item_run(
            studio, item_ops.add_item, "Kick", f"{MEDIA_DIR}/kick.wav",
            at="bar 1", length="4 bars", loop=True,
        )
        row = result["items"][0]
        assert row["loop"] is True
        assert row["repeats"] == pytest.approx(4.0)
        assert "tail_silence" not in row

    def test_several_files_are_placed_back_to_back(self, studio: Bridge):
        result, undo = _item_run(
            studio, item_ops.add_item, "Kick",
            [f"{MEDIA_DIR}/kick.wav", f"{MEDIA_DIR}/snare.wav", f"{MEDIA_DIR}/kick.wav"],
            at="bar 1",
        )
        assert [row["position"] for row in result["items"]] == pytest.approx([0.0, 2.0, 2.5])
        assert undo == "MCP: add 3 items"

    def test_same_file_to_several_tracks_in_one_undo(self, studio: Bridge):
        result, undo = _item_run(
            studio, item_ops.add_item, ["Kick", "Bass"], f"{MEDIA_DIR}/kick.wav", at="bar 1"
        )
        assert [row["track"] for row in result["items"]] == ["Kick", "Bass"]
        assert undo == "MCP: add 2 items"
        assert len(studio.undo_blocks) == 1

    def test_midi_source_length_is_converted_from_qn(self, studio: Bridge):
        """.mid のソース長は QN で返る。120bpm の 1 QN は 0.5 秒。"""
        result, _ = _item_run(
            studio, item_ops.add_item, "Kick", f"{MEDIA_DIR}/loop.mid", at="bar 1"
        )
        row = result["items"][0]
        assert row["kind"] == "midi"
        assert row["length"] == pytest.approx(0.5)

    def test_relative_path_is_resolved_against_the_project(self, studio: Bridge):
        result, _ = _item_run(studio, item_ops.add_item, "Kick", "kick.wav", at="bar 1")
        assert result["items"][0]["source"] == f"{MEDIA_DIR}/kick.wav"

    def test_missing_file_lists_candidates_and_places_nothing(self, studio: Bridge):
        message = _item_error(
            studio, item_ops.add_item, "Kick",
            [f"{MEDIA_DIR}/kick.wav", f"{MEDIA_DIR}/kik.wav"], at="bar 1",
        )
        assert "kik.wav" in message
        assert "kick.wav" in message          # 候補が出る
        # **1 本でも通らなければ 1 つも置かない**
        assert _items(studio, _tracks(studio)[0]) == []

    def test_a_relative_path_that_misses_still_lists_candidates(self, studio: Bridge):
        """候補はプロジェクトの Media フォルダから出す。

        相対パスは「Media → プロジェクト → 裸の名前」の順に試すので、
        最後に試した場所を基準にすると**フォルダが空になって候補が消える**。
        """
        message = _item_error(studio, item_ops.add_item, "Kick", "kik.wav", at="bar 1")
        assert "見つかりません" in message
        assert "kick.wav" in message

    def test_unreadable_file_is_refused(self, studio: Bridge):
        """存在はするがソース長 0。実機では黙って無音アイテムになる。"""
        message = _item_error(
            studio, item_ops.add_item, "Kick", f"{MEDIA_DIR}/notes.txt", at="bar 1"
        )
        assert "音として読めません" in message
        assert _items(studio, _tracks(studio)[0]) == []

    def test_same_source_at_the_same_spot_is_refused(self, studio: Bridge):
        _item_run(studio, item_ops.add_item, "Kick", f"{MEDIA_DIR}/kick.wav", at="bar 1")
        message = _item_error(
            studio, item_ops.add_item, "Kick", f"{MEDIA_DIR}/kick.wav", at="bar 1"
        )
        assert "既に同じファイル" in message
        assert len(_items(studio, _tracks(studio)[0])) == 1

    def test_a_different_file_may_overlap_but_is_reported(self, studio: Bridge):
        first, _ = _item_run(
            studio, item_ops.add_item, "Kick", f"{MEDIA_DIR}/kick.wav", at="bar 1"
        )
        result, _ = _item_run(
            studio, item_ops.add_item, "Kick", f"{MEDIA_DIR}/snare.wav", at="bar 1"
        )
        assert result["items"][0]["overlaps"] == [first["items"][0]["guid"]]

    def test_fades_and_gain_are_applied_in_the_same_call(self, studio: Bridge):
        result, undo = _item_run(
            studio, item_ops.add_item, "Kick", f"{MEDIA_DIR}/kick.wav",
            at="bar 1", fade_in=0.5, fade_out=0.25, gain="-6dB", name="Kick 1",
        )
        row = result["items"][0]
        assert row["fade_in"] == pytest.approx(0.5)
        assert row["fade_out"] == pytest.approx(0.25)
        assert row["volume_db"] == pytest.approx(-6.0, abs=0.01)
        assert row["name"] == "Kick 1"
        assert undo == "MCP: add 1 item"
        assert len(studio.undo_blocks) == 1

    def test_offset_trims_the_head(self, studio: Bridge):
        result, _ = _item_run(
            studio, item_ops.add_item, "Kick", f"{MEDIA_DIR}/kick.wav",
            at="bar 1", offset=0.5,
        )
        row = result["items"][0]
        assert row["offset"] == pytest.approx(0.5)
        assert row["content_length"] == pytest.approx(1.5)

    def test_at_defaults_to_the_edit_cursor(self, studio: Bridge):
        studio.fake.state.cursor = 4.0
        result, _ = _item_run(studio, item_ops.add_item, "Kick", f"{MEDIA_DIR}/kick.wav")
        assert result["items"][0]["position"] == pytest.approx(4.0)

    def test_writes_are_marked_dirty_for_undo(self, studio: Bridge):
        """MIDI での教訓。アイテムでは要らないが、保険として必ず通す。"""
        _item_run(studio, item_ops.add_item, "Kick", f"{MEDIA_DIR}/kick.wav", at="bar 1")
        assert studio.last_undo_block["items_dirtied"] >= 1


class TestListItems:
    @pytest.fixture
    def filled(self, studio: Bridge) -> Bridge:
        _item_run(
            studio, item_ops.add_item, "Kick",
            [f"{MEDIA_DIR}/kick.wav", f"{MEDIA_DIR}/snare.wav"], at="bar 1",
        )
        _item_run(studio, item_ops.add_item, "Bass", f"{MEDIA_DIR}/kick.wav", at="bar 5")
        return studio

    def test_lists_the_whole_project_when_nothing_is_given(self, filled: Bridge):
        result, undo = _item_run(filled, item_ops.list_items)
        assert result["count"] == 3
        assert result["total"] == 3
        assert result["truncated"] is False
        assert undo is None                  # 読み取りは undo ブロックを作らない
        assert [row["track"] for row in result["items"]] == ["Kick", "Kick", "Bass"]

    def test_defaults_are_left_out_and_changes_show_up(self, filled: Bridge):
        row = _item_run(filled, item_ops.list_items, "Bass")[0]["items"][0]
        for key in ("mute", "selected", "loop", "offset", "playrate", "pitch"):
            assert key not in row, f"{key} は既定なので出さない"
        assert row["volume_db"] == pytest.approx(0.0)
        assert "fade_in" in row and "fade_out" in row

        _item_run(filled, item_ops.edit_item, "Bass", mute=True, loop=True, offset=0.25)
        row = _item_run(filled, item_ops.list_items, "Bass")[0]["items"][0]
        assert row["mute"] is True
        assert row["loop"] is True
        assert row["offset"] == pytest.approx(0.25)

    def test_filters(self, filled: Bridge):
        assert _item_run(filled, item_ops.list_items, "Kick")[0]["count"] == 2
        assert _item_run(filled, item_ops.list_items, kind="midi")[0]["count"] == 0
        assert _item_run(filled, item_ops.list_items, kind="audio")[0]["count"] == 3
        assert _item_run(filled, item_ops.list_items, name="snare")[0]["count"] == 1
        # 範囲は「重なり」。bar 5 のアイテムだけが入る
        ranged = _item_run(filled, item_ops.list_items, range=["bar 5", "bar 9"])[0]
        assert [row["track"] for row in ranged["items"]] == ["Bass"]

    def test_limit_reports_the_total(self, filled: Bridge):
        result, _ = _item_run(filled, item_ops.list_items, limit=1)
        assert result["count"] == 1
        assert result["total"] == 3
        assert result["truncated"] is True

    def test_selected_only(self, filled: Bridge):
        target = _item_run(filled, item_ops.list_items, "Bass")[0]["items"][0]
        _item_run(filled, item_ops.edit_item, item=target["guid"], selected=True)
        result, _ = _item_run(filled, item_ops.list_items, selected=True)
        assert [row["guid"] for row in result["items"]] == [target["guid"]]

    def test_guid_can_be_looked_up_without_a_track(self, filled: Bridge):
        guid = _item_run(filled, item_ops.list_items, "Bass")[0]["items"][0]["guid"]
        result, _ = _item_run(filled, item_ops.list_items, item=guid)
        assert result["items"][0]["track"] == "Bass"

    def test_offline_source_is_not_called_missing(self, studio: Bridge):
        """REAPER が背面にあると素材は長さ 0 に見えるが、ファイルはある。"""
        track = studio.add_track("Offline")
        studio.add_media(f"{MEDIA_DIR}/off.wav", length=3.0)
        studio.add_audio_item(track, 0.0, 1.0, f"{MEDIA_DIR}/off.wav")
        studio.add_audio_item(track, 1.0, 1.0, studio.add_unreadable(f"{MEDIA_DIR}/bad.wav"))
        section = studio.add_audio_item(track, 2.0, 1.0, f"{MEDIA_DIR}/off.wav")
        section["takes"][1]["source"]["typ"] = "SECTION"
        studio.fake.go_background()
        good, bad, part = item_ops.list_items(BridgeTransport(studio), track="Offline")["items"]
        assert "missing" not in good and good["source_length"] == pytest.approx(3.0)
        assert bad["missing"] is True
        assert "missing" not in part and "source_length" not in part

    def test_missing_source_is_visible(self, studio: Bridge):
        """オフラインのアイテムは API では普通のアイテムと区別が付かない。"""
        studio.add_audio_item(_tracks(studio)[0], 0.0, 2.0, f"{MEDIA_DIR}/gone.wav")
        row = _item_run(studio, item_ops.list_items, "Kick")[0]["items"][0]
        assert row["missing"] is True

    def test_empty_and_midi_items_do_not_break_the_listing(self, studio: Bridge):
        track = _tracks(studio)[0]
        studio.fake.add_empty_item(track, 0.0, 1.0)
        studio.fake.add_midi_item(track, 4.0, 4.0)
        result, _ = _item_run(studio, item_ops.list_items, "Kick")
        kinds = [row["kind"] for row in result["items"]]
        assert kinds == ["empty", "midi"]
        assert result["items"][1]["note_count"] == 0


class TestEmptyItemsAndNotes:
    """file を省いた add_item は空アイテム（メモの札）を作る。メモは P_NOTES に書く。"""

    def test_notes_list_lays_items_end_to_end(self, studio: Bridge):
        result, undo = _item_run(
            studio, item_ops.add_item, "Kick", notes=["Em", "C", "D"], at="bar 2", length="1 bar"
        )
        rows = result["items"]
        assert [row["kind"] for row in rows] == ["empty"] * 3
        assert [row["notes"] for row in rows] == ["Em", "C", "D"]
        assert [row["position_mbt"] for row in rows] == ["2.1.0", "3.1.0", "4.1.0"]
        assert rows[2]["end_mbt"] == "5.1.0"
        assert undo == "MCP: add 3 empty items"

    def test_many_items_come_back_compact(self, studio: Bridge):
        """157 個のコード札で返り値が 5 万文字になり、読み手に届かなかった。"""
        count = item_ops.COMPACT_OVER + 1
        result, _ = _item_run(
            studio, item_ops.add_item, "Kick",
            notes=[f"c{i}" for i in range(count)], at="bar 1", length="1 bar",
        )
        assert result["compact"] is True
        assert result["count"] == count
        row = result["items"][-1]
        assert set(row) == {"guid", "track", "position_mbt", "end_mbt", "notes"}
        assert row["position_mbt"] == f"{count}.1.0"
        # 行を縮めても中身は普通に作られている
        listed = _item_run(studio, item_ops.list_items, "Kick", limit=1000)[0]
        assert listed["count"] == count and listed["items"][-1]["notes"] == f"c{count - 1}"

    def test_a_few_items_keep_the_full_rows(self, studio: Bridge):
        result, _ = _item_run(
            studio, item_ops.add_item, "Kick", notes=["Em", "C"], at="bar 1", length="1 bar"
        )
        assert "compact" not in result
        assert result["items"][0]["created"] is True

    def test_lengths_can_differ_per_item(self, studio: Bridge):
        result, _ = _item_run(
            studio, item_ops.add_item, "Kick",
            notes=["Em", "C"], at="bar 1", length=["2 bars", "1 bar"],
        )
        assert [row["position_mbt"] for row in result["items"]] == ["1.1.0", "3.1.0"]
        assert result["items"][1]["end_mbt"] == "4.1.0"

    def test_empty_item_is_not_left_at_zero_length(self, studio: Bridge):
        _item_run(studio, item_ops.add_item, "Kick", notes="memo", at="bar 1", length="1 bar")
        item = _items(studio, _tracks(studio)[0])[0]
        assert item["D_LENGTH"] > 0
        assert item["B_LOOPSRC"] == 0

    def test_length_is_required_without_a_file(self):
        with pytest.raises(ValueError, match="length"):
            item_ops.add_item(FakeTransport(), "Kick", notes="Em")

    def test_length_list_must_match_notes(self):
        with pytest.raises(ValueError, match="数が違います"):
            item_ops.add_item(
                FakeTransport(), "Kick", notes=["Em", "C"], length=["1 bar"], at="bar 1"
            )

    def test_take_attributes_are_refused_on_empty_items(self):
        with pytest.raises(ValueError, match="テイクが無い"):
            item_ops.add_item(
                FakeTransport(), "Kick", notes="Em", length="1 bar", name="x"
            )

    def test_lists_are_refused_with_a_file(self):
        with pytest.raises(TypeError, match="空アイテム"):
            item_ops.add_item(
                FakeTransport(), "Kick", f"{MEDIA_DIR}/kick.wav", notes=["a", "b"]
            )

    def test_edit_item_writes_and_clears_notes(self, studio: Bridge):
        _item_run(studio, item_ops.add_item, "Kick", f"{MEDIA_DIR}/kick.wav", at="bar 1")
        result, _ = _item_run(studio, item_ops.edit_item, "Kick", notes="take 3 が良い")
        assert result["items"][0]["notes"] == "take 3 が良い"
        assert result["items"][0]["changed"] == ["notes"]
        result, _ = _item_run(studio, item_ops.edit_item, "Kick", notes="")
        assert "notes" not in result["items"][0]

    def test_name_filter_also_searches_notes(self, studio: Bridge):
        _item_run(
            studio, item_ops.add_item, "Kick", notes=["Em", "Bm"], at="bar 1", length="1 bar"
        )
        result, _ = _item_run(studio, item_ops.list_items, "Kick", name="bm")
        assert [row["notes"] for row in result["items"]] == ["Bm"]


class TestEditItem:
    @pytest.fixture
    def placed(self, studio: Bridge) -> Bridge:
        _item_run(
            studio, item_ops.add_item, "Kick",
            [f"{MEDIA_DIR}/kick.wav", f"{MEDIA_DIR}/kick.wav"], at="bar 1", length="1 bar",
        )
        return studio

    def _rows(self, bridge: Bridge, track="Kick") -> list[dict]:
        return _item_run(bridge, item_ops.list_items, track)[0]["items"]

    def test_changes_several_attributes_in_one_undo(self, placed: Bridge):
        guid = self._rows(placed)[0]["guid"]
        result, undo = _item_run(
            placed, item_ops.edit_item, item=guid, gain="-6dB", fade_in=0.5, mute=True
        )
        row = result["items"][0]
        assert row["volume_db"] == pytest.approx(-6.0, abs=0.01)
        assert row["fade_in"] == pytest.approx(0.5)
        assert row["mute"] is True
        assert set(row["changed"]) == {"gain", "fade_in", "mute"}
        assert undo == "MCP: edit item (gain, fade_in, mute)"
        assert len(placed.undo_blocks) == 2   # add + edit

    def test_track_only_hits_every_item_on_it(self, placed: Bridge):
        result, _ = _item_run(placed, item_ops.edit_item, "Kick", gain="-3dB")
        assert result["count"] == 2
        assert all(row["volume_db"] == pytest.approx(-3.0, abs=0.01) for row in result["items"])

    def test_fade_longer_than_the_item_is_clamped_and_reported(self, placed: Bridge):
        guid = self._rows(placed)[0]["guid"]
        result, _ = _item_run(placed, item_ops.edit_item, item=guid, fade_in="4 bars")
        row = result["items"][0]
        assert row["fade_in"] == pytest.approx(2.0)        # アイテムの長さ
        assert row["clamped"][0]["field"] == "fade_in"
        assert row["clamped"][0]["requested"] == pytest.approx(8.0)

    def test_relative_moves_every_item_by_the_same_amount(self, placed: Bridge):
        before = [row["position"] for row in self._rows(placed)]
        _item_run(placed, item_ops.edit_item, "Kick", position="1 bar", relative=True)
        after = [row["position"] for row in self._rows(placed)]
        assert after == pytest.approx([p + 2.0 for p in before])

        _item_run(placed, item_ops.edit_item, "Kick", position="-1 bar", relative=True)
        assert [row["position"] for row in self._rows(placed)] == pytest.approx(before)

    def test_index_is_the_one_after_every_item_moved(self, placed: Bridge):
        """返り値の index は「動かし終えた後」の並び。

        先頭のアイテムを後ろのアイテムより先へ動かすと、途中の状態では並びが
        入れ替わっている。そこで index を読むと、list_items と食い違う値を返す。
        """
        result, _ = _item_run(
            placed, item_ops.edit_item, "Kick", position="2 bars", relative=True
        )
        listed = {row["guid"]: row["index"] for row in self._rows(placed)}
        assert [row["index"] for row in result["items"]] == [
            listed[row["guid"]] for row in result["items"]
        ]

    def test_relative_gain_is_added(self, placed: Bridge):
        guid = self._rows(placed)[0]["guid"]
        _item_run(placed, item_ops.edit_item, item=guid, gain="-6dB")
        result, _ = _item_run(
            placed, item_ops.edit_item, item=guid, gain="-3dB", relative=True
        )
        assert result["items"][0]["volume_db"] == pytest.approx(-9.0, abs=0.01)

    def test_relative_is_not_applied_twice_to_the_same_item(self, placed: Bridge):
        """guid と index で同じアイテムを 2 回指しても 1 回しか効かない。"""
        guid = self._rows(placed)[0]["guid"]
        result, _ = _item_run(
            placed, item_ops.edit_item, "Kick", [guid, 0], gain="-6dB", relative=True
        )
        assert result["count"] == 1
        assert result["items"][0]["volume_db"] == pytest.approx(-6.0, abs=0.01)

    def test_moving_to_another_track_keeps_the_guid(self, placed: Bridge):
        guid = self._rows(placed)[0]["guid"]
        result, _ = _item_run(placed, item_ops.edit_item, item=guid, to_track="Bass")
        row = result["items"][0]
        assert row["track"] == "Bass"
        assert row["guid"] == guid
        assert "track" in row["changed"]

    def test_selected_items_can_be_targeted(self, placed: Bridge):
        guid = self._rows(placed)[1]["guid"]
        _item_run(placed, item_ops.edit_item, item=guid, selected=True)
        result, _ = _item_run(placed, item_ops.edit_item, item="selected", gain="-6dB")
        assert [row["guid"] for row in result["items"]] == [guid]

    def test_nothing_selected_says_what_to_do(self, placed: Bridge):
        message = _item_error(placed, item_ops.edit_item, item="selected", gain="-6dB")
        assert "選択されているアイテムがありません" in message
        assert "guid" in message

    def test_unknown_guid_fails_instead_of_hitting_another_item(self, placed: Bridge):
        message = _item_error(
            placed, item_ops.edit_item,
            item="{00000000-0000-4000-A000-000000000000}", gain="-6dB",
        )
        assert "ありません" in message
        assert "list_items" in message

    def test_index_out_of_range_lists_what_is_there(self, placed: Bridge):
        message = _item_error(placed, item_ops.edit_item, "Kick", 9, gain="-6dB")
        assert "範囲外" in message
        assert "(0..1)" in message

    def test_empty_item_refuses_take_attributes(self, studio: Bridge):
        studio.fake.add_empty_item(_tracks(studio)[0], 0.0, 1.0)
        message = _item_error(studio, item_ops.edit_item, "Kick", 0, playrate=2.0)
        assert "テイクが無い" in message


class TestSplitAndDelete:
    @pytest.fixture
    def placed(self, studio: Bridge) -> Bridge:
        _item_run(
            studio, item_ops.add_item, "Kick", f"{MEDIA_DIR}/kick.wav",
            at="bar 1", length="4 bars",
        )
        return studio

    def test_split_returns_both_halves(self, placed: Bridge):
        result, undo = _item_run(placed, item_ops.edit_item, "Kick", split="bar 3")
        assert result["count"] == 2
        left, right = result["items"]
        assert left["length"] == pytest.approx(4.0)
        assert right["position"] == pytest.approx(4.0)
        assert right["created"] is True
        assert right["split_from"] == left["guid"]
        assert right["guid"] != left["guid"]
        # 分割点には 10ms のフェードが自動で付く（実測）
        assert left["fade_out"] == pytest.approx(0.01)
        assert right["fade_in"] == pytest.approx(0.01)
        # 右のテイクはソースの中を進んでいる
        assert right["offset"] == pytest.approx(4.0)
        assert undo == "MCP: split items"

    def test_split_outside_the_item_is_skipped_with_a_reason(self, placed: Bridge):
        result, _ = _item_run(placed, item_ops.edit_item, "Kick", split="bar 9")
        assert result["count"] == 0
        assert len(result["skipped"]) == 1
        assert "の中にありません" in result["skipped"][0]["reason"]
        assert len(_items(placed, _tracks(placed)[0])) == 1

    def test_split_hits_only_the_items_that_contain_the_position(self, placed: Bridge):
        _item_run(
            placed, item_ops.add_item, "Kick", f"{MEDIA_DIR}/snare.wav", at="bar 9"
        )
        result, _ = _item_run(placed, item_ops.edit_item, "Kick", split="bar 3")
        assert result["count"] == 2          # 割れたのは 1 つ（左右で 2 行）
        assert len(result["skipped"]) == 1

    def test_delete_returns_what_was_removed(self, placed: Bridge):
        result, undo = _item_run(placed, item_ops.edit_item, "Kick", delete=True)
        assert result["count"] == 1
        assert result["deleted"][0]["kind"] == "audio"
        assert _items(placed, _tracks(placed)[0]) == []
        assert undo == "MCP: delete items"


# ---------------------------------------------------------------- automation


def _envelopes(bridge: Bridge, track) -> list:
    envs = track["envelopes"]
    if envs is None:
        return []
    return [envs[i] for i in range(1, len(envs) + 1)]


def _points(env) -> list:
    pts = env["points"]
    return [pts[i] for i in range(1, len(pts) + 1)]


class TestWriteAutomation:
    """write_automation を fake REAPER 上で実行する。"""

    def _write(self, bridge: Bridge, *args, **kwargs):
        fake = FakeTransport()
        automation_ops.write_automation(fake, *args, **kwargs)
        obj = bridge.round_trip(fake.last_lua, fake.last_undo)
        assert obj["ok"] is True, obj.get("error")
        return obj["result"], fake.last_undo

    @pytest.fixture
    def bass(self, bridge: Bridge) -> Bridge:
        bridge.add_track("Kick")
        bridge.add_track("Bass", vol=0.5)
        return bridge

    def test_creates_the_envelope_when_missing(self, bass: Bridge):
        result, undo = self._write(
            bass, "Bass",
            [{"at": "bar 1", "value": "0dB"}, {"at": "bar 3", "value": "-6dB"}],
        )
        row = result["tracks"][0]
        assert row["created"] is True
        assert row["envelope"] == "Volume"
        assert row["active"] is True and row["visible"] is True
        assert undo == "MCP: write 2 volume points"

        envs = _envelopes(bass, _tracks(bass)[1])
        assert len(envs) == 1
        assert _envelopes(bass, _tracks(bass)[0]) == [], "他のトラックには生えない"

    def test_values_are_scaled_not_raw(self, bass: Bridge):
        """生の値をそのまま入れると -150dB になる。"""
        self._write(bass, "Bass", [{"at": 1.0, "value": "-6dB"}])

        env = _envelopes(bass, _tracks(bass)[1])[0]
        written = [p for p in _points(env) if abs(p["time"] - 1.0) < 1e-9][0]
        assert written["value"] > 500, "フェーダースケーリングが掛かっていない"
        assert abs(written["value"] - 0.5011872336) > 1.0, "生の値が入っている"

    def test_points_come_back_as_display_values(self, bass: Bridge):
        result, _ = self._write(
            bass, "Bass",
            [{"at": "bar 1", "value": "0dB"}, {"at": "bar 2", "value": "-6dB"}],
        )
        assert [p["value"] for p in result["tracks"][0]["points"]] == ["0.00dB", "-6.00dB"]
        assert [p["at"] for p in result["tracks"][0]["points"]] == ["1.1.0", "2.1.0"]

    def test_points_are_sorted_even_when_written_out_of_order(self, bass: Bridge):
        """InsertEnvelopePoint は挿入順のまま。末尾で 1 回ソートする。"""
        self._write(
            bass, "Bass",
            [{"at": "bar 5", "value": "-3dB"}, {"at": "bar 2", "value": "-6dB"},
             {"at": "bar 3", "value": "0dB"}],
        )
        env = _envelopes(bass, _tracks(bass)[1])[0]
        times = [p["time"] for p in _points(env)]
        assert times == sorted(times)

    def test_replace_only_clears_the_written_span(self, bass: Bridge):
        self._write(
            bass, "Bass",
            [{"at": "bar 1", "value": "0dB"}, {"at": "bar 9", "value": "-6dB"}],
        )
        self._write(bass, "Bass", [{"at": "bar 5", "value": "-12dB"}])

        env = _envelopes(bass, _tracks(bass)[1])[0]
        times = [round(p["time"], 3) for p in _points(env)]
        assert 16.0 in times, "範囲外（bar 9）のポイントまで消えている"
        assert len([t for t in times if abs(t - 8.0) < 1e-6]) == 1

    def test_replace_with_an_explicit_range_clears_more(self, bass: Bridge):
        self._write(
            bass, "Bass",
            [{"at": "bar 1", "value": "0dB"}, {"at": "bar 3", "value": "-6dB"},
             {"at": "bar 5", "value": "-12dB"}],
        )
        self._write(
            bass, "Bass", [{"at": "bar 7", "value": "0dB"}], range=["bar 1", "bar 9"]
        )
        env = _envelopes(bass, _tracks(bass)[1])[0]
        assert len(_points(env)) == 1

    def test_merge_keeps_existing_points(self, bass: Bridge):
        self._write(bass, "Bass", [{"at": "bar 3", "value": "-6dB"}])
        self._write(bass, "Bass", [{"at": "bar 3", "value": "0dB"}], mode="merge")

        env = _envelopes(bass, _tracks(bass)[1])[0]
        at_bar3 = [p for p in _points(env) if abs(p["time"] - 4.0) < 1e-6]
        assert len(at_bar3) == 2, "merge なのに既存のポイントが消えている"

    def test_hidden_envelope_is_shown_again(self, bass: Bridge):
        self._write(bass, "Bass", [{"at": "bar 1", "value": "0dB"}])
        env = _envelopes(bass, _tracks(bass)[1])[0]
        env["vis"] = 0  # ユーザーが畳んだ状態

        result, _ = self._write(bass, "Bass", [{"at": "bar 2", "value": "-6dB"}])
        row = result["tracks"][0]
        assert row["created"] is False and row["shown"] is True
        assert row["visible"] is True
        assert int(env["vis"]) == 1

    def test_selection_is_restored(self, bass: Bridge):
        """エンベロープを作るアクションは選択トラックに効く。"""
        tracks = _tracks(bass)
        tracks[0]["selected"] = True
        tracks[1]["selected"] = False

        self._write(bass, "Bass", [{"at": "bar 1", "value": "-6dB"}])

        assert tracks[0]["selected"] is True, "選択が戻っていない"
        assert tracks[1]["selected"] is False, "書き込み対象が選択されたままになっている"

    def test_pan_and_mute_envelopes(self, bass: Bridge):
        result, undo = self._write(
            bass, "Bass", [{"at": "bar 1", "value": "L50"}], envelope="pan"
        )
        assert result["tracks"][0]["envelope"] == "Pan"
        assert result["tracks"][0]["points"][-1]["value"] == "50%L"
        assert undo == "MCP: write 1 pan points"

        result, _ = self._write(
            bass, "Bass", [{"at": "bar 2", "value": True}], envelope="mute"
        )
        assert result["tracks"][0]["envelope"] == "Mute"
        # 実機はここだけローカライズされた文字列を返す（値 1 は "UNMUTE"）
        assert result["tracks"][0]["points"][-1]["value"] == "ミュート"

    def test_shape_is_carried_through(self, bass: Bridge):
        self._write(
            bass, "Bass",
            [{"at": "bar 1", "value": "0dB", "shape": "square"},
             {"at": "bar 2", "value": "-6dB", "shape": 5}],
        )
        env = _envelopes(bass, _tracks(bass)[1])[0]
        shapes = {round(p["time"], 3): int(p["shape"]) for p in _points(env)}
        assert shapes[0.0] == 1
        assert shapes[2.0] == 5

    def test_multiple_tracks_in_one_undo(self, bass: Bridge):
        result, undo = self._write(
            bass, ["Kick", "Bass"], [{"at": "bar 1", "value": "-6dB"}]
        )
        assert len(result["tracks"]) == 2
        assert undo == "MCP: write 1 volume points x2"
        assert bass.undo_blocks == ["MCP: write 1 volume points x2"]
        assert bass.open_undo == 0

    def test_inactive_envelope_is_reported(self, bass: Bridge):
        self._write(bass, "Bass", [{"at": "bar 1", "value": "0dB"}])
        _envelopes(bass, _tracks(bass)[1])[0]["act"] = 0

        result, _ = self._write(bass, "Bass", [{"at": "bar 2", "value": "-6dB"}])
        assert result["tracks"][0]["active"] is False, "効いていないことが返っていない"

    def test_rejects_raw_internal_values(self, bass: Bridge):
        with pytest.raises(ValueError, match="value"):
            automation_ops.write_automation(
                FakeTransport(), "Bass", [{"at": "bar 1", "value": True}]
            )

    def test_rejects_unknown_keys(self, bass: Bridge):
        with pytest.raises(ValueError, match="知らないキー"):
            automation_ops.write_automation(
                FakeTransport(), "Bass", [{"at": "bar 1", "value": "0dB", "vel": 96}]
            )

    def test_rejects_range_with_merge(self, bass: Bridge):
        with pytest.raises(ValueError, match="replace"):
            automation_ops.write_automation(
                FakeTransport(), "Bass", [{"at": "bar 1", "value": "0dB"}],
                mode="merge", range=["bar 1", "bar 2"],
            )


# ------------------------------------------------------------------- render


class BridgeTransport(Transport):
    """ops を fake REAPER の上でそのまま走らせるための Transport。

    `render` は 1 ツールで 3 往復する。
    FakeTransport では「最後の Lua」しか見られないので、経路ごと通す。
    """

    def __init__(self, bridge: Bridge) -> None:
        self.bridge = bridge
        self.calls: list[dict] = []

    def call(self, lua: str, *, undo: str | None = None, timeout: float | None = None):
        self.calls.append({"lua": lua, "undo": undo, "timeout": timeout})
        obj = self.bridge.round_trip(lua, undo)
        if not obj["ok"]:
            raise LuaError(obj["error"])
        return obj["result"]

    def is_alive(self) -> bool:
        return True


def test_project_switch_guards(bridge: Bridge, tmp_path: Path):
    tr = BridgeTransport(bridge)
    target = tmp_path / "曲.rpp"
    target.touch()
    bridge.fake.state.dirty = True
    for action, path in [("new", None), ("open", str(target))]:
        with pytest.raises(LuaError, match="未保存の変更"):
            project_ops.project(tr, action, path=path)
    bridge.fake.state.project_path = ""
    with pytest.raises(LuaError, match="save_as"):
        project_ops.project(tr, "save")
    assert len(tr.calls) == 3
    assert not bridge.undo_blocks


def test_project_save_and_reopen(bridge: Bridge, tmp_path: Path):
    tr = BridgeTransport(bridge)
    target = tmp_path / "曲.rpp"
    state = bridge.fake.state
    api = bridge.rt.globals().reaper

    def save_as(proj, path, flags):
        assert flags == 8 and path == str(target)
        target.touch()
        state.project_path = path
        state.dirty = False

    api.Main_SaveProjectEx = save_as
    api.Main_SaveProject = lambda proj, prompt: setattr(state, "dirty", False)
    api.Main_OnCommand = lambda cmd, flag: setattr(state, "project_path", "")
    api.Main_openProject = lambda path: setattr(state, "project_path", path.removeprefix("noprompt:"))
    assert project_ops.project(tr, "save_as", path=str(target))["saved"]
    state.dirty = True
    assert not project_ops.project(tr, "save")["dirty"]
    assert not project_ops.project(tr, "new")["path"]
    assert project_ops.project(tr, "open", path=str(target))["path"] == str(target)
    assert len(tr.calls) == 4
    assert not bridge.undo_blocks


class TestProjectTabs:
    @pytest.fixture
    def tabs(self, bridge: Bridge) -> Bridge:
        bridge.fake.state.tabs = bridge.rt.execute(r"""
            return {
              { name = "song.rpp", path = "D:\\music\\song.rpp", dirty = true },
              { name = "song mix.rpp", path = "D:\\music\\song mix.rpp", dirty = false },
              { name = "", path = "", dirty = false },
              { name = "", path = "", dirty = false },
            }""")
        bridge.fake.state.active_tab = 1
        return bridge

    def test_lists_every_tab(self, tabs: Bridge):
        got = project_ops.project(BridgeTransport(tabs), "tabs")["tabs"]
        assert [t["index"] for t in got] == [0, 1, 2, 3]
        assert [t["active"] for t in got] == [True, False, False, False]
        assert [t["dirty"] for t in got] == [True, False, False, False]
        assert got[1]["path"] == "D:\\music\\song mix.rpp"
        assert len({t["id"] for t in got}) == 4
        assert tabs.fake.state.active_tab == 1

    @pytest.mark.parametrize(
        "tab, index",
        [(1, 1), ("song mix", 1), ("MIX", 1), ("d:/music/SONG MIX.rpp", 1),
         ("song", 0), ("song.rpp", 0)],
    )
    def test_switches_and_stays(self, tabs: Bridge, tab, index):
        got = project_ops.project(BridgeTransport(tabs), "switch", tab=tab)
        assert got["switched"] is (index != 0)
        assert [t["index"] for t in got["tabs"] if t["active"]] == [index]
        assert tabs.fake.state.active_tab == index + 1
        assert not tabs.undo_blocks

    def test_unsaved_tabs_are_reachable_by_id(self, tabs: Bridge):
        tr = BridgeTransport(tabs)
        wanted = project_ops.project(tr, "tabs")["tabs"][3]["id"]
        project_ops.project(tr, "switch", tab=wanted)
        assert tabs.fake.state.active_tab == 4

    @pytest.mark.parametrize(
        "tab, message", [("so", "複数のタブ"), ("nothing", "見つかりません"), (9, "見つかりません")]
    )
    def test_never_guesses(self, tabs: Bridge, tab, message):
        with pytest.raises(LuaError, match=message):
            project_ops.project(BridgeTransport(tabs), "switch", tab=tab)
        assert tabs.fake.state.active_tab == 1

    def test_failed_switch_is_reported(self, tabs: Bridge):
        tabs.rt.globals().reaper.SelectProjectInstance = lambda proj: None
        with pytest.raises(LuaError, match="確認できません"):
            project_ops.project(BridgeTransport(tabs), "switch", tab=1)


class TestRender:
    """render を fake REAPER 上で実行する。"""

    @pytest.fixture
    def studio(self, bridge: Bridge, tmp_path: Path) -> tuple[Bridge, Path]:
        track = bridge.add_track("Kick")
        bridge.add_media(f"{MEDIA_DIR}/kick.wav", length=4.0)
        bridge.add_audio_item(track, 0.0, 4.0, f"{MEDIA_DIR}/kick.wav")
        out = tmp_path / "out"
        return bridge, out

    def _render(self, bridge: Bridge, *args, **kwargs):
        tr = BridgeTransport(bridge)
        return render_ops.render(tr, *args, **kwargs), tr

    def test_writes_the_file_it_was_asked_for(self, studio):
        bridge, out = studio
        result, tr = self._render(bridge, str(out / "song.wav"))

        assert Path(result["file"]) == out / "song.wav"
        assert (out / "song.wav").is_file()
        assert result["bytes"] > 0
        assert result["seconds"] == pytest.approx(4.0)
        assert result["bounds"] == "project"
        assert result["overwritten"] is False
        assert len(tr.calls) == 3, "解決 / 照合 / 実行の 3 往復"
        assert [c["undo"] for c in tr.calls] == [None, None, None], (
            "render は undo ブロックを作らない"
        )

    def test_render_settings_are_borrowed_and_returned(self, studio):
        """レンダ設定は undo で戻らない。触ったら返す。"""
        bridge, out = studio
        keys = ("RENDER_FILE", "RENDER_PATTERN", "RENDER_BOUNDSFLAG",
                "RENDER_STARTPOS", "RENDER_ENDPOS")
        before = {k: bridge.render_settings[k] for k in keys}

        self._render(bridge, str(out / "song.wav"))

        assert {k: bridge.render_settings[k] for k in keys} == before
        assert int(bridge.render_settings["renders"]) == 1

    @pytest.mark.parametrize("stems", [None, ["Kick"]])
    def test_background_reaper_does_not_render_silence(self, studio, stems):
        """REAPER が背面にあると素材がオフラインで、本物は黙って無音を書く。"""
        bridge, out = studio
        bridge.fake.go_background()
        result, tr = self._render(bridge, str(out / "x"), stems=stems)
        assert int(bridge.fake.state.offline_at_render) == 0
        assert "warnings" not in result
        assert len(tr.calls) == 3, "往復は増やさない"

    def test_media_the_user_took_offline_is_left_alone_and_reported(self, studio):
        """設定がオフなら、オフラインは利用者の意図。戻さずに知らせる。"""
        bridge, out = studio
        bridge.fake.go_background("0")
        result, _ = self._render(bridge, str(out / "song.wav"))
        assert int(bridge.fake.state.offline_at_render) == 1
        assert "kick.wav" in result["warnings"][0]

    def test_unreadable_media_is_reported_but_muted_is_not(self, studio):
        bridge, out = studio
        track = _tracks(bridge)[0]
        item = bridge.add_audio_item(track, 4.0, 1.0, bridge.add_unreadable(f"{MEDIA_DIR}/broken.wav"))
        result, _ = self._render(bridge, str(out / "a.wav"))
        assert "broken.wav" in result["warnings"][0] and "kick.wav" not in result["warnings"][0]
        item["B_MUTE"] = 1
        result, _ = self._render(bridge, str(out / "b.wav"))
        assert "warnings" not in result

    def test_existing_file_is_refused_without_overwrite(self, studio):
        bridge, out = studio
        out.mkdir(parents=True, exist_ok=True)
        (out / "song.wav").write_bytes(b"previous")

        with pytest.raises(ValueError, match="overwrite=true"):
            self._render(bridge, str(out / "song.wav"))

        assert (out / "song.wav").read_bytes() == b"previous", "消してしまっている"
        assert int(bridge.render_settings["renders"]) == 0, "レンダを走らせてしまっている"

    def test_overwrite_deletes_the_file_before_rendering(self, studio):
        """REAPER に上書きさせると確認ダイアログで固まる。先に消す。"""
        bridge, out = studio
        out.mkdir(parents=True, exist_ok=True)
        (out / "song.wav").write_bytes(b"previous")

        result, _ = self._render(bridge, str(out / "song.wav"), overwrite=True)
        assert result["overwritten"] is True
        assert (out / "song.wav").read_bytes() != b"previous"

    def test_relative_path_resolves_against_the_project_folder(self, bridge: Bridge, tmp_path):
        project = tmp_path / "proj"
        (project / "Media").mkdir(parents=True)
        bridge.fake.state.project_media = str(project / "Media").replace("\\", "/")
        bridge.add_track("Kick")

        result, _ = self._render(bridge, "mix/song.wav")
        assert Path(result["file"]).parent == project / "mix"
        assert Path(result["file"]).is_file()

    def test_bounds_time_selection(self, studio):
        bridge, out = studio
        bridge.fake.state.time_selection[1] = 0.0
        bridge.fake.state.time_selection[2] = 5.0

        result, _ = self._render(bridge, str(out / "tsel.wav"), bounds="time_selection")
        assert result["seconds"] == pytest.approx(5.0)
        assert result["bounds"] == "time_selection"

    def test_empty_time_selection_is_refused(self, studio):
        bridge, out = studio
        bridge.fake.state.time_selection[1] = 0.0
        bridge.fake.state.time_selection[2] = 0.0

        with pytest.raises(LuaError, match="時間選択が空です"):
            self._render(bridge, str(out / "tsel.wav"), bounds="time_selection")

    def test_bounds_span_uses_the_position_grammar(self, studio):
        bridge, out = studio
        result, _ = self._render(
            bridge, str(out / "span.wav"), bounds=["bar 1", "bar 3"]
        )
        assert result["seconds"] == pytest.approx(4.0)  # 120bpm 4/4 で 2 小節
        assert result["range"] == [pytest.approx(0.0), pytest.approx(4.0)]

    def test_extension_comes_from_the_project_settings(self, studio):
        """出力フォーマットはプロジェクト設定。Python は拡張子を決めつけない。"""
        bridge, out = studio
        bridge.fake.set_render_ext("mp3")

        result, _ = self._render(bridge, str(out / "noext"))
        assert Path(result["file"]).name == "noext.mp3"
        assert Path(result["file"]).is_file()

    def test_stops_when_the_format_does_not_match_the_extension(self, studio):
        """mp3 設定で "song.wav" と言われたら、黙って別名で書かない。"""
        bridge, out = studio
        bridge.fake.set_render_ext("mp3")

        with pytest.raises(ValueError, match="指定した場所ではありません"):
            self._render(bridge, str(out / "song.wav"))
        assert int(bridge.render_settings["renders"]) == 0

    def test_wildcards_in_the_name_are_refused(self, studio):
        bridge, out = studio
        with pytest.raises(ValueError, match=r"ワイルドカード"):
            self._render(bridge, str(out / "$project.wav"))

    def test_semicolon_in_the_name_is_refused(self, studio):
        bridge, out = studio
        with pytest.raises(ValueError, match="区切り文字"):
            self._render(bridge, str(out / "a;b.wav"))

    def test_directory_is_created(self, studio):
        bridge, out = studio
        deep = out / "a" / "b"
        result, _ = self._render(bridge, str(deep / "song.wav"))
        assert Path(result["file"]).is_file()
        assert deep.is_dir()

    # ---- ステム・リージョン

    @pytest.fixture
    def band(self, studio):
        bridge, out = studio
        bridge.add_track("Bass")
        bridge.add_track("Vocal", selected=True)  # 利用者の選択。終わったら戻っていること
        bridge.eval('_R.AddProjectMarker2(0, true, 0, 2, "Intro", -1, 0)')
        bridge.eval('_R.AddProjectMarker2(0, true, 2, 4, "Verse", -1, 0)')
        return bridge, out

    def _selection(self, bridge: Bridge) -> list[bool]:
        return [bool(t.selected) for t in _tracks(bridge)]

    def test_stems_write_one_file_per_track(self, band):
        bridge, out = band
        before = self._selection(bridge)
        result, tr = self._render(bridge, str(out / "stems"), stems=["Kick", "Bass"])

        names = [Path(f["file"]).name for f in result["files"]]
        assert names == ["Kick.wav", "Bass.wav"]
        assert [f["track"] for f in result["files"]] == ["Kick", "Bass"]
        assert all(Path(f["file"]).is_file() for f in result["files"])
        assert result["count"] == 2
        assert self._selection(bridge) == before, "トラックの選択を戻していない"
        assert int(bridge.render_settings["renders"]) == 1, "1 回のレンダで全部書く"
        assert all(c["undo"] is None for c in tr.calls)

    def test_render_settings_bits_other_than_the_source_are_kept(self, band):
        """マルチチャンネル・メタデータなど利用者の設定は触らない。終わったら全部戻す。"""
        bridge, out = band
        bridge.eval('_R.GetSetProjectInfo(0, "RENDER_SETTINGS", 512 + 4, true)')
        self._render(bridge, str(out / "stems"), stems="Kick")
        assert bridge.eval('_R.GetSetProjectInfo(0, "RENDER_SETTINGS", 0, false)') == 516

    def test_through_master_uses_the_master_bit(self, band):
        bridge, out = band
        tr = BridgeTransport(bridge)
        render_ops.render(tr, str(out / "stems"), stems="Kick", through_master=True)
        assert "source = 128" in tr.calls[1]["lua"]

    def test_all_regions(self, band):
        bridge, out = band
        result, _ = self._render(bridge, str(out / "regions"), regions="all")
        assert [Path(f["file"]).name for f in result["files"]] == ["Intro.wav", "Verse.wav"]
        assert [f["region"] for f in result["files"]] == ["Intro", "Verse"]
        assert [f["seconds"] for f in result["files"]] == [pytest.approx(2.0)] * 2

    def test_some_regions_use_the_matrix_and_give_it_back(self, band):
        """利用者のマトリクスの割り当ては一旦外し、終わったら戻す（残すと余計なファイルが出る）。"""
        bridge, out = band
        bridge.eval("_R.SetRegionRenderMatrix(0, 1, _R.GetTrack(0, 2), 1)")  # Intro × Vocal
        result, _ = self._render(bridge, str(out / "regions"), regions=["verse"])

        assert [Path(f["file"]).name for f in result["files"]] == ["Verse.wav"]
        assert bridge.eval("_R.EnumRegionRenderMatrix(0, 1, 0) == _R.GetTrack(0, 2)") is True
        assert bridge.eval("_R.EnumRegionRenderMatrix(0, 2, 0) == nil") is True

    def test_regions_and_stems(self, band):
        bridge, out = band
        result, _ = self._render(bridge, str(out / "rs"), regions=["Verse"], stems=["Kick", "Bass"])
        names = sorted(Path(f["file"]).name for f in result["files"])
        assert names == ["Verse-Bass.wav", "Verse-Kick.wav"]

    def test_all_regions_and_stems(self, band):
        bridge, out = band
        result, _ = self._render(bridge, str(out / "rs"), regions="all", stems=["Kick", "Bass"])
        assert result["count"] == 4

    def test_duplicate_track_names_stop_before_rendering(self, band):
        bridge, out = band
        bridge.add_track("Bass")
        guids = [bridge.eval(f"track_summary(_R.GetTrack(0, {i}), {i})")["guid"] for i in (1, 3)]
        with pytest.raises(ValueError, match="同じ名前のファイル") as err:
            self._render(bridge, str(out / "stems"), stems=[guids[0], guids[1]])
        assert guids[0] in str(err.value) and guids[1] in str(err.value)
        assert int(bridge.render_settings["renders"]) == 0

    def test_unknown_region_lists_the_ones_that_exist(self, band):
        bridge, out = band
        with pytest.raises(ValueError, match="'Chorus' がありません.*'Intro'"):
            self._render(bridge, str(out / "regions"), regions=["Chorus"])

    def test_no_regions_in_the_project(self, studio):
        bridge, out = studio
        with pytest.raises(ValueError, match="リージョンがありません"):
            self._render(bridge, str(out / "regions"), regions="all")

    def test_existing_files_stop_everything_without_overwrite(self, band):
        bridge, out = band
        (out / "stems").mkdir(parents=True)
        (out / "stems" / "Bass.wav").write_bytes(b"old")
        with pytest.raises(ValueError, match="既にファイルがあります"):
            self._render(bridge, str(out / "stems"), stems=["Kick", "Bass"])
        assert int(bridge.render_settings["renders"]) == 0
        assert not (out / "stems" / "Kick.wav").exists(), "1 つでも書いてしまっている"

        result, _ = self._render(bridge, str(out / "stems"), stems=["Kick", "Bass"], overwrite=True)
        assert result["overwritten"] == 1

    def test_stem_extension_comes_from_the_project_settings(self, band):
        bridge, out = band
        bridge.fake.set_render_ext("mp3")
        result, _ = self._render(bridge, str(out / "stems"), stems=["Kick"])
        assert Path(result["files"][0]["file"]).name == "Kick.mp3"

    def test_targets_that_do_not_match_one_to_one_are_refused(self, tmp_path):
        """REAPER が番号を付けた・余計なファイルを足した・足りない、のどれでも止まる。"""
        d = str(tmp_path)
        expected = [{"stem": "Kick"}, {"stem": "Bass"}]
        ok = render_ops._match_targets(
            [str(tmp_path / "Kick.wav"), str(tmp_path / "Bass.wav")], expected, d
        )
        assert [m["file"] for m in ok] == [str(tmp_path / "Kick.wav"), str(tmp_path / "Bass.wav")]
        for targets in (
            [str(tmp_path / "Kick.wav"), str(tmp_path / "Bass-001.wav")],
            [str(tmp_path / "Kick.wav"), str(tmp_path / "Bass.wav"), str(tmp_path / "Master.wav")],
            [str(tmp_path / "Kick.wav")],
            [str(tmp_path / "x" / "Kick.wav"), str(tmp_path / "Bass.wav")],
        ):
            with pytest.raises(ValueError, match="期待と合いません"):
                render_ops._match_targets(targets, expected, d)

    def test_measure_adds_analysis(self, band):
        bridge, out = band
        result, _ = self._render(bridge, str(out / "stems"), stems=["Kick"], measure=True)
        analysis = result["files"][0]["analysis"]
        assert analysis["lufs_i"] == pytest.approx(-20.0)
        assert "true_peak_dbtp" in analysis
        assert "warnings" not in result

    def test_measure_on_a_single_file(self, studio):
        bridge, out = studio
        result, _ = self._render(bridge, str(out / "song.wav"), measure=True)
        assert result["analysis"]["lufs_i"] == pytest.approx(-20.0)

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"regions": "all", "bounds": "time_selection"}, "同時に指定できません"),
            ({"regions": ["Verse"], "through_master": True}, "through_master"),
            ({"through_master": True}, "stems と一緒に"),
            ({"stems": "Kick", "measure": ["tempo"]}, "知らない項目"),
            ({"regions": 3}, "regions は"),
        ],
    )
    def test_argument_errors(self, band, kwargs, message):
        bridge, out = band
        with pytest.raises((ValueError, TypeError), match=message):
            self._render(bridge, str(out / "x"), **kwargs)
        assert int(bridge.render_settings["renders"]) == 0

    def test_too_many_files(self, band):
        bridge, out = band
        for i in range(33):
            bridge.add_track(f"T{i}")
        names = [f"T{i}" for i in range(33)]
        with pytest.raises(ValueError, match="64 個まで"):
            self._render(bridge, str(out / "rs"), regions="all", stems=names)

    def test_peak_warning_only_above_zero(self):
        files = [
            {"file": "D:/a.wav", "analysis": {"true_peak_dbtp": 0.4}},
            {"file": "D:/b.wav", "analysis": {"true_peak_dbtp": -0.1}},
            {"file": "D:/c.wav", "analysis": {"skipped": "無音"}},
        ]
        warnings = render_ops._peak_warnings(files)
        assert len(warnings) == 1 and "a.wav" in warnings[0] and "+0.4" in warnings[0]


class TestRenderOrchestration:
    """REAPER が「別の場所に書く」と言ったときに止まること。"""

    def _run(self, results, **kwargs):
        tr = ScriptedTransport(results)
        return render_ops.render(tr, **kwargs), tr

    def test_stops_when_reaper_points_somewhere_else(self, tmp_path):
        out = tmp_path / "mix"
        with pytest.raises(ValueError, match="指定した場所ではありません"):
            self._run(
                [
                    {"dir": str(out), "bounds": {"flag": 1}},
                    {"targets": [str(out / "Test Project.wav")], "bounds": {"flag": 1}},
                ],
                output=str(out / "song.wav"),
            )

    def test_stops_when_nothing_would_be_written(self, tmp_path):
        out = tmp_path / "mix"
        with pytest.raises(ValueError, match="書き出すファイルがありません"):
            self._run(
                [
                    {"dir": str(out), "bounds": {"flag": 1}},
                    {"targets": [], "bounds": {"flag": 1}},
                ],
                output=str(out / "song.wav"),
            )

    def test_stops_when_more_than_one_file_would_be_written(self, tmp_path):
        out = tmp_path / "mix"
        with pytest.raises(ValueError, match="複数のファイル"):
            self._run(
                [
                    {"dir": str(out), "bounds": {"flag": 1}},
                    {
                        "targets": [str(out / "song.wav"), str(out / "song2.wav")],
                        "bounds": {"flag": 1},
                    },
                ],
                output=str(out / "song.wav"),
            )

    def test_reports_when_the_file_is_not_there_afterwards(self, tmp_path):
        """「レンダが返った」は成功ではない（黙って別の場所に書く形）。"""
        out = tmp_path / "mix"
        with pytest.raises(ValueError, match="がありません"):
            self._run(
                [
                    {"dir": str(out), "bounds": {"flag": 1}},
                    {"targets": [str(out / "song.wav")], "bounds": {"flag": 1}},
                    {"render_ms": 900.0, "file": str(out / "song.wav"), "info": {}},
                ],
                output=str(out / "song.wav"),
            )

    def test_reports_an_empty_file(self, tmp_path):
        out = tmp_path / "mix"
        out.mkdir(parents=True)

        def _touch_then(results):
            return results

        tr = ScriptedTransport(
            [
                {"dir": str(out), "bounds": {"flag": 1}},
                {"targets": [str(out / "song.wav")], "bounds": {"flag": 1}},
                {"render_ms": 900.0, "file": str(out / "song.wav"), "info": {}},
            ]
        )
        # 3 往復目の直前にファイルができる（空）ことを模す
        original = tr.call

        def call(lua, *, undo=None, timeout=None):
            if len(tr.calls) == 2:
                (out / "song.wav").write_bytes(b"")
            return original(lua, undo=undo, timeout=timeout)

        tr.call = call  # type: ignore[method-assign]
        with pytest.raises(ValueError, match="空です"):
            render_ops.render(tr, str(out / "song.wav"))

    def test_timeout_is_passed_to_the_render_call_only(self, tmp_path):
        out = tmp_path / "mix"
        out.mkdir(parents=True)
        target = out / "song.wav"

        tr = ScriptedTransport(
            [
                {"dir": str(out), "bounds": {"flag": 1}},
                {"targets": [str(target)], "bounds": {"flag": 1}},
                {"render_ms": 900.0, "file": str(target), "info": {"seconds": 4.0}},
            ]
        )
        original = tr.call

        def call(lua, *, undo=None, timeout=None):
            if len(tr.calls) == 2:
                target.write_bytes(b"\0" * 32)
            return original(lua, undo=undo, timeout=timeout)

        tr.call = call  # type: ignore[method-assign]
        render_ops.render(tr, str(target), timeout=123.0)

        assert [c["timeout"] for c in tr.calls] == [None, None, 123.0]


# ---------------------------------------------------------------- 解析
#
# fake の CalculateNormalization は実測を写している:
#   * 返り値は target に合わせる倍率
#   * **存在しないファイル（長さ 0）でもエラーにならず gain 1 = 0 LUFS**
# ここを通るテストは「0 LUFS が返らないこと」ではなく「そもそも測りに行かないこと」を見る。

from reaper_mcp.ops import analyze as analyze_ops  # noqa: E402
from tests.fakes import lua_body  # noqa: E402

REF ={"lufs_i": -8.9, "lufs_s_max": -6.8, "lufs_m_max": -5.1, "true_peak_dbtp": -0.2}
MIX = {"lufs_i": -12.0, "lufs_s_max": -9.5, "lufs_m_max": -8.0, "true_peak_dbtp": -1.1}


def _normalizations(bridge: Bridge) -> list[dict]:
    calls = bridge.fake.state.normalizations
    return [dict(calls[i].items()) for i in range(1, len(calls) + 1)]


def _write_wav(path: Path, seconds: float, freq: float = 1000.0) -> Path:
    import math
    import struct
    import wave

    rate = 44100
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(b"".join(
            struct.pack("<h", int(12000 * math.sin(2 * math.pi * freq * i / rate)))
            for i in range(int(seconds * rate))
        ))
    return path


@pytest.fixture
def listening(bridge: Bridge):
    """REF トラックと、参考曲（mp3）・ミックス（wav）・読めないファイル・MIDI ファイルがある状態。"""
    analyze_ops.clear_cache()
    bridge.add_track("REF")
    bridge.add_media(f"{MEDIA_DIR}/ref.mp3", length=214.3, samplerate=44100, channels=2, **REF)
    bridge.add_media(f"{MEDIA_DIR}/mix.wav", length=35.0, samplerate=48000, channels=2, **MIX)
    bridge.add_unreadable(f"{MEDIA_DIR}/notes.txt")
    bridge.add_media(f"{MEDIA_DIR}/loop.mid", length=4.0, is_qn=True)
    yield bridge
    analyze_ops.clear_cache()


def _loud(bridge: Bridge, source, **kwargs) -> tuple[dict, BridgeTransport]:
    tr = BridgeTransport(bridge)
    kwargs.setdefault("measure", ["loudness"])
    return analyze_ops.analyze_audio(tr, source, **kwargs), tr


class TestAnalyzeLoudness:
    def test_values_come_from_calculate_normalization(self, listening: Bridge):
        result, tr = _loud(listening, "ref.mp3")
        assert result["loudness"] == REF
        assert result["source"] == {
            "file": f"{MEDIA_DIR}/ref.mp3", "seconds": 214.3, "samplerate": 44100, "channels": 2,
        }
        assert result["skipped"] == []
        calls = _normalizations(listening)
        assert [c["mode"] for c in calls] == [0, 5, 4, 3]  # LUFS-I / S max / M max / true peak
        # 0 dBTP ちょうどのファイルが「測れない（gain 1）」と区別できなくなるので、丸い target を避ける
        assert all(c["target"] == analyze_ops.NORMALIZE_TARGET != 0 for c in calls)
        assert all((c["start"], c["stop"]) == (0, 0) for c in calls), "ファイル全体は (0, 0)"

    def test_silence_is_null_not_zero_lufs(self, listening: Bridge):
        """無音で REAPER は gain 1 を返す（実測）。そのまま読むと 0 LUFS =「いちばん大きい」になる。"""
        listening.add_media(f"{MEDIA_DIR}/silence.wav", length=10.0, silent=True)
        with pytest.raises(ValueError, match="何も測れませんでした") as caught:
            _loud(listening, "silence.wav")
        assert "無音" in str(caught.value)

        listening.add_media(f"{MEDIA_DIR}/tone.wav", length=10.0, **MIX)
        result, _ = _loud(listening, "silence.wav", compare="tone.wav")
        assert "loudness" not in result["source"]
        assert result["source"]["skipped"][0]["measure"] == "loudness"
        assert "lufs_i" not in result["diff"]

    def test_below_the_gate_keeps_what_was_measured(self, listening: Bridge):
        """-80 dBFS の音は LUFS がゲートで落ち、トゥルーピークと M max は測れる（実測）。"""
        listening.add_media(f"{MEDIA_DIR}/quiet.wav", length=10.0, unmeasured="lufs_i,lufs_s_max",
                            lufs_m_max=-80.0, true_peak_dbtp=-79.99)
        result, _ = _loud(listening, "quiet.wav")
        assert result["loudness"] == {"lufs_i": None, "lufs_s_max": None, "lufs_m_max": -80.0,
                                      "true_peak_dbtp": -79.99}
        assert result["skipped"][0]["measure"] == "loudness"
        assert "lufs_i, lufs_s_max" in result["skipped"][0]["reason"]

    def test_resolve_then_one_call_per_source(self, listening: Bridge):
        _, tr = _loud(listening, "mix.wav", compare="ref.mp3")
        assert len(tr.calls) == 3
        assert all(c["undo"] is None for c in tr.calls), "読むだけなので undo ブロックを作らない"
        assert [c["timeout"] for c in tr.calls] == [None, analyze_ops.DEFAULT_TIMEOUT, analyze_ops.DEFAULT_TIMEOUT]

    def test_never_reads_render_stats(self, listening: Bridge):
        """設定がオフだとモーダルのダイアログで REAPER が止まる。"""
        _, tr = _loud(listening, "mix.wav", compare="ref.mp3", sections=10)
        assert all("RENDER_STATS" not in lua_body(c["lua"]) for c in tr.calls)
        assert all("CalcMediaSrcLoudness" not in lua_body(c["lua"]) for c in tr.calls)

    def test_a_missing_file_is_never_measured(self, listening: Bridge):
        """存在しないファイルでも CalculateNormalization は 0 LUFS を返す。測りに行かない。"""
        with pytest.raises(LuaError, match="見つかりません"):
            _loud(listening, "gone.wav")
        assert _normalizations(listening) == []

    def test_an_unreadable_file_is_never_measured(self, listening: Bridge):
        with pytest.raises(LuaError, match="音として読めません"):
            _loud(listening, "notes.txt")
        assert _normalizations(listening) == []

    def test_a_missing_absolute_path_stops_in_python(self, tmp_path):
        tr = FakeTransport()
        with pytest.raises(ValueError, match="ファイルがありません"):
            analyze_ops.analyze_audio(tr, str(tmp_path / "gone.wav"))
        assert tr.calls == []

    def test_a_midi_file_is_refused(self, listening: Bridge):
        with pytest.raises(LuaError, match="MIDI ファイル"):
            _loud(listening, "loop.mid")

    def test_range_measures_only_that_part(self, listening: Bridge):
        result, _ = _loud(listening, "ref.mp3", range="0:30-1:00")
        assert result["source"]["range"] == [30.0, 60.0]
        assert result["source"]["seconds"] == 30.0
        assert {(c["start"], c["stop"]) for c in _normalizations(listening)} == {(30.0, 60.0)}

    def test_range_past_the_end(self, listening: Bridge):
        with pytest.raises(ValueError, match="超えています"):
            _loud(listening, "mix.wav", range=[40, 50])
        result, _ = _loud(listening, "mix.wav", range=[30, 50])
        assert result["source"]["range"] == [30.0, 35.0]
        assert "終わりまで" in result["source"]["notes"][0]

    def test_sections(self, listening: Bridge):
        result, _ = _loud(listening, "mix.wav", sections=10)
        sections = result["loudness"]["sections"]
        assert [(s["start"], s["end"]) for s in sections] == [(0, 10), (10, 20), (20, 30), (30, 35)]
        assert all(s["lufs_i"] == MIX["lufs_i"] for s in sections)
        spans = [(c["start"], c["stop"]) for c in _normalizations(listening) if c["mode"] == 0]
        assert spans == [(0, 0), (0, 10), (10, 20), (20, 30), (30, 35)]

    def test_sections_are_relative_to_the_range(self, listening: Bridge):
        result, _ = _loud(listening, "mix.wav", range="10-35", sections=10)
        assert [(s["start"], s["end"]) for s in result["loudness"]["sections"]] == [(0, 10), (10, 20), (20, 25)]
        spans = [(c["start"], c["stop"]) for c in _normalizations(listening) if c["mode"] == 0]
        assert spans == [(10, 35), (10, 20), (20, 30), (30, 35)]

    def test_a_short_last_section_joins_the_previous_one(self, listening: Bridge):
        """短い区間は LUFS-I が低めに出る（実測で 2 秒 -0.34 LU）。3 秒の尻尾は前にまとめる。"""
        result, _ = _loud(listening, "mix.wav", range="0-33", sections=10)
        assert [(s["start"], s["end"]) for s in result["loudness"]["sections"]] == [(0, 10), (10, 20), (20, 33)]

    def test_short_sections_are_refused(self):
        with pytest.raises(ValueError, match="5 秒以上"):
            analyze_ops.analyze_audio(FakeTransport(), "mix.wav", sections=2)

    def test_too_many_sections(self, listening: Bridge):
        listening.add_media(f"{MEDIA_DIR}/set.wav", length=1200.0)
        with pytest.raises(ValueError, match="細かすぎます"):
            _loud(listening, "set.wav", sections=5)

    def test_compare_returns_source_minus_compare(self, listening: Bridge):
        result, _ = _loud(listening, "mix.wav", compare="ref.mp3")
        assert set(result) == {"source", "compare", "diff"}
        assert result["source"]["loudness"]["lufs_i"] == -12.0
        assert result["compare"]["loudness"]["lufs_i"] == -8.9
        assert result["diff"] == {"lufs_i": -3.1, "true_peak_dbtp": -0.9}

    def test_range_is_applied_to_the_source_only(self, listening: Bridge):
        result, _ = _loud(listening, "mix.wav", compare="ref.mp3", range="0:10-0:20")
        assert result["source"]["source"]["range"] == [10.0, 20.0]
        assert "range" not in result["compare"]["source"]
        ref = [(c["start"], c["stop"]) for c in _normalizations(listening) if "ref.mp3" in c["path"]]
        assert set(ref) == {(0, 0)}


class TestAnalyzeItems:
    def _item(self, bridge: Bridge, *, pos=8.0, length=3.0, offset=0.0, rate=1.0, path="mix.wav"):
        track = _tracks(bridge)[0]
        item = bridge.add_audio_item(track, pos, length, f"{MEDIA_DIR}/{path}")
        item["take"]["D_STARTOFFS"] = offset
        item["take"]["D_PLAYRATE"] = rate
        return item["guid"]

    def test_measures_the_visible_part_of_the_file(self, listening: Bridge):
        guid = self._item(listening, offset=1.5)
        result, _ = _loud(listening, guid)
        assert result["source"]["item"] == {
            "guid": guid, "track": "REF", "position": 8.0, "position_mbt": "5.1.0",
        }
        assert result["source"]["range"] == [1.5, 4.5]
        assert {(c["start"], c["stop"]) for c in _normalizations(listening)} == {(1.5, 4.5)}

    def test_range_counts_from_the_item_start(self, listening: Bridge):
        guid = self._item(listening, offset=1.5)
        result, _ = _loud(listening, guid, range=[1, 2])
        assert result["source"]["range"] == [2.5, 3.5]

    def test_item_longer_than_its_source_is_clamped(self, listening: Bridge):
        guid = self._item(listening, length=40.0, offset=0.0)
        result, _ = _loud(listening, guid)
        assert result["source"]["seconds"] == 35.0
        assert "ソースより長い" in result["source"]["notes"][0]

    def test_playrate_is_refused(self, listening: Bridge):
        """ファイルの BPM とトラック上で聴こえる BPM が違う（止める）。"""
        guid = self._item(listening, rate=2.0)
        with pytest.raises(LuaError, match="再生速度"):
            _loud(listening, guid)
        assert _normalizations(listening) == []

    def test_midi_and_empty_items_are_refused(self, listening: Bridge):
        track = _tracks(listening)[0]
        midi = listening.fake.add_midi_item(track, 0.0, 2.0)
        empty = listening.fake.add_empty_item(track, 4.0, 2.0)
        with pytest.raises(LuaError, match="MIDI アイテム"):
            _loud(listening, midi["guid"])
        with pytest.raises(LuaError, match="空のアイテム"):
            _loud(listening, empty["guid"])

    def test_unknown_guid(self, listening: Bridge):
        with pytest.raises(LuaError, match="list_items で探し直して"):
            _loud(listening, "{00000000-0000-0000-0000-000000000000}")


class TestAnalyzeArguments:
    def test_bars_are_not_time_in_a_file(self):
        with pytest.raises(ValueError, match="小節はファイルに無い"):
            analyze_ops.analyze_audio(FakeTransport(), "ref.mp3", range=["bar 5", "bar 9"])

    def test_range_needs_two_ends(self):
        with pytest.raises(ValueError, match="解釈できません"):
            analyze_ops.analyze_audio(FakeTransport(), "ref.mp3", range="1:00")

    def test_sections_need_loudness(self):
        with pytest.raises(ValueError, match="loudness を含めて"):
            analyze_ops.analyze_audio(FakeTransport(), "ref.mp3", measure=["key"], sections=10)

    def test_unknown_measure(self):
        with pytest.raises(ValueError, match="知らない項目"):
            analyze_ops.analyze_audio(FakeTransport(), "ref.mp3", measure=["lra"])

    def test_source_must_be_a_path_or_guid(self):
        with pytest.raises(TypeError, match="guid"):
            analyze_ops.analyze_audio(FakeTransport(), "")


class TestAnalyzeDependencies:
    HINT = 'uv pip install -e ".[analysis]"'

    def test_missing_packages_go_to_skipped(self, listening: Bridge, monkeypatch):
        monkeypatch.setattr(analyze_ops, "missing_dependency", lambda: self.HINT)
        result = analyze_ops.analyze_audio(BridgeTransport(listening), "ref.mp3")
        assert result["loudness"] == REF, "ラウドネスは依存なしで測れる"
        assert [s["measure"] for s in result["skipped"]] == ["spectrum", "tempo", "key"]
        assert all(self.HINT in s["reason"] for s in result["skipped"])

    def test_asking_only_for_what_cannot_be_measured_is_an_error(self, listening: Bridge, monkeypatch):
        monkeypatch.setattr(analyze_ops, "missing_dependency", lambda: self.HINT)
        with pytest.raises(ValueError, match="何も測れませんでした") as caught:
            analyze_ops.analyze_audio(BridgeTransport(listening), "ref.mp3", measure=["key"])
        assert self.HINT in str(caught.value)

    def test_same_file_is_measured_once(self, bridge: Bridge, tmp_path):
        """参考曲は何度も比べる。(パス, サイズ, 更新日時) で覚える。"""
        analyze_ops.clear_cache()
        path = _write_wav(tmp_path / "ref.wav", 1.0)
        bridge.add_media(str(path), length=1.0, **REF)

        _, tr = _loud(bridge, str(path))
        assert len(tr.calls) == 2 and len(_normalizations(bridge)) == 4
        result, tr = _loud(bridge, str(path))
        assert result["loudness"] == REF
        assert len(tr.calls) == 1, "2 回目は解決だけで、測り直さない"
        assert len(_normalizations(bridge)) == 4

        _write_wav(path, 1.5)  # 書き換えたら測り直す
        _, tr = _loud(bridge, str(path))
        assert len(tr.calls) == 2 and len(_normalizations(bridge)) == 8
        analyze_ops.clear_cache()

    def test_audio_features_through_the_whole_path(self, bridge: Bridge, tmp_path, monkeypatch):
        pytest.importorskip("numpy")
        pytest.importorskip("soundfile")
        from reaper_mcp.analysis import audio

        analyze_ops.clear_cache()
        path = _write_wav(tmp_path / "tone.wav", 3.0, freq=1000.0)
        bridge.add_media(str(path), length=3.0, **MIX)

        runs = []
        original = audio.analyze_file
        monkeypatch.setattr(audio, "analyze_file", lambda *a, **k: runs.append(k) or original(*a, **k))

        result = analyze_ops.analyze_audio(BridgeTransport(bridge), str(path))
        assert result["spectrum"]["bands_db"]["mid"] == pytest.approx(0.0, abs=0.2)
        assert [s["measure"] for s in result["skipped"]] == ["tempo"], "3 秒ではテンポを出さない"
        assert list(result) == ["source", "loudness", "spectrum", "key", "skipped"]

        again = analyze_ops.analyze_audio(BridgeTransport(bridge), str(path))
        assert again == result
        assert len(runs) == 1, "2 回目は覚えた結果を返す"
        analyze_ops.clear_cache()

    def test_unreadable_by_soundfile_goes_to_skipped(self, listening: Bridge):
        pytest.importorskip("soundfile")
        result = analyze_ops.analyze_audio(BridgeTransport(listening), "ref.mp3")
        assert result["loudness"] == REF
        assert {s["measure"] for s in result["skipped"]} == {"spectrum", "tempo", "key"}
        assert all("wav か flac" in s["reason"] for s in result["skipped"])


class TestChains:
    """保存した FX チェーンの保存と呼び出し。"""

    @pytest.fixture
    def studio(self, bridge: Bridge) -> Bridge:
        bridge.add_track("Bass")
        bridge.add_track("Gtr")
        tr = BridgeTransport(bridge)
        fx_ops.add_fx(tr, "Bass", ["ReaEQ", "ReaComp"])
        fx_ops.set_fx(tr, "Bass", "ReaComp", enabled=False)
        return bridge

    @staticmethod
    def _names(bridge: Bridge, track: int) -> list[str]:
        n = bridge.eval(f"_R.TrackFX_GetCount(_R.GetTrack(0, {track}))")
        return [
            bridge.eval(f"select(2, _R.TrackFX_GetFXName(_R.GetTrack(0, {track}), {j}, ''))")
            for j in range(n)
        ]

    def test_save_then_add_elsewhere(self, studio: Bridge, tmp_path: Path):
        tr = BridgeTransport(studio)
        studio.eval("_R.TrackFX_SetParamNormalized(_R.GetTrack(0, 0), 0, 0, 0.123)")
        saved = chain_ops.save_chain(tr, "Bass", "mix/bass", note="いつもの")
        assert saved["fx"] == ["VST: ReaEQ (Cockos)", "VST: ReaComp (Cockos)"]
        assert saved["overwritten"] is False and saved["note"] == "いつもの"
        path = tmp_path / "FXChains" / "mix" / "bass.RfxChain"
        assert Path(saved["file"]) == path
        text = path.read_text(encoding="utf-8")
        assert "Trap" not in text and "SHOW" not in text

        added = chain_ops.add_chain(tr, "Gtr", "bass")
        assert added["chain"] == "mix/bass" and added["count"] == 2
        assert [row["enabled"] for row in added["fx"]] == [True, False], "バイパス状態が戻らない"
        value = studio.eval("_R.TrackFX_GetParamNormalized(_R.GetTrack(0, 1), 0, 0)")
        assert value == pytest.approx(0.123, abs=1e-6), "プラグインの中身が戻らない"
        assert studio.undo_blocks[-1] == "MCP: add chain (mix/bass)"

    def test_save_only_some_fx(self, studio: Bridge):
        saved = chain_ops.save_chain(BridgeTransport(studio), "Bass", "comp", fx="ReaComp")
        assert saved["fx"] == ["VST: ReaComp (Cockos)"]

    def test_overwrite_is_refused_by_default(self, studio: Bridge):
        tr = BridgeTransport(studio)
        chain_ops.save_chain(tr, "Bass", "b")
        with pytest.raises(ValueError, match="既にあります"):
            chain_ops.save_chain(tr, "Bass", "b", fx="ReaEQ")
        again = chain_ops.save_chain(tr, "Bass", "b", fx="ReaEQ", overwrite=True)
        assert again["overwritten"] is True and again["fx"] == ["VST: ReaEQ (Cockos)"]

    def test_saving_a_track_without_fx(self, studio: Bridge):
        with pytest.raises(LuaError, match="FX がありません"):
            chain_ops.save_chain(BridgeTransport(studio), "Gtr", "x")

    def test_save_refuses_many_tracks(self, studio: Bridge):
        with pytest.raises(ValueError, match="1 本だけ"):
            chain_ops.save_chain(BridgeTransport(studio), ["Bass", "Gtr"], "x")

    def test_instrument_chain_goes_to_the_top(self, studio: Bridge):
        tr = BridgeTransport(studio)
        studio.add_track("Keys")
        fx_ops.add_fx(tr, "Keys", ["ReaSynth", "ReaComp"])
        chain_ops.save_chain(tr, "Keys", "synth")
        added = chain_ops.add_chain(tr, "Bass", "synth")
        assert all(row["moved_to_top"] for row in added["fx"])
        assert self._names(studio, 0) == [
            "VSTi: ReaSynth (Cockos)", "VST: ReaComp (Cockos)",
            "VST: ReaEQ (Cockos)", "VST: ReaComp (Cockos)",
        ]

    def test_at_is_respected(self, studio: Bridge):
        tr = BridgeTransport(studio)
        chain_ops.save_chain(tr, "Bass", "eq", fx="ReaEQ")
        added = chain_ops.add_chain(tr, "Bass", "eq", at=1)
        assert [row["index"] for row in added["fx"]] == [1]
        assert self._names(studio, 0) == [
            "VST: ReaEQ (Cockos)", "VST: ReaEQ (Cockos)", "VST: ReaComp (Cockos)",
        ]

    def test_many_tracks_in_one_call(self, studio: Bridge):
        tr = BridgeTransport(studio)
        chain_ops.save_chain(tr, "Bass", "b")
        studio.add_track("Vox")
        before = len(tr.calls)
        added = chain_ops.add_chain(tr, ["Gtr", "Vox"], "b")
        assert added["count"] == 4
        assert len(tr.calls) - before == 2, "名前の解決 1 往復 + 挿入 1 往復"

    def test_missing_plugin_rolls_everything_back(self, studio: Bridge, tmp_path: Path):
        tr = BridgeTransport(studio)
        chain_ops.save_chain(tr, "Bass", "ok")
        path = tmp_path / "FXChains" / "broken.RfxChain"
        path.write_text(
            (tmp_path / "FXChains" / "ok.RfxChain").read_text(encoding="utf-8")
            .replace("VST: ReaComp (Cockos)", "VST3: NoSuch (Nobody)"),
            encoding="utf-8",
        )
        with pytest.raises(LuaError, match="入っていないプラグイン.*NoSuch"):
            chain_ops.add_chain(tr, ["Gtr", "Bass"], "broken")
        assert self._names(studio, 1) == [], "エラーなのに FX が残った"
        assert self._names(studio, 0) == ["VST: ReaEQ (Cockos)", "VST: ReaComp (Cockos)"]

    def test_unknown_chain_lists_what_is_saved(self, studio: Bridge):
        tr = BridgeTransport(studio)
        chain_ops.save_chain(tr, "Bass", "vocal")
        with pytest.raises(ValueError, match="保存済み: vocal"):
            chain_ops.add_chain(tr, "Gtr", "drums")

    def test_find_fx_shows_chains(self, studio: Bridge):
        tr = BridgeTransport(studio)
        chain_ops.save_chain(tr, "Bass", "bass", note="太め")
        menu = plugin_ops.find_fx(tr)
        assert menu["chains"] == [
            {"name": "bass", "fx": ["ReaEQ", "ReaComp"], "note": "太め"}
        ]
        assert "add_fx(chain=" in menu["hint"]
        assert plugin_ops.find_fx(tr, query="太め")["chains"][0]["name"] == "bass"
        # 中の FX 名にも当たる。当たらなければ chains は付かない
        assert plugin_ops.find_fx(tr, query="reacomp")["chains"][0]["name"] == "bass"
        assert "chains" not in plugin_ops.find_fx(tr, query="ReaSynth")
        assert "chains" not in plugin_ops.find_fx(tr, category="EQ")
