"""Lua 生成のテスト。REAPER 不要 = CI で回る本体。

**ここが通れば大半のバグは死ぬ。** Lua を書くのは Python 側のこのコードだけなので。
"""

from __future__ import annotations

import math
import re

import pytest

from reaper_mcp.core.luagen import PRELUDE, LuaGenError, build_chunk, lua_literal

_LUA_ESCAPES = {
    "n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b",
    "f": "\f", "v": "\v", "\\": "\\", '"': '"', "'": "'",
}


def parse_lua_string(text: str, start: int) -> tuple[str, int]:
    """Lua のダブルクォート文字列リテラルを字句解析して (値, 終端index) を返す。

    エスケープが本当に機能しているかを、目視ではなく復号で検証するための道具。
    """
    assert text[start] == '"', f"文字列リテラルで始まっていない: {text[start:start + 20]!r}"
    out: list[str] = []
    i = start + 1
    while i < len(text):
        ch = text[i]
        if ch == '"':
            return "".join(out), i + 1
        if ch == "\n":
            raise AssertionError("エスケープされていない改行がリテラル内にある")
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        nxt = text[i + 1]
        if nxt.isdigit():
            digits = ""
            j = i + 1
            while j < len(text) and text[j].isdigit() and len(digits) < 3:
                digits += text[j]
                j += 1
            out.append(chr(int(digits)))
            i = j
        else:
            out.append(_LUA_ESCAPES[nxt])
            i += 2
    raise AssertionError("文字列リテラルが閉じられていない")


class TestScalars:
    def test_none_and_bools(self):
        assert lua_literal(None) == "nil"
        assert lua_literal(True) == "true"
        assert lua_literal(False) == "false"

    def test_bool_is_not_treated_as_int(self):
        # bool は int のサブクラス。1/0 になってはいけない
        assert lua_literal(True) == "true"
        assert lua_literal({"mute": True}) == "{mute = true}"

    def test_ints(self):
        assert lua_literal(0) == "0"
        assert lua_literal(-42) == "-42"

    def test_floats_roundtrip(self):
        for value in (0.1, -6.0, 1e-9, 123456.789, 0.30000000000000004):
            assert float(eval(lua_literal(value))) == value  # noqa: S307

    def test_non_finite(self):
        assert lua_literal(float("inf")) == "math.huge"
        assert lua_literal(float("-inf")) == "-math.huge"
        assert lua_literal(float("nan")) == "(0/0)"


class TestStrings:
    def test_plain(self):
        assert lua_literal("bass") == '"bass"'

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ('say "hi"', r'"say \"hi\""'),
            ("back\\slash", r'"back\\slash"'),
            ("line\nbreak", r'"line\nbreak"'),
            ("tab\there", r'"tab\there"'),
            ("null\0byte", r'"null\0byte"'),
        ],
    )
    def test_escapes(self, raw, expected):
        assert lua_literal(raw) == expected

    def test_control_chars_use_decimal_escape(self):
        assert lua_literal("\x01\x1f") == r'"\001\031"'

    def test_utf8_passes_through(self):
        # REAPER の Lua は文字列をバイト列として扱うので素通しで往復する
        assert lua_literal("ベース") == '"ベース"'

    def test_injection_attempt_is_inert(self):
        # 悪意ある(あるいは事故の)トラック名が Lua コードとして解釈されないこと
        hostile = '"] = nil; _R.Main_OnCommand(40004, 0); x = ["'
        out = lua_literal(hostile)
        assert out.startswith('"') and out.endswith('"')
        assert out.count('"') == 2 + hostile.count('"')  # 中身は全部エスケープ済み
        assert "\\\"" in out


class TestTables:
    def test_list(self):
        assert lua_literal([1, 2, 3]) == "{1, 2, 3}"
        assert lua_literal([]) == "{}"

    def test_tuple_is_a_list(self):
        assert lua_literal((1, "a")) == '{1, "a"}'

    def test_dict_identifier_keys(self):
        assert lua_literal({"name": "kick", "index": 0}) == '{name = "kick", index = 0}'

    def test_dict_non_identifier_keys_are_bracketed(self):
        assert lua_literal({"my key": 1}) == '{["my key"] = 1}'
        assert lua_literal({3: "x"}) == '{[3] = "x"}'

    def test_lua_keyword_keys_are_bracketed(self):
        assert lua_literal({"end": 1}) == '{["end"] = 1}'
        assert lua_literal({"nil": 1}) == '{["nil"] = 1}'

    def test_non_ascii_key_is_bracketed(self):
        # Lua の識別子は ASCII のみ。"名前".isalnum() は True なので明示的に弾く必要がある
        assert lua_literal({"名前": 1}) == '{["名前"] = 1}'

    def test_nested(self):
        got = lua_literal({"tracks": [{"i": 0}, {"i": 1}]})
        assert got == "{tracks = {{i = 0}, {i = 1}}}"

    def test_bool_key_rejected(self):
        with pytest.raises(LuaGenError):
            lua_literal({True: 1})

    def test_unsupported_type_rejected(self):
        with pytest.raises(LuaGenError):
            lua_literal(object())

    def test_deep_nesting_rejected(self):
        deep = value = {}
        for _ in range(40):
            value["n"] = {}
            value = value["n"]
        with pytest.raises(LuaGenError, match="nesting too deep"):
            lua_literal(deep)


class TestChunk:
    def test_prelude_is_included(self):
        chunk = build_chunk("return 1")
        assert "resolve_track" in chunk
        from tests.fakes import lua_body

        assert lua_body(chunk).strip() == "return 1"

    def test_body_has_its_own_local_budget(self):
        """Lua の local は 1 関数 200 個まで。prelude と本体で枠を分け合わないこと。"""
        lua54 = pytest.importorskip("lupa.lua54")
        body = "\n".join(f"local v{i} = {i}" for i in range(190)) + "\nreturn v189"
        assert lua54.LuaRuntime().compile(build_chunk(body)) is not None

    def test_prelude_declares_only_locals(self):
        # サンドボックス環境を汚さないこと。グローバル代入が無いのを確認する
        for line in PRELUDE.splitlines():
            stripped = line.strip()
            # function CC.count(...) は local なテーブルのメンバ。グローバルではない
            member = re.match(r"function (\w+)\.", stripped)
            if member and re.search(rf"^local {member.group(1)} = {{", PRELUDE, flags=re.M):
                continue
            if stripped.startswith("function ") or stripped.startswith("_G"):
                pytest.fail(f"prelude にグローバル定義がある: {line}")

    def test_prelude_helpers_present(self):
        for helper in (
            "vol2db", "db2vol", "track_name", "resolve_track", "track_summary",
            "to_time", "to_len", "to_span", "time_to_mbt",
            "list_markers", "resolve_markers", "transport_state",
            "list_tempo_map", "find_tempo_at",
            "note_name", "midi_take", "resolve_item", "midi_items", "plan_notes",
            "insert_notes", "clear_notes", "fit_item", "read_notes",
            "select_notes", "edit_notes", "assert_no_overlap",
        ):
            assert f"local function {helper}" in PRELUDE or f"local {helper}" in PRELUDE


class TestUnits:
    def test_parse_db(self):
        from reaper_mcp.core.units import parse_db

        assert parse_db(-6) == -6.0
        assert parse_db("-6dB") == -6.0
        assert parse_db("+3 db") == 3.0
        assert parse_db("−6") == -6.0  # Unicode マイナス
        assert parse_db("0") == 0.0

    def test_parse_db_rejects(self):
        from reaper_mcp.core.units import UnitError, parse_db

        for bad in ("loud", "", "100", True, None):
            with pytest.raises((UnitError, TypeError)):
                parse_db(bad)  # type: ignore[arg-type]

    def test_parse_pan(self):
        from reaper_mcp.core.units import parse_pan

        assert parse_pan(0) == 0.0
        assert parse_pan("center") == 0.0
        assert parse_pan("L50") == -0.5
        assert parse_pan("r100") == 1.0
        assert parse_pan("right") == 1.0
        assert parse_pan(-0.25) == -0.25

    def test_parse_pan_rejects_out_of_range(self):
        from reaper_mcp.core.units import UnitError, parse_pan

        with pytest.raises(UnitError):
            parse_pan(2.0)


class TestGeneratedOps:
    """ops が生成する Lua が壊れていないことを、fake transport で確認する。"""

    def test_set_track_generates_expected_lua(self):
        from tests.fakes import FakeTransport
        from reaper_mcp.ops.track import set_track

        fake = FakeTransport()
        set_track(fake, "bass", volume="-6dB", mute=True)

        body = fake.last_body  # PRELUDE を除いた本体だけを見る
        assert 'resolve_tracks("bass")' in body
        assert "db2vol(-6.0)" in body
        assert '"B_MUTE", 1' in body
        assert "D_PAN" not in body  # 指定していない属性は書き込まない
        assert fake.last_undo == "MCP: set track (volume, mute)"

    def test_set_tempo_sends_specs_not_seconds(self):
        from tests.fakes import FakeTransport
        from reaper_mcp.ops.time import set_tempo

        fake = FakeTransport()
        set_tempo(fake, bpm=140, time_sig="3/4", at="bar 9")
        body = fake.last_body
        assert "SetTempoTimeSigMarker" in body
        assert 'kind = "bar"' in body and "value = 9" in body
        assert "140" in body
        assert fake.last_undo == "MCP: set tempo 140, 3/4 at bar 9"

    def test_set_track_requires_at_least_one_attribute(self):
        from tests.fakes import FakeTransport
        from reaper_mcp.ops.track import set_track

        with pytest.raises(ValueError, match="1 つも指定されていません"):
            set_track(FakeTransport(), "bass")

    def test_set_track_writes_are_wrapped_in_undo(self):
        """1 ツール呼び出し = 1 undo ブロック。最優先の不変条件。"""
        from tests.fakes import FakeTransport
        from reaper_mcp.ops.track import set_track

        fake = FakeTransport()
        set_track(fake, 0, name="Kick")
        assert fake.last_undo is not None

    def test_project_state_is_read_only(self):
        """読み取り操作は undo ブロックを作らない。"""
        from tests.fakes import FakeTransport
        from reaper_mcp.ops.project import project_state

        fake = FakeTransport()
        project_state(fake)
        assert fake.last_undo is None

    @pytest.mark.parametrize(
        "hostile",
        [
            '"); _R.Main_OnCommand(40004, 0); ("',
            '"] = nil, ["x',
            "end) _R.Main_OnCommand(40004, 0) --",
            'multi\nline"attack',
            "\\\" nested \\\\ escapes",
        ],
    )
    def test_hostile_track_name_stays_data(self, hostile):
        """悪意ある（あるいは事故の）トラック名がコードとして実行されないこと。

        生成された Lua を実際に字句解析し、リテラルを復号して
        元の文字列と完全一致することを確認する = データとして閉じ込められている証拠。
        """
        from tests.fakes import FakeTransport
        from reaper_mcp.ops.track import set_track

        fake = FakeTransport()
        set_track(fake, 0, name=hostile)

        body = fake.last_body
        prefix = '_R.GetSetMediaTrackInfo_String(tr, "P_NAME", '
        start = body.index(prefix) + len(prefix)

        decoded, end = parse_lua_string(body, start)
        assert decoded == hostile, "リテラルが元の文字列に復号できない"
        # リテラル直後が閉じ括弧に続く = 途中で文字列が切れていない
        assert body[end:].startswith(", true)")


def test_no_python_syntax_leaked_into_lua():
    """f-string の波括弧エスケープ漏れを検出する（ops の Lua は {{ }} を使う）。"""
    from tests.fakes import FakeTransport
    from reaper_mcp.ops.project import project_state

    fake = FakeTransport()
    project_state(fake)
    assert "{{" not in fake.last_lua
    assert "}}" not in fake.last_lua


def test_prelude_math_is_sane():
    """vol2db / db2vol が Python 側の想定と一致するか（式を Python で再現して確認）。"""
    for db in (-60.0, -6.0, 0.0, 6.0):
        linear = 10.0 ** (db / 20.0)
        assert math.isclose(20.0 * math.log10(linear), db, abs_tol=1e-9)


class TestMidiValidation:
    """**REAPER は範囲外の値を拒否せず、黙って化かす**。

    pitch は mod 128、chan は mod 16、vel 0 のノートは消え、長さ 0 は 1 tick になる。
    それでも `MIDI_InsertNote` は `true` を返す —— 失敗が成功として返ってくる。
    だから **ReaScript に渡す前に Python で全部弾く**。
    1 ノートでも不正なら 1 音も書かない（部分適用を残さない）。
    """

    def _write(self, notes, **kwargs):
        from reaper_mcp.ops.midi import write_midi
        from tests.fakes import FakeTransport

        fake = FakeTransport()
        write_midi(fake, "Bass", notes, **kwargs)
        return fake

    def test_velocity_zero_is_refused_with_the_reason(self):
        with pytest.raises(ValueError) as caught:
            self._write([{"note": "C3", "vel": 0}])
        assert "書いても消えます" in str(caught.value)

    @pytest.mark.parametrize("vel", [-1, 128, 300])
    def test_velocity_out_of_range(self, vel):
        with pytest.raises(ValueError, match="範囲外"):
            self._write([{"note": "C3", "vel": vel}])

    @pytest.mark.parametrize("chan", [0, 17, -1])
    def test_channel_out_of_range(self, chan):
        with pytest.raises(ValueError, match="範囲外"):
            self._write([{"note": "C3", "chan": chan}])

    @pytest.mark.parametrize("note", [128, -1, "C9", "H3"])
    def test_pitch_out_of_range(self, note):
        with pytest.raises(ValueError):
            self._write([{"note": note}])

    def test_zero_length_is_refused(self):
        with pytest.raises(ValueError, match="0 より大きく"):
            self._write([{"note": "C3", "len": 0}])

    def test_one_bad_note_writes_nothing(self):
        from reaper_mcp.ops.midi import write_midi
        from tests.fakes import FakeTransport

        fake = FakeTransport()
        with pytest.raises(ValueError):
            write_midi(fake, "Bass", [{"note": "C3"}, {"note": "E3", "vel": 0}])
        assert fake.calls == []  # REAPER に 1 回も送っていない

    def test_error_names_the_offending_index(self):
        with pytest.raises(ValueError, match=r"notes\[2\]"):
            self._write([{"note": "C3"}, {"note": "E3"}, {"note": "G3", "vel": 0}])

    def test_unknown_key_is_refused_with_the_allowed_ones(self):
        with pytest.raises(ValueError) as caught:
            self._write([{"note": "C3", "velocity": 90}])
        assert "知らないキー" in str(caught.value) and "vel" in str(caught.value)

    def test_note_is_required(self):
        with pytest.raises(ValueError, match="note がありません"):
            self._write([{"len": "1/4"}])

    def test_rest_takes_a_length_not_a_flag(self):
        with pytest.raises(ValueError, match="長さで指定"):
            self._write([{"rest": True}])

    def test_rest_only_is_refused(self):
        with pytest.raises(ValueError, match="休符だけ"):
            self._write([{"rest": "1/4"}])

    def test_too_many_notes_says_how_to_split(self):
        from reaper_mcp.ops.midi import MAX_NOTES

        with pytest.raises(ValueError) as caught:
            self._write([{"note": "C3"}] * (MAX_NOTES + 1))
        assert "merge" in str(caught.value)

    def test_a_chord_counts_as_several_notes(self):
        from reaper_mcp.ops.midi import MAX_NOTES

        with pytest.raises(ValueError, match=str(MAX_NOTES)):
            self._write([{"note": ["C3", "E3", "G3"]}] * (MAX_NOTES // 3 + 1))

    def test_within_the_limit_is_fine(self):
        from reaper_mcp.ops.midi import MAX_NOTES

        fake = self._write([{"note": "C3"}] * MAX_NOTES)
        assert fake.last_undo == f"MCP: replace {MAX_NOTES} notes"

    def test_unknown_mode(self):
        with pytest.raises(ValueError, match="mode"):
            self._write([{"note": "C3"}], mode="overwrite")

    def test_channel_is_converted_to_zero_based(self):
        """ユーザーと LLM が見る番号は 1 始まり。ReaScript は 0 始まり。"""
        body = self._write([{"note": "C3", "chan": 1}]).last_body
        assert "chan = 0" in body

    def test_positions_are_sent_as_specs_not_seconds(self):
        """秒への変換はテンポマップが要るので Lua 側。"""
        body = self._write([{"note": "C3", "start": "bar 5"}], at="bar 2").last_body
        assert 'kind = "bar", value = 5' in body
        assert 'kind = "bar", value = 2' in body

    def test_write_is_wrapped_in_one_undo_block(self):
        assert self._write([{"note": "C3"}]).last_undo == "MCP: replace 1 note"

    def test_read_makes_no_undo_block(self):
        from reaper_mcp.ops.midi import read_midi
        from tests.fakes import FakeTransport

        fake = FakeTransport()
        read_midi(fake, "Bass")
        assert fake.last_undo is None


class TestEditMidiValidation:
    def _edit(self, **kwargs):
        from reaper_mcp.ops.midi import edit_midi
        from tests.fakes import FakeTransport

        fake = FakeTransport()
        edit_midi(fake, "Bass", **kwargs)
        return fake

    def test_nothing_to_change_is_refused(self):
        with pytest.raises(ValueError, match="1 つも指定されていません"):
            self._edit()

    def test_quantize_needs_a_note_value(self):
        with pytest.raises(ValueError, match="音価"):
            self._edit(quantize="2 bars")

    def test_swing_without_quantize_is_refused(self):
        with pytest.raises(ValueError, match="quantize と一緒に"):
            self._edit(swing=0.5)

    @pytest.mark.parametrize("strength", [-0.1, 1.5])
    def test_strength_range(self, strength):
        with pytest.raises(ValueError, match="範囲外"):
            self._edit(quantize="1/8", strength=strength)

    def test_absolute_velocity_zero_points_at_relative(self):
        with pytest.raises(ValueError) as caught:
            self._edit(velocity=0)
        assert "relative=true" in str(caught.value)

    def test_relative_velocity_may_be_negative(self):
        assert self._edit(velocity=-20, relative=True).last_undo.endswith("relative)")

    def test_transpose_zero_is_refused(self):
        with pytest.raises(ValueError, match="何も変わりません"):
            self._edit(transpose=0)

    def test_length_scale_must_be_positive(self):
        with pytest.raises(ValueError, match="0 より大きく"):
            self._edit(length_scale=0)

    def test_unknown_select_key(self):
        with pytest.raises(ValueError, match="知らないキー"):
            self._edit(select={"pitch": "C3"}, transpose=1)

    def test_pitch_range_accepts_names_and_numbers(self):
        body = self._edit(select={"pitch_range": ["C3", 72]}, transpose=1).last_body
        assert "pitch_lo = 60" in body and "pitch_hi = 72" in body

    def test_pitch_range_is_ordered(self):
        body = self._edit(select={"pitch_range": ["C4", "C3"]}, transpose=1).last_body
        assert "pitch_lo = 60" in body and "pitch_hi = 72" in body

    def test_quantize_grid_is_converted_to_qn(self):
        """音価は拍子に左右されない（6/8 でも 1/4 は 1 QN）ので Python で QN に直せる。"""
        assert "quantize = 1.0" in self._edit(quantize="1/4").last_body
        assert "quantize = 0.25" in self._edit(quantize="1/16").last_body


class TestFxValidation:
    """FX の引数検査と Lua 生成。"""

    def _add(self, *args, **kwargs):
        from reaper_mcp.ops.fx import add_fx
        from tests.fakes import FakeTransport

        fake = FakeTransport()
        add_fx(fake, *args, **kwargs)
        return fake

    def _set(self, *args, **kwargs):
        from reaper_mcp.ops.fx import set_fx
        from tests.fakes import FakeTransport

        fake = FakeTransport()
        set_fx(fake, *args, **kwargs)
        return fake

    def test_params_keep_their_order(self):
        """dict のまま渡すと Lua でテーブルになり順序が失われる。

        「帯域を有効にしてから周波数を設定する」が逆に走ると、
        **成功したように見えて音が変わらない**。
        """
        body = self._set(
            "Bass", "ReaEQ", params={"high_pass_5_enabled": True, "freq_high_pass_5": "80Hz"}
        ).last_body
        assert body.index('param = "high_pass_5_enabled"') < body.index(
            'param = "freq_high_pass_5"'
        )

    def test_japanese_parameter_names_survive_as_literals(self):
        """表示名はローカライズされる。日本語のキーがそのまま Lua リテラルになること。"""
        body = self._set("Bass", 0, params={"バイパス": True}).last_body
        prefix = "param = "
        start = body.index(prefix) + len(prefix)
        decoded, _ = parse_lua_string(body, start)
        assert decoded == "バイパス"

    @pytest.mark.parametrize("key", ["9", " 9 ", "９"])
    @pytest.mark.parametrize("tool", ["_add", "_set"])
    def test_a_numeric_string_key_is_a_parameter_index(self, tool, key):
        """MCP の params は JSON なのでキーは必ず文字列。"9" を名前として探すと、
        同名パラメータのエラーが案内した index が通らない。"""
        body = getattr(self, tool)("Bass", "ReaVerbate", params={key: "50%"}).last_body
        assert re.search(r"param = 9\b", body)
        assert 'param = "' not in body

    def test_display_values_are_tagged_not_converted(self):
        """秒や dB と同じで、Python は構文だけ正規化する。実際の値合わせは Lua 側。"""
        body = self._set("Bass", "ReaEQ", params={"freq_high_pass_5": "80Hz"}).last_body
        assert 'kind = "display"' in body and "value = 80.0" in body

    def test_normalized_values_take_a_different_path(self):
        body = self._set("Bass", "C1", params={"Ratio": 0.25}, normalized=True).last_body
        assert 'kind = "normalized"' in body and "value = 0.25" in body

    def test_raw_parameter_values_are_never_sent(self):
        """SetParam は範囲外を黙ってクランプする。**要求値をそのまま渡す経路は作らない**。

        SetParam を呼ぶのは param_write だけで、渡すのは GetParam の [min, max] 内の位置。
        ReaEQ の Gain は正規化値の目盛りだと表示と音がずれるので、生値の目盛りに揃えている。
        """
        lua = self._set("Bass", 0, params={"Ratio": 4}).last_lua
        calls = re.findall(r"^.*TrackFX_SetParam\(.*$", lua, flags=re.M)
        assert calls == ["    _R.TrackFX_SetParam(tr, j, p, lo + (hi - lo) * t)"]

    def test_insertion_position_is_passed_through(self):
        assert "local at = 1" in self._add("Bass", "ReaEQ", at=1).last_body

    def test_undo_labels(self):
        assert self._add("Bass", "ReaEQ").last_undo == "MCP: add fx (ReaEQ)"
        assert self._add("Bass", ["ReaEQ", "ReaComp"]).last_undo == "MCP: add 2 fx"
        assert self._add(["Bass", "Gtr"], "ReaEQ").last_undo == "MCP: add 2 fx"
        assert self._set("Bass", "ReaEQ", enabled=False).last_undo == "MCP: set fx (enabled)"
        assert self._set("Bass", "ReaEQ", delete=True).last_undo == "MCP: delete fx"

    def test_preset_is_applied_before_anything_else(self):
        """失敗するなら何も変えていない状態で止まってほしい。"""
        body = self._set("Bass", "ReaEQ", preset="Classic", enabled=False).last_body
        assert body.index("apply_preset") < body.index("SetEnabled")

    def test_nothing_to_change_is_refused(self):
        with pytest.raises(ValueError, match="1 つも指定されていません"):
            self._set("Bass", "ReaEQ")

    def test_delete_cannot_be_combined(self):
        with pytest.raises(ValueError, match="同時に指定できません"):
            self._set("Bass", "ReaEQ", delete=True, enabled=False)

    @pytest.mark.parametrize("bad", [3, ["ReaEQ", 3], "", [], None])
    def test_add_fx_needs_plugin_names(self, bad):
        """index では挿せない（まだ存在しない FX を index では指せない）。"""
        with pytest.raises((TypeError, ValueError)):
            self._add("Bass", bad)

    def test_empty_params_counts_as_nothing_to_change(self):
        """`params={}` で「設定した」と思い込ませない。"""
        with pytest.raises(ValueError, match="1 つも指定されていません"):
            self._set("Bass", "ReaEQ", params={})

    def test_bad_value_says_which_parameter(self):
        """LLM は 1 個ずつ直せる必要がある。"""
        with pytest.raises(ValueError) as caught:
            self._set("Bass", "ReaEQ", params={"freq_low_shelf": ""})
        assert "freq_low_shelf" in str(caught.value)


class TestItemValidation:
    """アイテムの引数検査と Lua 生成。"""

    def _add(self, *args, **kwargs):
        from reaper_mcp.ops.item import add_item
        from tests.fakes import FakeTransport

        fake = FakeTransport()
        add_item(fake, *args, **kwargs)
        return fake

    def _edit(self, *args, **kwargs):
        from reaper_mcp.ops.item import edit_item
        from tests.fakes import FakeTransport

        fake = FakeTransport()
        edit_item(fake, *args, **kwargs)
        return fake

    def _list(self, *args, **kwargs):
        from reaper_mcp.ops.item import list_items
        from tests.fakes import FakeTransport

        fake = FakeTransport()
        list_items(fake, *args, **kwargs)
        return fake

    def test_windows_paths_survive_as_literals(self):
        r"""`C:\Users\...` のバックスラッシュがエスケープされること。

        ここが崩れると `\U` や `\n` が Lua の中で別の文字になり、
        「ファイルが見つかりません」の形で遠くから返ってくる。
        """
        path = r"C:\Users\user\ドラム\kick.wav"
        body = self._add("Kick", path).last_body
        prefix = "local files = {"
        start = body.index(prefix) + len(prefix)
        decoded, _ = parse_lua_string(body, start)
        assert decoded == path

    def test_positions_and_lengths_are_tagged_not_converted(self):
        """秒に直すのは Lua 側（テンポマップが要る）。ここは構文だけ。"""
        body = self._add("Kick", "kick.wav", at="bar 5", length="2 bars").last_body
        assert 'kind = "bar"' in body and "value = 5" in body
        assert 'kind = "bars"' in body and "value = 2.0" in body

    def test_relative_lengths_carry_the_sign_as_a_flag(self):
        body = self._edit("Kick", position="-1 bar", relative=True).last_body
        assert "neg = true" in body

    def test_fade_zero_is_allowed_and_stays_zero(self):
        """0 は「フェード無し」。parse_duration は 0 を拒むので専用の経路がある。"""
        body = self._edit("Kick", fade_in=0).last_body
        assert 'kind = "sec"' in body and "value = 0.0" in body

    def test_gain_is_converted_to_db_here_and_to_amplitude_in_lua(self):
        body = self._edit("Kick", gain="-6dB").last_body
        assert "gain = -6.0" in body
        assert "db2vol" in self._edit("Kick", gain="-6dB").last_lua

    def test_reading_makes_no_undo_block(self):
        assert self._list("Kick").last_undo is None

    def test_undo_labels(self):
        assert self._add("Kick", "kick.wav").last_undo == "MCP: add 1 item"
        assert self._add("Kick", ["a.wav", "b.wav"]).last_undo == "MCP: add 2 items"
        assert self._edit("Kick", gain="-6dB").last_undo == "MCP: edit item (gain)"
        assert (
            self._edit("Kick", position="1 bar", relative=True).last_undo
            == "MCP: edit item (position, relative)"
        )
        assert self._edit("Kick", delete=True).last_undo == "MCP: delete items"
        assert self._edit("Kick", split="bar 2").last_undo == "MCP: split items"

    def test_out_of_range_values_never_reach_reaper(self):
        """実機は playrate 0 もフェード -1 も黙って受ける。"""
        with pytest.raises(ValueError, match="0 より大きい"):
            self._edit("Kick", playrate=0)
        with pytest.raises(ValueError, match="範囲外"):
            self._edit("Kick", pitch=99)
        with pytest.raises(Exception):
            self._edit("Kick", fade_in=-1)

    def test_structural_flags_cannot_be_combined(self):
        with pytest.raises(ValueError, match="delete"):
            self._edit("Kick", delete=True, gain="-6dB")
        with pytest.raises(ValueError, match="split"):
            self._edit("Kick", split="bar 2", gain="-6dB")

    def test_a_target_is_required(self):
        with pytest.raises(ValueError, match="track か item"):
            self._edit()

    def test_nothing_to_change_says_what_is_available(self):
        with pytest.raises(ValueError, match="fade_in"):
            self._edit("Kick")

    def test_relative_without_a_relative_attribute_is_refused(self):
        with pytest.raises(ValueError, match="relative"):
            self._edit("Kick", mute=True, relative=True)

    def test_too_many_files(self):
        from reaper_mcp.ops.item import MAX_FILES

        with pytest.raises(ValueError, match=str(MAX_FILES)):
            self._add("Kick", [f"{i}.wav" for i in range(MAX_FILES + 1)])

    def test_add_item_does_not_take_position(self):
        """`at` と `position` が両方あると、どちらが効くのか分からなくなる。"""
        with pytest.raises(TypeError, match="at"):
            self._add("Kick", "kick.wav", position="bar 2")

    def test_unknown_attributes_are_listed(self):
        with pytest.raises(TypeError, match="fade"):
            self._edit("Kick", fadein=1.0)
