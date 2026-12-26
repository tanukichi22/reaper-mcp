"""人間の単位 → ReaScript の値。

L2 ツールの引数は ``"-6dB"`` のような人間表現を受ける。正規化はここに集約する。

**時間だけは秒に直さない。** ここがやるのは「構文の正規化」までで、
``"bar 5"`` → ``{"kind": "bar", "value": 5}`` のようなタグ付き dict を返す。
秒への変換にはテンポマップが要るので Lua 側の ``to_time`` / ``to_len`` が行う。Python で解決しようとすると往復が 1 回増え、
しかもテンポ変化のあるプロジェクトで壊れる。
"""

from __future__ import annotations

import re
from typing import Any

__all__ = [
    "parse_db",
    "parse_pan",
    "parse_bpm",
    "parse_time_sig",
    "parse_position",
    "parse_duration",
    "parse_delta",
    "parse_fade_shape",
    "parse_envelope_shape",
    "parse_cc_shape",
    "parse_pitchbend",
    "parse_note",
    "note_name",
    "parse_fx_value",
    "FADE_SHAPES",
    "ENVELOPE_SHAPES",
    "TICKS_PER_BEAT",
    "MIDDLE_C",
    "BPM_MIN",
    "BPM_MAX",
    "TIME_SIG_DENOMS",
    "UnitError",
]

#: MBT の tick 解像度。REAPER の設定には追従せず常にこの値で解釈する。
#: 環境設定に追従させると同じ入力が人によってずれ、再現しないものはデバッグできない
#: （C3 = 60 を固定するのと同じ理由）。
TICKS_PER_BEAT = 960

#: ``"C3"`` の MIDI ノート番号。**REAPER の表示オフセット設定には追従しない**。
#:追従させると同じ LLM の出力が人によって 1 オクターブずれ、
#: 再現しないものはデバッグできない。
MIDDLE_C = 60


class UnitError(ValueError):
    """引数を解釈できなかった。"""


_DB_RE = re.compile(r"^\s*([+-]?(?:\d+\.?\d*|\.\d+))\s*(?:d\s*b)?\s*$", re.IGNORECASE)

# 全角記号やコピペ由来の Unicode マイナス／プラスを吸収する。
# 楽譜由来の ♯ ♭ もここで ASCII に寄せる（LLM は平気で ♯ を書く）。
_NORMALIZE = str.maketrans(
    {"−": "-", "－": "-", "＋": "+", "＝": "=", "　": " ", "♯": "#", "＃": "#", "♭": "b"}
)


def parse_db(value: float | int | str) -> float:
    """``-6``, ``"-6dB"``, ``"+3 db"``, ``"−6"`` を dB 値(float)にする。"""
    if isinstance(value, bool):
        raise UnitError("volume に真偽値は指定できません")
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        raise UnitError(f"volume を解釈できません: {value!r}")

    m = _DB_RE.match(value.translate(_NORMALIZE))
    if not m:
        raise UnitError(f"volume を解釈できません: {value!r}（例: -6dB, +3, 0）")
    db = float(m.group(1))
    if not -150.0 <= db <= 24.0:
        raise UnitError(f"volume が範囲外です: {db}dB（-150〜+24 の範囲で指定してください）")
    return db


_PAN_WORDS = {
    "center": 0.0, "centre": 0.0, "c": 0.0, "中央": 0.0,
    "left": -1.0, "l": -1.0, "hard left": -1.0, "左": -1.0,
    "right": 1.0, "r": 1.0, "hard right": 1.0, "右": 1.0,
}
_PAN_LR_RE = re.compile(r"^\s*([lr])\s*(\d+(?:\.\d+)?)\s*%?\s*$", re.IGNORECASE)


def parse_pan(value: float | int | str) -> float:
    """``0.5``, ``"L50"``, ``"right"``, ``"center"`` を -1.0..1.0 にする。"""
    if isinstance(value, bool):
        raise UnitError("pan に真偽値は指定できません")
    if isinstance(value, (int, float)):
        pan = float(value)
    else:
        if not isinstance(value, str):
            raise UnitError(f"pan を解釈できません: {value!r}")
        text = value.translate(_NORMALIZE).strip().lower()
        if text in _PAN_WORDS:
            return _PAN_WORDS[text]
        m = _PAN_LR_RE.match(text)
        if m:
            amount = float(m.group(2)) / 100.0
            pan = -amount if m.group(1).lower() == "l" else amount
        else:
            try:
                pan = float(text)
            except ValueError:
                raise UnitError(
                    f"pan を解釈できません: {value!r}（例: 0, -0.5, L50, right）"
                ) from None

    if not -1.0 <= pan <= 1.0:
        raise UnitError(f"pan が範囲外です: {pan}（-1.0〜1.0 で指定してください）")
    return pan


#: REAPER のテンポ・エンベロープが受け付ける範囲。
BPM_MIN, BPM_MAX = 1.0, 960.0
_BPM_RE = re.compile(r"^\s*([+]?(?:\d+\.?\d*|\.\d+))\s*(?:bpm)?\s*$", re.IGNORECASE)
_BPM_EXAMPLES = '例: 120 / "140" / "90bpm"'

#: 拍子の分母。REAPER の UI と同じ 2 の累乗。
TIME_SIG_DENOMS = (1, 2, 4, 8, 16, 32, 64, 128)
_TIME_SIG_RE = re.compile(r"^\s*(\d+)\s*/\s*(\d+)\s*$")
_TIME_SIG_EXAMPLES = '例: "4/4" / "3/4" / "6/8" / [4, 4]'


def parse_bpm(value: float | int | str) -> float:
    """``120`` / ``"140"`` / ``"90bpm"`` を BPM にする。"""
    if isinstance(value, bool):
        raise UnitError("tempo に真偽値は指定できません")
    if isinstance(value, (int, float)):
        bpm = float(value)
    else:
        if not isinstance(value, str):
            raise UnitError(f"tempo を解釈できません: {value!r}（{_BPM_EXAMPLES}）")
        m = _BPM_RE.match(value.translate(_NORMALIZE))
        if not m:
            raise UnitError(f"tempo を解釈できません: {value!r}（{_BPM_EXAMPLES}）")
        bpm = float(m.group(1))
    if not BPM_MIN <= bpm <= BPM_MAX:
        raise UnitError(
            f"tempo が範囲外です: {bpm:g} BPM（{BPM_MIN:g}〜{BPM_MAX:g} で指定してください）"
        )
    return bpm


def parse_time_sig(value: str | list[int] | tuple[int, ...]) -> tuple[int, int]:
    """``"4/4"`` / ``[3, 4]`` を (分子, 分母) にする。"""
    if isinstance(value, bool):
        raise UnitError("拍子に真偽値は指定できません")
    if isinstance(value, str):
        m = _TIME_SIG_RE.match(value.translate(_NORMALIZE))
        if not m:
            raise UnitError(f"拍子を解釈できません: {value!r}（{_TIME_SIG_EXAMPLES}）")
        num, den = int(m.group(1)), int(m.group(2))
    elif isinstance(value, (list, tuple)):
        if len(value) != 2:
            raise UnitError(
                f"拍子は分子と分母の 2 つです: {value!r}（{_TIME_SIG_EXAMPLES}）"
            )
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in value):
            raise UnitError(f"拍子を解釈できません: {value!r}（{_TIME_SIG_EXAMPLES}）")
        num, den = int(value[0]), int(value[1])
        if num != value[0] or den != value[1]:
            raise UnitError(f"拍子は整数で指定してください: {value!r}")
    else:
        raise UnitError(f"拍子を解釈できません: {value!r}（{_TIME_SIG_EXAMPLES}）")

    if num < 1 or num > 99:
        raise UnitError(f"拍子の分子は 1〜99 です: {num}")
    if den not in TIME_SIG_DENOMS:
        allowed = ", ".join(str(d) for d in TIME_SIG_DENOMS)
        raise UnitError(f"拍子の分母は {allowed} のどれかです: {den}")
    return num, den


# --------------------------------------------------------------------------
# 時間
#
# **位置（絶対）と長さ（相対）は別の関数で受ける。**
# `"bar 5"` と `"8 bars"` は別物であり、1 つのパーサに両方を食わせると
# `"5 bars"` がどちらなのか決まらない。
# --------------------------------------------------------------------------

_POSITION_EXAMPLES = '例: "bar 5" / "5.1.0"（小節.拍.tick）/ "2:30" / 12.5（秒）'
_DURATION_EXAMPLES = '例: "8 bars" / "2 beats" / "1/4" / "1/8."（付点）/ "1/4t"（3連）/ 2.5（秒）'

_BAR_RE = re.compile(r"^(?:bar|measure)\s*(\d+)$", re.IGNORECASE)
_MBT_RE = re.compile(r"^(\d+)\s*\.\s*(\d+)\s*\.\s*(\d+)$")
_CLOCK_RE = re.compile(r"^(?:(\d+)\s*:\s*)?(\d{1,2})\s*:\s*(\d{1,2}(?:\.\d+)?)$")
_SECONDS_RE = re.compile(
    r"^([+-]?(?:\d+\.?\d*|\.\d+))\s*(?:s|sec|secs|second|seconds|秒)?$", re.IGNORECASE
)

_BARS_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(?:bars?|小節)$", re.IGNORECASE)
_BEATS_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(?:beats?|拍)$", re.IGNORECASE)
_NOTE_RE = re.compile(r"^(\d+)\s*/\s*(\d+)\s*([t.]*)$", re.IGNORECASE)


def _as_text(value: Any, what: str, examples: str) -> str:
    if isinstance(value, bool) or not isinstance(value, str):
        raise UnitError(f"{what}を解釈できません: {value!r}（{examples}）")
    return value.translate(_NORMALIZE).strip()


def parse_position(value: float | int | str) -> dict[str, Any]:
    """**絶対位置**をタグ付き dict にする。秒には直さない（Lua の ``to_time`` が直す）。

    小節・拍はユーザーから見て常に 1 始まり。0 始まりへの変換は Lua 側の 1 箇所だけで行う。
    """
    if isinstance(value, bool):
        raise UnitError("位置に真偽値は指定できません")
    if isinstance(value, (int, float)):
        return _seconds_position(float(value))

    text = _as_text(value, "位置", _POSITION_EXAMPLES)

    m = _MBT_RE.match(text)
    if m:
        bar, beat, ticks = (int(g) for g in m.groups())
        if bar < 1 or beat < 1:
            raise UnitError(
                f"小節と拍は 1 始まりで指定してください: {value!r}"
                "（1 小節目の 1 拍目は 1.1.0）"
            )
        if ticks >= TICKS_PER_BEAT:
            raise UnitError(
                f"tick は 0〜{TICKS_PER_BEAT - 1} で指定してください: {value!r}"
                f"（1 拍 = {TICKS_PER_BEAT} tick）"
            )
        return {"kind": "mbt", "bar": bar, "beat": beat, "ticks": ticks}

    m = _BAR_RE.match(text)
    if m:
        bar = int(m.group(1))
        if bar < 1:
            raise UnitError(f"小節は 1 始まりで指定してください: {value!r}（先頭は bar 1）")
        return {"kind": "bar", "value": bar}

    m = _CLOCK_RE.match(text)
    if m:
        hours, minutes, seconds = m.groups()
        return _seconds_position(
            int(hours or 0) * 3600 + int(minutes) * 60 + float(seconds)
        )

    m = _SECONDS_RE.match(text)
    if m:
        return _seconds_position(float(m.group(1)))

    raise UnitError(f"位置を解釈できません: {value!r}（{_POSITION_EXAMPLES}）")


def _seconds_position(seconds: float) -> dict[str, Any]:
    if seconds < 0:
        raise UnitError(f"位置は 0 以上で指定してください: {seconds}")
    return {"kind": "sec", "value": seconds}


def parse_duration(value: float | int | str) -> dict[str, Any]:
    """**長さ（相対）** をタグ付き dict にする。秒には直さない。

    小節や音価の実時間はテンポと拍子で変わるので、Lua の ``to_len(spec, at)`` が
    「どこから測るか」と併せて解決する。
    """
    if isinstance(value, bool):
        raise UnitError("長さに真偽値は指定できません")
    if isinstance(value, (int, float)):
        return _seconds_duration(float(value))

    text = _as_text(value, "長さ", _DURATION_EXAMPLES)

    m = _BARS_RE.match(text)
    if m:
        return {"kind": "bars", "value": _positive(float(m.group(1)), value)}

    m = _BEATS_RE.match(text)
    if m:
        return {"kind": "beats", "value": _positive(float(m.group(1)), value)}

    m = _NOTE_RE.match(text)
    if m:
        num, den = int(m.group(1)), int(m.group(2))
        if num < 1 or den < 1:
            raise UnitError(f"音価を解釈できません: {value!r}（{_DURATION_EXAMPLES}）")
        suffix = m.group(3).lower()
        dots = suffix.count(".")
        # 付点は 1 つごとに半分ずつ足す（付点 = 1.5、複付点 = 1.75）
        mult = 2.0 - 0.5**dots if dots else 1.0
        if "t" in suffix:
            mult *= 2.0 / 3.0
        return {"kind": "note", "num": num, "den": den, "mult": mult}

    m = _CLOCK_RE.match(text)
    if m:
        hours, minutes, seconds = m.groups()
        return _seconds_duration(
            int(hours or 0) * 3600 + int(minutes) * 60 + float(seconds)
        )

    m = _SECONDS_RE.match(text)
    if m:
        return _seconds_duration(float(m.group(1)))

    raise UnitError(f"長さを解釈できません: {value!r}（{_DURATION_EXAMPLES}）")


def _positive(amount: float, original: Any) -> float:
    if amount <= 0:
        raise UnitError(f"長さは 0 より大きく指定してください: {original!r}")
    return amount


def _seconds_duration(seconds: float) -> dict[str, Any]:
    if seconds <= 0:
        raise UnitError(f"長さは 0 より大きく指定してください: {seconds}")
    return {"kind": "sec", "value": seconds}


_DELTA_EXAMPLES = '例: "1 bar" / "-1 bar"（前へ）/ "2 beats" / "1/4" / -0.5（秒）'
_DELTA_SIGN_RE = re.compile(r"^([+-])\s*(.+)$", re.DOTALL)


def parse_delta(value: float | int | str) -> dict[str, Any]:
    """**符号付きの長さ（増減）** をタグ付き dict にする。

    ``edit_item(relative=True)`` の ``position`` / ``length`` が受ける形。
   ``parse_duration`` は 0 以下を拒否するので、
    符号はここで剥がして ``neg`` フラグに移す。Lua 側は ``to_delta`` が見る。

    絶対値が 0 のときは失敗させる。「0 動かす」は必ず書き間違いで、
    黙って通すと「動いたつもりで動いていない」になる。
    """
    if isinstance(value, bool):
        raise UnitError("増減に真偽値は指定できません")

    if isinstance(value, (int, float)):
        amount = float(value)
        if amount == 0:
            raise UnitError("増減が 0 です（何も変わりません）")
        spec = parse_duration(abs(amount))
        if amount < 0:
            spec["neg"] = True
        return spec

    text = _as_text(value, "増減", _DELTA_EXAMPLES)
    neg = False
    m = _DELTA_SIGN_RE.match(text)
    if m:
        neg = m.group(1) == "-"
        text = m.group(2).strip()
    try:
        spec = parse_duration(text)
    except UnitError:
        raise UnitError(f"増減を解釈できません: {value!r}（{_DELTA_EXAMPLES}）") from None
    if neg:
        spec["neg"] = True
    return spec


# --------------------------------------------------------------------------
# フェードの形
#
# REAPER は 0〜6 の 7 種類を持つが、**API からその名前を取る方法が無い**
# （画面にはグラフだけが出る）。こちらで「fast start」などと名付けると
# REAPER の画面と突き合わせられない嘘になるので、番号で指す。
# 確実なのは linear（0）だけなので、別名はそれだけ持つ。
# --------------------------------------------------------------------------

#: 名前で呼べるフェード形状。**増やさない**（上のコメント参照）。
FADE_SHAPES = {"linear": 0}

MAX_FADE_SHAPE = 6


def parse_fade_shape(value: int | float | str) -> int:
    """フェードの形（0〜6 の番号、または ``"linear"``）を int にする。"""
    if isinstance(value, bool):
        raise UnitError("フェードの形に真偽値は指定できません")

    if isinstance(value, str):
        key = value.translate(_NORMALIZE).strip().lower()
        if key in FADE_SHAPES:
            return FADE_SHAPES[key]
        if not key.lstrip("+-").isdigit():
            raise UnitError(
                f"フェードの形を解釈できません: {value!r}"
                f"（0〜{MAX_FADE_SHAPE} の番号で指定してください。"
                "REAPER 自身が形に名前を持っていないので、"
                f'名前で書けるのは {"/".join(FADE_SHAPES)} だけです）'
            )
        value = int(key)

    if not isinstance(value, (int, float)):
        raise UnitError(f"フェードの形を解釈できません: {value!r}")
    if isinstance(value, float) and not value.is_integer():
        raise UnitError(f"フェードの形は整数で指定してください: {value!r}")

    number = int(value)
    if not 0 <= number <= MAX_FADE_SHAPE:
        # 実機では範囲外の番号も**黙って通る**（99 がそのまま保存された）。
        # ここで止めないと、画面に出ない形のまま気づけない。
        raise UnitError(
            f"フェードの形が範囲外です: {number}（0〜{MAX_FADE_SHAPE}）"
        )
    return number


# --------------------------------------------------------------------------
# エンベロープのポイントの形
#
# フェード（上）と違い、**REAPER 自身が画面で名前を出している**ので名前で受ける。
# 番号は ReaScript の `InsertEnvelopePoint` の shape そのもの。
# --------------------------------------------------------------------------

#: ポイントの形。REAPER のエンベロープの右クリックメニューの並びと同じ。
ENVELOPE_SHAPES = {
    "linear": 0,
    "square": 1,
    "slow": 2,        # slow start/end
    "fast_start": 3,
    "fast_end": 4,
    "bezier": 5,
}


def parse_envelope_shape(value: int | float | str) -> int:
    """``"linear"`` / ``"square"`` / 0〜5 の番号をポイントの形(int)にする。"""
    if isinstance(value, bool):
        raise UnitError("ポイントの形に真偽値は指定できません")

    if isinstance(value, str):
        key = value.translate(_NORMALIZE).strip().lower().replace("-", "_").replace(" ", "_")
        if key in ENVELOPE_SHAPES:
            return ENVELOPE_SHAPES[key]
        if not key.lstrip("+-").isdigit():
            raise UnitError(
                f"ポイントの形を解釈できません: {value!r}"
                f'（{" / ".join(ENVELOPE_SHAPES)} か 0〜{max(ENVELOPE_SHAPES.values())} の番号）'
            )
        value = int(key)

    if not isinstance(value, (int, float)):
        raise UnitError(f"ポイントの形を解釈できません: {value!r}")
    if isinstance(value, float) and not value.is_integer():
        raise UnitError(f"ポイントの形は整数で指定してください: {value!r}")

    number = int(value)
    if number not in ENVELOPE_SHAPES.values():
        raise UnitError(
            f"ポイントの形が範囲外です: {number}"
            f'（0〜{max(ENVELOPE_SHAPES.values())}。{" / ".join(ENVELOPE_SHAPES)}）'
        )
    return number


#: MIDI の CC の補間の形。**エンベロープとは 0 と 1 が逆**（REAPER 7.80 で実測）。
CC_SHAPES = {**ENVELOPE_SHAPES, "square": 0, "linear": 1}


def parse_cc_shape(value: Any) -> int:
    """CC の形。番号はエンベロープと意味が違って紛らわしいので、名前だけ受ける。"""
    if isinstance(value, str):
        key = value.translate(_NORMALIZE).strip().lower().replace("-", "_").replace(" ", "_")
        if key in CC_SHAPES:
            return CC_SHAPES[key]
    raise UnitError(f'形を解釈できません: {value!r}（{" / ".join(CC_SHAPES)}）')


_SEMITONE_RE = re.compile(r"^([+-]?\d+(?:\.\d+)?)\s*(?:st|semitones?|半音)$", re.IGNORECASE)


def parse_pitchbend(value: Any, bend_range: float = 2.0) -> int:
    """``"+2st"``（半音）/ -8192〜8191 の整数をピッチベンドの値にする（中央 = 0）。

    半音との関係は**音源の設定**（ピッチベンドレンジ）で決まり、MIDI からは見えない。
    既定の ±2 半音とみなし、違う音源では ``bend_range`` で合わせる。
    """
    if isinstance(value, str):
        m = _SEMITONE_RE.match(value.translate(_NORMALIZE).strip())
        if not m:
            raise UnitError(f'ピッチベンドを解釈できません: {value!r}（例: "+2st" / -8192〜8191）')
        semis = float(m.group(1))
        if abs(semis) > bend_range:
            raise UnitError(
                f"{value} は音源のピッチベンドレンジ（±{bend_range:g} 半音）を超えます。"
                "音源側のレンジが広いなら bend_range に半音数を書いてください"
            )
        return max(-8192, min(8191, round(semis / bend_range * 8192)))
    if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value:
        raise UnitError(f'ピッチベンドは "+2st" か整数で指定してください: {value!r}')
    if not -8192 <= value <= 8191:
        raise UnitError(f"ピッチベンドが範囲外です: {value}（-8192〜8191）")
    return int(value)


# --------------------------------------------------------------------------
# 音名
#
# **C3 = 60 に固定する**。
# したがって番号 0 は "C-2"、127 は "G8" になる。
# --------------------------------------------------------------------------

_NOTE_EXAMPLES = '例: "C3"（= 60）/ "F#2" / "Bb4" / 60'

_PITCH_STEPS = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
_NOTE_NAME_RE = re.compile(r"^([A-Ga-g])([#b]*)\s*(-?\d+)$")


def parse_note(value: int | float | str) -> int:
    """``"C3"`` ``"F#2"`` ``"Bb4"`` ``60`` を MIDI ノート番号(0〜127)にする。

    ``C3`` = 60 固定。``"C#3"`` と ``"Db3"`` は同じ音になる。
    """
    if isinstance(value, bool):
        raise UnitError("音名に真偽値は指定できません")

    if isinstance(value, (int, float)):
        if isinstance(value, float) and not value.is_integer():
            raise UnitError(f"ノート番号は整数で指定してください: {value!r}")
        number = int(value)
    else:
        text = _as_text(value, "音名", _NOTE_EXAMPLES)
        m = _NOTE_NAME_RE.match(text)
        if m:
            letter, accidentals, octave = m.groups()
            number = (
                _PITCH_STEPS[letter.upper()]
                + accidentals.count("#")
                - accidentals.count("b")
                + (int(octave) + 2) * 12
            )
        else:
            try:
                number = int(text)
            except ValueError:
                raise UnitError(f"音名を解釈できません: {value!r}（{_NOTE_EXAMPLES}）") from None

    if not 0 <= number <= 127:
        raise UnitError(
            f"音が範囲外です: {value!r} → {number}"
            "（0〜127 = C-2〜G8。C3 が 60 です）"
        )
    return number


#: Lua の ``NOTE_NAMES`` と同じ（シャープ表記。C3 = 60）。
_NOTE_SHARPS = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")


def note_name(number: int) -> str:
    """MIDI ノート番号 → ``"C3"``。``parse_note`` と往復する（C3 = 60 固定）。"""
    if not isinstance(number, int) or isinstance(number, bool):
        raise UnitError(f"ノート番号は整数で指定してください: {number!r}")
    if not 0 <= number <= 127:
        raise UnitError(
            f"音が範囲外です: {number}（0〜127 = C-2〜G8。C3 が 60 です）"
        )
    return f"{_NOTE_SHARPS[number % 12]}{number // 12 - 2}"


# --------------------------------------------------------------------------
# FX パラメータの値
#
# **生の値（``TrackFX_GetParam``）を受け取らない。** 単位がプラグインごと・
# パラメータごとに違い、範囲外は黙ってクランプされる。「80Hz のつもり」が
# 「24kHz」になっても返り値は成功に見える（実測）。
#
# ユーザーと LLM が扱うのは **画面に出ている表示値** だけにする。
# ここは構文の正規化までで、実際の値合わせ（表示値を目標にした二分探索）は
# Lua 側の ``set_param_display`` が行う。
#
# **単位は照合しない。** ``"80Hz"`` からは 80 だけを取り出す。プラグインが
# ``Hz`` と書くか ``kHz`` に切り替えるかはこちらでは決められないので、
# 単位を一致条件にすると当たらないほうが多くなる。
# --------------------------------------------------------------------------

_FX_VALUE_EXAMPLES = '例: "80Hz" / "-6dB" / "4.00" / 80 / true / "-inf dB"'

_FX_INF_RE = re.compile(r"^([+-]?)\s*inf(?:inity)?\b", re.IGNORECASE)
_FX_NUM_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)")


def _fx_text(value: Any) -> str:
    if isinstance(value, float):
        return repr(value)
    return str(value)


def parse_fx_value(value: Any, *, normalized: bool = False) -> dict[str, Any]:
    """FX パラメータに設定したい値をタグ付き dict にする。

    ``kind`` は 4 種類。Lua 側はこれを見て経路を選ぶ。

    ============ ==================================================
    ``kind``     意味
    ============ ==================================================
    normalized   正規化値 0.0〜1.0 をそのまま書く
    display      表示値の数値。二分探索で最も近い値に合わせる
    text         表示値の文字列。両端の表示値と照合する
    bool         on/off。両端（``false`` = 0.0 / ``true`` = 1.0）に落とす
    ============ ==================================================

    ``text`` は元の入力そのままで、返り値の ``requested`` に載る。
    """
    text = _fx_text(value)

    if normalized:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise UnitError(
                f"normalized=true のときは 0.0〜1.0 の数値で指定してください: {value!r}"
            )
        number = float(value)
        if not 0.0 <= number <= 1.0:
            raise UnitError(
                f"正規化値が範囲外です: {number}（0.0〜1.0）。"
                "表示値で指定したいなら normalized を外してください"
            )
        return {"kind": "normalized", "value": number, "text": text}

    if isinstance(value, bool):
        return {"kind": "bool", "value": value, "text": "true" if value else "false"}

    if isinstance(value, (int, float)):
        return {"kind": "display", "value": float(value), "text": text}

    if not isinstance(value, str):
        raise UnitError(f"値を解釈できません: {value!r}（{_FX_VALUE_EXAMPLES}）")

    stripped = value.translate(_NORMALIZE).strip()
    if not stripped:
        raise UnitError(f"値が空です（{_FX_VALUE_EXAMPLES}）")

    m = _FX_INF_RE.match(stripped)
    if m:
        sign = -1.0 if m.group(1) == "-" else 1.0
        return {"kind": "display", "value": sign * float("inf"), "text": value}

    m = _FX_NUM_RE.match(stripped)
    if m:
        return {"kind": "display", "value": float(m.group(0)), "text": value}

    # 数として読めない指定（"Enabled" / "normal" など）。
    # 両端の表示値と突き合わせるのは Lua 側（プラグインに訊かないと分からない）。
    return {"kind": "text", "value": stripped, "text": value}
