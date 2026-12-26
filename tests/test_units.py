"""時間の構文解析のテスト。REAPER 不要。

**ここは秒を検算する場所ではない。** 秒への変換はテンポマップが要るので Lua 側
（`test_bridge_lua.py` の TestTimeResolution）。ここが守るのは
「どの書き方を受け付け、どの書き方を **はっきり断るか**」だけ。

境界値を厚めに置いてある。小節番号の 1 始まり / 0 始まりを間違えると
**MIDI が全部 1 小節ずれる**ので、ここと Lua の両方で押さえる。
"""

from __future__ import annotations

import math

import pytest

from reaper_mcp.core.units import (
    TICKS_PER_BEAT,
    UnitError,
    parse_bpm,
    parse_delta,
    parse_duration,
    parse_fade_shape,
    parse_fx_value,
    parse_note,
    note_name,
    parse_position,
    parse_time_sig,
)


class TestPosition:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("bar 5", {"kind": "bar", "value": 5}),
            ("bar5", {"kind": "bar", "value": 5}),
            ("BAR 12", {"kind": "bar", "value": 12}),
            ("measure 3", {"kind": "bar", "value": 3}),
            ("  bar  7  ", {"kind": "bar", "value": 7}),
        ],
    )
    def test_bars(self, text, expected):
        assert parse_position(text) == expected

    def test_bar_one_is_the_first_bar(self):
        """ユーザーが見る番号は 1 始まり。0 始まりへの変換は Lua の 1 箇所だけ。"""
        assert parse_position("bar 1") == {"kind": "bar", "value": 1}

    def test_bar_zero_is_refused(self):
        with pytest.raises(UnitError, match="1 始まり"):
            parse_position("bar 0")

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("1.1.0", {"kind": "mbt", "bar": 1, "beat": 1, "ticks": 0}),
            ("5.1.0", {"kind": "mbt", "bar": 5, "beat": 1, "ticks": 0}),
            ("5.3.480", {"kind": "mbt", "bar": 5, "beat": 3, "ticks": 480}),
            ("12 . 4 . 959", {"kind": "mbt", "bar": 12, "beat": 4, "ticks": 959}),
        ],
    )
    def test_mbt(self, text, expected):
        assert parse_position(text) == expected

    def test_mbt_rejects_zero_bar_or_beat(self):
        for bad in ("0.1.0", "1.0.0"):
            with pytest.raises(UnitError, match="1 始まり"):
                parse_position(bad)

    def test_mbt_rejects_tick_overflow(self):
        with pytest.raises(UnitError, match=str(TICKS_PER_BEAT - 1)):
            parse_position(f"1.1.{TICKS_PER_BEAT}")

    def test_two_part_number_is_seconds_not_mbt(self):
        """`"5.1"` は 5.1 秒。MBT は 3 つ揃ったときだけ。

        ここを曖昧にすると `12.5` が「12 小節 5 拍」に化ける。
        """
        assert parse_position("5.1") == {"kind": "sec", "value": 5.1}

    @pytest.mark.parametrize(
        "value,seconds",
        [
            (12.5, 12.5),
            (0, 0.0),
            ("12.5", 12.5),
            ("12.5s", 12.5),
            ("90 sec", 90.0),
            ("0:30", 30.0),
            ("2:30", 150.0),
            ("1:02:30", 3750.0),
            ("0:00", 0.0),
        ],
    )
    def test_seconds(self, value, seconds):
        assert parse_position(value) == {"kind": "sec", "value": seconds}

    def test_negative_position_is_refused(self):
        with pytest.raises(UnitError, match="0 以上"):
            parse_position(-1.0)

    @pytest.mark.parametrize("bad", ["", "soon", "bar", "bar -1", "8 bars", True, None, []])
    def test_rejected(self, bad):
        with pytest.raises(UnitError):
            parse_position(bad)

    def test_duration_syntax_is_refused_as_a_position(self):
        """`"8 bars"` は長さであって位置ではない。"""
        with pytest.raises(UnitError, match="bar 5"):
            parse_position("8 bars")

    def test_message_shows_how_to_write_it(self):
        with pytest.raises(UnitError) as caught:
            parse_position("soon")
        assert "bar 5" in str(caught.value) and "2:30" in str(caught.value)


class TestDuration:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("8 bars", {"kind": "bars", "value": 8.0}),
            ("1 bar", {"kind": "bars", "value": 1.0}),
            ("0.5 bars", {"kind": "bars", "value": 0.5}),
            ("4小節", {"kind": "bars", "value": 4.0}),
        ],
    )
    def test_bars(self, text, expected):
        assert parse_duration(text) == expected

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("2 beats", {"kind": "beats", "value": 2.0}),
            ("1 beat", {"kind": "beats", "value": 1.0}),
            ("3拍", {"kind": "beats", "value": 3.0}),
        ],
    )
    def test_beats(self, text, expected):
        assert parse_duration(text) == expected

    @pytest.mark.parametrize(
        "text,num,den,mult",
        [
            ("1/4", 1, 4, 1.0),
            ("1/8", 1, 8, 1.0),
            ("1/16", 1, 16, 1.0),
            ("3/4", 3, 4, 1.0),
            ("1/8.", 1, 8, 1.5),  # 付点 8 分
            ("1/4..", 1, 4, 1.75),  # 複付点
            ("1/4t", 1, 4, 2.0 / 3.0),  # 3 連
            ("1/8t.", 1, 8, 1.5 * 2.0 / 3.0),
        ],
    )
    def test_note_values(self, text, num, den, mult):
        got = parse_duration(text)
        assert got["kind"] == "note"
        assert (got["num"], got["den"]) == (num, den)
        assert got["mult"] == pytest.approx(mult)

    @pytest.mark.parametrize("value,seconds", [(2.5, 2.5), ("2.5", 2.5), ("0:30", 30.0)])
    def test_seconds(self, value, seconds):
        assert parse_duration(value) == {"kind": "sec", "value": seconds}

    @pytest.mark.parametrize("bad", ["0 bars", "0 beats", 0, -1])
    def test_zero_or_negative_is_refused(self, bad):
        with pytest.raises(UnitError, match="0 より大きく"):
            parse_duration(bad)

    @pytest.mark.parametrize(
        "bad", ["", "bar 5", "long", "1/", "/4", "-2 bars", True, None, []]
    )
    def test_rejected(self, bad):
        with pytest.raises(UnitError):
            parse_duration(bad)

    def test_position_syntax_is_refused_as_a_duration(self):
        """`"bar 5"` は位置であって長さではない。"""
        with pytest.raises(UnitError, match="8 bars"):
            parse_duration("bar 5")

    def test_message_shows_how_to_write_it(self):
        with pytest.raises(UnitError) as caught:
            parse_duration("long")
        assert "8 bars" in str(caught.value) and "1/4" in str(caught.value)


class TestNote:
    """音名 → MIDI ノート番号。**C3 = 60 固定**。

    REAPER の「MIDI octave name display offset」には追従しない。
    追従させると同じ LLM の出力が人によって 1 オクターブずれ、再現しないものは
    デバッグできない。その帰結として 0 = "C-2"、127 = "G8" になる。
    """

    @pytest.mark.parametrize(
        "text,number",
        [
            ("C3", 60),
            ("c3", 60),
            ("C#3", 61),
            ("Db3", 61),
            ("D3", 62),
            ("E3", 64),
            ("F#2", 54),
            ("Bb4", 82),
            ("B2", 59),
            ("C4", 72),
            ("C2", 48),
        ],
    )
    def test_names(self, text, number):
        assert parse_note(text) == number

    def test_sharp_and_flat_agree(self):
        assert parse_note("C#3") == parse_note("Db3")
        assert parse_note("F#2") == parse_note("Gb2")

    @pytest.mark.parametrize("text,number", [("C-2", 0), ("G8", 127), ("C-1", 12)])
    def test_extremes(self, text, number):
        """C3 = 60 に固定した帰結。ここがずれると全オクターブがずれる。"""
        assert parse_note(text) == number

    @pytest.mark.parametrize("value,number", [(60, 60), (0, 0), (127, 127), ("60", 60)])
    def test_numbers(self, value, number):
        assert parse_note(value) == number

    def test_unicode_accidental(self):
        """LLM は平気で ♯ を書く。"""
        assert parse_note("C♯3") == 61
        assert parse_note("D♭3") == 61

    @pytest.mark.parametrize("bad", [-1, 128, "C9", "C-3"])
    def test_out_of_range(self, bad):
        with pytest.raises(UnitError, match="範囲外"):
            parse_note(bad)

    def test_out_of_range_message_states_the_convention(self):
        with pytest.raises(UnitError) as caught:
            parse_note("C9")
        assert "C3" in str(caught.value) and "60" in str(caught.value)

    @pytest.mark.parametrize("bad", ["H3", "C", "", "  ", "C3.5", True, None, [], 60.5])
    def test_rejected(self, bad):
        with pytest.raises(UnitError):
            parse_note(bad)

    def test_every_number_round_trips_through_the_name(self):
        """0〜127 の全部を名前にして読み直す（Lua の note_name と対になる）。"""
        names = {
            0: "C-2", 12: "C-1", 24: "C0", 36: "C1", 48: "C2",
            60: "C3", 72: "C4", 84: "C5", 96: "C6", 108: "C7", 120: "C8",
        }
        for number, name in names.items():
            assert parse_note(name) == number

    def test_note_name_matches_lua_sharps(self):
        assert note_name(60) == "C3"
        assert note_name(61) == "C#3"
        for number in range(128):
            assert parse_note(note_name(number)) == number


class TestFxValue:
    """FX パラメータの値。

    **生の内部値は受け付けない。** 扱うのは画面に出ている表示値だけで、
    ここは「どの書き方を受け付けるか」を決めるところ。
    実際に何 Hz になるかはプラグインに訊かないと分からないので Lua 側
    （`test_bridge_lua.py` の TestFxParams）。
    """

    @pytest.mark.parametrize(
        "value,number",
        [
            ("80Hz", 80.0),
            ("80 Hz", 80.0),
            ("-6dB", -6.0),
            ("-6 dB", -6.0),
            ("+6dB", 6.0),
            ("4.00", 4.0),
            ("120 ms", 120.0),
            ("0.5", 0.5),
            (".25", 0.25),
            ("1000.0 Hz", 1000.0),
            (80, 80.0),
            (-6, -6.0),
            (0, 0.0),
            (0.5, 0.5),
        ],
    )
    def test_display_values(self, value, number):
        spec = parse_fx_value(value)
        assert spec["kind"] == "display"
        assert spec["value"] == number

    def test_units_are_not_matched_only_the_number(self):
        """単位は人間のための飾り。プラグインが Hz と書くか kHz にするかは選べない。"""
        assert parse_fx_value("80Hz")["value"] == parse_fx_value("80 blorps")["value"]

    def test_unicode_minus_is_accepted(self):
        """コピペ由来の全角マイナス。LLM は平気で書いてくる。"""
        assert parse_fx_value("−6dB")["value"] == -6.0

    @pytest.mark.parametrize(
        "value,number",
        [("-inf dB", -math.inf), ("inf", math.inf), ("inf :1", math.inf), ("+inf", math.inf)],
    )
    def test_infinities_are_the_endpoints(self, value, number):
        """ReaComp の Threshold は x=0 で "-inf dB"。端は端として指定できる。"""
        spec = parse_fx_value(value)
        assert spec["kind"] == "display"
        assert spec["value"] == number

    @pytest.mark.parametrize("value", [True, False])
    def test_booleans(self, value):
        spec = parse_fx_value(value)
        assert spec == {"kind": "bool", "value": value, "text": str(value).lower()}

    @pytest.mark.parametrize("value", ["Enabled", "Disabled", "normal", "バイパス済"])
    def test_non_numeric_text_is_matched_against_the_endpoints(self, value):
        """両端の表示値と突き合わせるのは Lua 側（プラグインに訊かないと分からない）。"""
        spec = parse_fx_value(value)
        assert spec == {"kind": "text", "value": value, "text": value}

    def test_the_original_text_is_kept_for_the_reply(self):
        """返り値の requested に載る。要求と結果を並べて見せるため。"""
        assert parse_fx_value("80Hz")["text"] == "80Hz"

    @pytest.mark.parametrize("bad", ["", "   ", None, [], {}])
    def test_rejected(self, bad):
        with pytest.raises(UnitError):
            parse_fx_value(bad)

    @pytest.mark.parametrize("value", [0.0, 0.5, 1.0, 0, 1])
    def test_normalized(self, value):
        spec = parse_fx_value(value, normalized=True)
        assert spec["kind"] == "normalized"
        assert spec["value"] == float(value)

    @pytest.mark.parametrize("bad", [-0.1, 1.5, 2])
    def test_normalized_out_of_range(self, bad):
        with pytest.raises(UnitError, match="0.0〜1.0"):
            parse_fx_value(bad, normalized=True)

    @pytest.mark.parametrize("bad", ["0.5", "80Hz", True])
    def test_normalized_requires_a_number(self, bad):
        """正規化値のつもりで "80Hz" を渡されたら、表示値と取り違える前に止める。"""
        with pytest.raises(UnitError):
            parse_fx_value(bad, normalized=True)


class TestDelta:
    """符号付きの長さ。relative の position / length が受ける。"""

    def test_positive_is_a_plain_duration(self):
        assert parse_delta("1 bar") == {"kind": "bars", "value": 1.0}
        assert parse_delta("+2 beats") == {"kind": "beats", "value": 2.0}
        assert parse_delta(2.5) == {"kind": "sec", "value": 2.5}

    def test_negative_keeps_the_length_and_flags_the_sign(self):
        """parse_duration は 0 以下を拒否するので、符号は剥がして neg に移す。"""
        assert parse_delta("-1 bar") == {"kind": "bars", "value": 1.0, "neg": True}
        assert parse_delta(-0.5) == {"kind": "sec", "value": 0.5, "neg": True}
        assert parse_delta("-1/4")["neg"] is True

    def test_zero_is_refused(self):
        """「0 動かす」は必ず書き間違い。通すと動いたつもりで動かない。"""
        for value in (0, 0.0, "0", "0 bars"):
            with pytest.raises(UnitError):
                parse_delta(value)

    def test_nonsense_says_what_is_accepted(self):
        with pytest.raises(UnitError, match="増減"):
            parse_delta("later")


class TestFadeShape:
    """REAPER は形に名前を持たないので番号で指す。"""

    def test_numbers_pass_through(self):
        assert parse_fade_shape(0) == 0
        assert parse_fade_shape(6) == 6
        assert parse_fade_shape("3") == 3

    def test_linear_is_the_only_name(self):
        assert parse_fade_shape("linear") == 0
        assert parse_fade_shape("LINEAR") == 0
        with pytest.raises(UnitError, match="linear"):
            parse_fade_shape("fast start")

    def test_out_of_range_is_refused(self):
        """実機は 99 も黙って受ける（画面に出ない形のまま気づけない）。"""
        for value in (-1, 7, 99):
            with pytest.raises(UnitError, match="範囲外"):
                parse_fade_shape(value)

    def test_types(self):
        with pytest.raises(UnitError):
            parse_fade_shape(True)
        with pytest.raises(UnitError):
            parse_fade_shape(1.5)


class TestBpm:
    def test_number_and_string(self):
        assert parse_bpm(120) == 120.0
        assert parse_bpm("140") == 140.0
        assert parse_bpm("90bpm") == 90.0
        assert parse_bpm(" 128 BPM ") == 128.0

    def test_rejects_out_of_range(self):
        with pytest.raises(UnitError, match="範囲外"):
            parse_bpm(0)
        with pytest.raises(UnitError, match="範囲外"):
            parse_bpm(961)

    def test_rejects_garbage(self):
        with pytest.raises(UnitError):
            parse_bpm("fast")
        with pytest.raises(UnitError):
            parse_bpm(True)


class TestTimeSig:
    def test_slash_and_pair(self):
        assert parse_time_sig("4/4") == (4, 4)
        assert parse_time_sig("6/8") == (6, 8)
        assert parse_time_sig([3, 4]) == (3, 4)

    def test_rejects_bad_denominator(self):
        with pytest.raises(UnitError, match="分母"):
            parse_time_sig("4/5")

    def test_rejects_garbage(self):
        with pytest.raises(UnitError):
            parse_time_sig("waltz")
        with pytest.raises(UnitError):
            parse_time_sig([4])
        with pytest.raises(UnitError):
            parse_time_sig(True)
