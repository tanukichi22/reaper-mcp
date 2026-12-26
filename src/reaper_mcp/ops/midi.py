"""L1 ops: MIDI。

**範囲の検査はここで全部やる。**
REAPER の ``MIDI_InsertNote`` は範囲外の値を拒否せず、pitch を mod 128、chan を mod 16 し、
vel 0 のノートは**ごと消す**。それでも ``true`` を返す（実測）。
失敗が成功として返るので、LLM から見ると「書いたはずの音が 1 つだけ無い」になる。

書き込み系は最後に必ず ``fit_item`` を通す。アイテム長とソース長は別物で、
ずれると既定の ``B_LOOPSRC = 1`` と合わさって**中身が黙って繰り返す**。
"""

from __future__ import annotations

import random
import re
from collections.abc import Sequence
from typing import Any, NoReturn

from ..core.luagen import build_chunk, lua_literal
from ..core.units import (
    UnitError,
    parse_cc_shape,
    parse_duration,
    parse_note,
    parse_pitchbend,
    parse_position,
)
from ..transport.base import Transport
from .track import check_track_spec

__all__ = [
    "write_midi",
    "read_midi",
    "edit_midi",
    "parse_scale",
    "SCALES",
    "MODES",
    "MAX_NOTES",
    "DEFAULT_LEN",
]

#: 1 回の呼び出しで書けるノート数の上限。
#: ``MIDI_InsertNote`` のコストはノート数の**二乗**で効き（512 で 14ms、1000 で 56〜178ms）、
#: 1 往復 100ms の予算から逆算した値。
MAX_NOTES = 512

#: ``len`` を省略したノートの長さ。
DEFAULT_LEN = "1/4"

MODES = ("replace", "merge", "append")

#: read_midi が 1 アイテムで返すノート以外のイベントの上限。
#: つまみを録音した CC は数千個になる。write_midi に 1 回で書き戻せる数で切る。
MAX_CC_ROWS = MAX_NOTES

#: ノート以外のイベント。1 要素にどれか 1 つだけ書く
_EVENT_KINDS = ("cc", "pitchbend", "aftertouch", "program")
_EVENT_FIELDS = {
    "cc": ("cc", "value", "ramp", "start", "len", "shape", "tension", "chan", "mute"),
    "pitchbend": ("pitchbend", "bend_range", "start", "len", "shape", "tension", "chan", "mute"),
    "aftertouch": ("aftertouch", "start", "len", "shape", "tension", "chan", "mute"),
    "program": ("program", "start", "chan", "mute"),
}
_EVENT_EXAMPLES = {
    "cc": '{"cc": 1, "value": 64} / {"cc": 11, "ramp": [0, 127], "len": "2 bars"}',
    "pitchbend": '{"pitchbend": "+2st"} / {"pitchbend": [0, "+2st"], "len": "1/4"}',
    "aftertouch": '{"aftertouch": 64} / {"aftertouch": [0, 100], "len": "1/2"}',
    "program": '{"program": 5}',
}

_NOTE_FIELDS = ("note", "start", "len", "vel", "chan", "sel", "mute", "rest")
_NOTE_EXAMPLE = '{"note": "C3", "len": "1/4"}'


# --------------------------------------------------------------------------
# ノート列の正規化
#
# Python は「構文」を正規化するだけで、秒には直さない。
# 書き込みカーソル（start 省略時の位置）はテンポマップが要るので Lua 側で解く。
# --------------------------------------------------------------------------


def _fail(index: int, message: str) -> NoReturn:
    """どの要素が悪いかを必ず添えて落とす（LLM は 1 個ずつ直せる）。"""
    raise ValueError(f"notes[{index}] {message}")


def _int_field(index: int, raw: dict, key: str, default: int, lo: int, hi: int) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(index, f"の {key} は {lo}〜{hi} の整数で指定してください: {value!r}")
    if isinstance(value, float) and not value.is_integer():
        _fail(index, f"の {key} は整数で指定してください: {value!r}")
    number = int(value)
    if not lo <= number <= hi:
        # vel 0 は「範囲外」で済ませない。REAPER は受け取ったうえで音を消す。
        if key == "vel" and number == 0:
            _fail(index, "の vel が 0 です（1〜127）。REAPER では vel 0 のノートは書いても消えます")
        _fail(index, f"の {key} が範囲外です: {number}（{lo}〜{hi}）")
    return number


def _bool_field(index: int, raw: dict, key: str) -> bool:
    value = raw.get(key, False)
    if not isinstance(value, bool):
        _fail(index, f"の {key} は true / false で指定してください: {value!r}")
    return value


def _midi_number(index: int, name: str, value: Any) -> int:
    return _int_field(index, {name: value}, name, 0, 0, 127)


def _normalize_event(index: int, raw: dict) -> tuple[dict[str, Any], int]:
    """ノート以外（CC・ピッチベンド・アフタータッチ・プログラムチェンジ）の 1 要素。"""
    kinds = [k for k in (*_EVENT_KINDS, "note", "rest") if k in raw]
    if len(kinds) > 1:
        _fail(index, f"に {' と '.join(kinds)} が同時にあります。1 要素に 1 つだけ書いてください")
    kind = kinds[0]
    example = f"例: {_EVENT_EXAMPLES[kind]}"
    unknown = [str(k) for k in raw if k not in _EVENT_FIELDS[kind]]
    if unknown:
        _fail(
            index,
            f"に {kind} では使えないキーがあります: {', '.join(unknown)}"
            f"（使えるのは {', '.join(_EVENT_FIELDS[kind])}。{example}）",
        )

    event: dict[str, Any] = {"kind": kind, "chan": _int_field(index, raw, "chan", 1, 1, 16) - 1}
    if kind == "cc":
        event["num"] = _midi_number(index, "cc", raw["cc"])
        if ("value" in raw) == ("ramp" in raw):
            _fail(index, f"の cc には value か ramp のどちらか 1 つを書いてください（{example}）")
        value = raw["ramp"] if "ramp" in raw else raw["value"]
        if ("ramp" in raw) != isinstance(value, (list, tuple)):
            _fail(index, f"の value は数値、ramp は [始め, 終わり] で書いてください（{example}）")
    else:
        value = raw[kind]

    def parse(one: Any) -> int:
        if kind != "pitchbend":
            return _midi_number(index, "value" if kind == "cc" else kind, one)
        bend_range = raw.get("bend_range", 2)
        if isinstance(bend_range, bool) or not isinstance(bend_range, (int, float)) or not (
            0 < bend_range <= 96
        ):
            _fail(index, f"の bend_range は半音数（0 より大きく 96 まで）です: {bend_range!r}")
        try:
            return parse_pitchbend(one, float(bend_range))
        except UnitError as exc:
            _fail(index, f"の {exc}")

    ramp = isinstance(value, (list, tuple))
    if ramp:
        if kind == "program" or len(value) != 2:
            _fail(index, f"の {kind} の値を解釈できません: {value!r}（{example}）")
        if "len" not in raw:
            _fail(index, f"は始めから終わりへの変化なので len が要ります（{example}）")
        event["from"], event["to"] = parse(value[0]), parse(value[1])
        event["len"] = parse_duration(raw["len"])
    else:
        if "len" in raw:
            _fail(index, f"は 1 点なので len は使えません。変化させるなら [始め, 終わり] で（{example}）")
        event["from"] = parse(value)
    if "start" in raw:
        event["start"] = parse_position(raw["start"])
    if "shape" in raw:
        try:
            event["shape"] = parse_cc_shape(raw["shape"])
        except UnitError as exc:
            _fail(index, f"の shape: {exc}")
    if "tension" in raw:
        if raw.get("shape") != "bezier":
            _fail(index, 'の tension は shape が "bezier" のときだけ使えます')
        event["tension"] = _ratio("tension", raw["tension"], -1.0, 1.0)
    if _bool_field(index, raw, "mute"):
        event["mute"] = True
    return event, 2 if ramp else 1


def _normalize_note(index: int, raw: Any) -> tuple[dict[str, Any], int]:
    """1 要素を Lua に渡す形にする。返り値は (正規化済み, 書かれるイベント数)。"""
    if not isinstance(raw, dict):
        raise TypeError(
            f"notes[{index}] はオブジェクトで指定してください"
            f"（例: {_NOTE_EXAMPLE}。休符なら {{\"rest\": \"1/8\"}}）"
        )
    if any(k in raw for k in _EVENT_KINDS):
        return _normalize_event(index, raw)
    unknown = [str(k) for k in raw if k not in _NOTE_FIELDS]
    if unknown:
        _fail(
            index,
            f"に知らないキーがあります: {', '.join(unknown)}"
            f"（使えるのは {', '.join(_NOTE_FIELDS)}）",
        )

    if "rest" in raw:
        for key in ("note", "vel", "chan", "sel", "mute"):
            if key in raw:
                _fail(index, f'は休符なので {key} は指定できません（{{"rest": "1/8"}} の形）')
        length = raw["rest"]
        if isinstance(length, bool):
            _fail(index, 'の休符は長さで指定してください（例: {"rest": "1/8"}）')
        if "len" in raw:
            _fail(index, 'で rest と len が両方指定されています（{"rest": "1/8"} の形で書いてください）')
        return {"rest": True, "len": parse_duration(length)}, 0

    if "note" not in raw:
        _fail(index, f'に note がありません（例: {_NOTE_EXAMPLE}。休符なら {{"rest": "1/8"}}）')

    value = raw["note"]
    values: Sequence[Any] = value if isinstance(value, (list, tuple)) else [value]
    if not values:
        _fail(index, "の note が空の配列です（和音なら [\"C3\",\"E3\",\"G3\"]）")
    pitches: list[int] = []
    for one in values:
        try:
            pitches.append(parse_note(one))
        except UnitError as exc:
            _fail(index, f"の note を解釈できません: {exc}")

    note: dict[str, Any] = {
        "pitches": pitches,
        "len": parse_duration(raw.get("len", DEFAULT_LEN)),
        "vel": _int_field(index, raw, "vel", 96, 1, 127),
        # ReaScript のチャンネルは 0 始まり。ユーザーと LLM が見る番号は 1 始まり。
        "chan": _int_field(index, raw, "chan", 1, 1, 16) - 1,
    }
    if "start" in raw:
        note["start"] = parse_position(raw["start"])
    if _bool_field(index, raw, "sel"):
        note["sel"] = True
    if _bool_field(index, raw, "mute"):
        note["mute"] = True
    return note, len(pitches)


def _normalize_notes(notes: Any) -> list[dict[str, Any]]:
    if isinstance(notes, dict):  # 1 個だけ渡されたら配列扱いにする
        notes = [notes]
    if isinstance(notes, (str, bytes)) or not isinstance(notes, (list, tuple)):
        raise TypeError(f"notes はノートの配列で指定してください（例: [{_NOTE_EXAMPLE}]）")
    if not notes:
        raise ValueError(f"notes が空です（例: [{_NOTE_EXAMPLE}]）")

    out: list[dict[str, Any]] = []
    total = 0
    for index, raw in enumerate(notes):
        normalized, written = _normalize_note(index, raw)
        out.append(normalized)
        total += written

    if total == 0:
        raise ValueError("notes が休符だけです（音が 1 つも書かれません）")
    if total > MAX_NOTES:
        raise ValueError(
            f"一度に書けるノートは、CC などと合わせて {MAX_NOTES} 個までです（{total} 個が渡されました）。"
            "at を進めて mode=\"merge\" で分けて送ってください"
            "（REAPER への挿入コストはノート数の二乗で効きます）"
        )
    return out


# --------------------------------------------------------------------------
# write_midi
# --------------------------------------------------------------------------


def write_midi(
    tr: Transport,
    track: Any,
    notes: Any,
    *,
    at: float | str | None = None,
    length: float | str | None = None,
    mode: str = "replace",
    item: str | int | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    """ノート列を MIDI アイテムとして書く。複数トラックでも 1 往復・1 undo。

    ``at`` を省略すると最初のノートの ``start``（それも無ければ 1 小節目）から始まる。
    ``length`` を省略するとノート列の終端までのアイテムになる。

    **既存アイテムは縮めない。** ``replace`` は「そのアイテムの中身を置き換える」であって
    アイテムを作り直すわけではないので、GUID は変わらない。

    ``replace`` が消すのは**書く種類だけ**。ノートを書けばノートを、CC1 を書けば CC1 を
    （同じチャンネルの分だけ）置き換える。ノートだけ書き直したときに、録音した CC が
    黙って消えるのを防ぐ。
    """
    check_track_spec(track)
    if mode not in MODES:
        raise ValueError(f"mode を解釈できません: {mode!r}（{' / '.join(MODES)} のどれか）")
    if item is not None and (isinstance(item, bool) or not isinstance(item, (str, int))):
        raise TypeError('item は guid("{...}") か 0 始まりの index で指定してください')
    if name is not None and not isinstance(name, str):
        raise TypeError("name は文字列で指定してください")

    plan = _normalize_notes(notes)
    at_spec = parse_position(at) if at is not None else None
    len_spec = parse_duration(length) if length is not None else None

    lines = [
        f"local notes = {lua_literal(plan)}",
        f"local at_spec = {lua_literal(at_spec)}",
        f"local len_spec = {lua_literal(len_spec)}",
        f"local item_spec = {lua_literal(item)}",
        f"local take_name = {lua_literal(name)}",
        f"local targets = resolve_tracks({lua_literal(track)})",
        "local out = arr({})",
        "local written, cc_written = 0, 0",
        "",
        "for _, t in ipairs(targets) do",
        "  local tr = t.tr",
        "  local rec, created = nil, false",
        "  if item_spec ~= nil then rec = require_midi(tr, resolve_item(tr, item_spec)) end",
    ]

    if mode == "append":
        # append の起点はアイテムの末尾。対象は先に決める必要がある。
        lines += [
            "  if rec == nil then rec = single_midi_item(tr) end",
            "  local cursor",
            "  if rec ~= nil then",
            "    cursor = item_end(rec.item)",
            "  elseif at_spec ~= nil then",
            "    cursor = to_time(at_spec)",
            "  else",
            "    cursor = default_cursor(notes)",
            "  end",
        ]
    else:
        lines += [
            "  local cursor = (at_spec ~= nil) and to_time(at_spec) or default_cursor(notes)",
        ]

    lines += [
        "  local plan, first_at, last_end, ccs = plan_notes(notes, cursor)",
        "",
        "  -- まずノート列が占める範囲。新しいアイテムの寸法であり、重なりを探す範囲でもある。",
        "  local span_s = (at_spec ~= nil) and to_time(at_spec) or first_at",
        "  if first_at < span_s then span_s = first_at end",
        "  local span_e = span_s",
        "  if len_spec ~= nil then span_e = span_s + to_len(len_spec, span_s) end",
        "  if last_end > span_e then span_e = last_end end",
        # CC を 1 点だけ書くと長さが 0 になる。重なりを探せるだけの幅を持たせる
        "  local point_only = span_e - span_s < 1e-6",
        "  if point_only then span_e = span_s + 1e-3 end",
        "",
    ]

    if mode == "merge":
        lines += [
            "  if rec == nil then rec = pick_overlapping(tr, span_s, span_e) end",
        ]

    lines += [
        "  if rec ~= nil then",
        # アイテムの先頭より前のノートは、書けても見えない（縮めたアイテムの外と同じ）。
        # 位置を動かすと中身ごとずれるので、動かさずに止める。
        "    if first_at < item_pos(rec.item) - 1e-9 then",
        "      error(string.format(",
        '        "アイテムは %s から始まっていますが、%s のノートを書こうとしています。"',
        '        .. "アイテムより前には書けません（start を %s 以降にするか、別のアイテムに書いてください）",',
        "        time_to_mbt(item_pos(rec.item)), time_to_mbt(first_at),",
        "        time_to_mbt(item_pos(rec.item))), 0)",
        "    end",
        "    -- **既存アイテムは動かさないし縮めない。** 伸ばすだけ。",
        "    span_s = item_pos(rec.item)",
        "    span_e = span_s",
        "    if len_spec ~= nil then span_e = span_s + to_len(len_spec, span_s) end",
        "    if last_end > span_e then span_e = last_end end",
        "    if item_end(rec.item) > span_e then span_e = item_end(rec.item) end",
        "  else",
        "    assert_no_overlap(tr, span_s, span_e)",
        f"    if point_only then span_e = span_s + to_len({lua_literal(parse_duration(DEFAULT_LEN))}, span_s) end",
        "    rec = new_midi_item(tr, span_s, span_e)",
        "    created = true",
        "  end",
    ]

    if mode == "replace":
        lines += ["  if not created and #plan > 0 then clear_notes(rec.take) end"]

    lines += [
        "  written = written + insert_notes(rec.take, plan)",
        f"  cc_written = cc_written + CC.insert(rec.take, ccs, {lua_literal(mode == 'replace')})",
        "  fit_item(rec.item, span_s, span_e)",
        # これが無いと undo 履歴に積まれない（= Ctrl+Z で戻せない）。実機でのみ出る
        "  touch_item(tr, rec.item)",
        "  if take_name ~= nil then",
        '    _R.GetSetMediaItemTakeInfo_String(rec.take, "P_NAME", take_name, true)',
        "  end",
        "  local info = item_summary(tr, rec)",
        "  info.created = created",
        "  out[#out + 1] = info",
        "end",
        "_R.UpdateArrange()",
        "return { items = out, count = written, cc_written = cc_written > 0 and cc_written or nil }",
    ]

    count = len(track) if isinstance(track, (list, tuple)) else 1
    total = sum(len(n.get("pitches", ())) for n in plan)
    events = sum(1 for n in plan if "kind" in n)
    parts = []
    if total:
        parts.append(f"{total} note" + ("s" if total > 1 else ""))
    if events:
        parts.append(f"{events} CC event" + ("s" if events > 1 else ""))
    label = f"MCP: {mode} {' + '.join(parts)}"
    return tr.call(build_chunk("\n".join(lines)), undo=label + (f" x{count}" if count > 1 else ""))


# --------------------------------------------------------------------------
# read_midi
# --------------------------------------------------------------------------


def read_midi(
    tr: Transport,
    track: Any,
    *,
    item: str | int | None = None,
    range: Sequence[float | str] | None = None,  # noqa: A002 - LLM から見える名前を優先する
) -> dict[str, Any]:
    """MIDI アイテムのノート列を読む。``write_midi`` が受けるのと同じ形で返す。

    **読みは全部返す。** ``item`` を省略するとそのトラックの MIDI アイテムを全部返す
    （書き込みと違って、曖昧でも壊れるものが無い）。
    """
    check_track_spec(track)
    if item is not None and (isinstance(item, bool) or not isinstance(item, (str, int))):
        raise TypeError('item は guid("{...}") か 0 始まりの index で指定してください')

    from_spec = to_spec = None
    if range is not None:
        if isinstance(range, (str, bytes)) or not isinstance(range, Sequence):
            raise TypeError(
                'range は [開始, 終了] の 2 要素で指定してください（例 ["bar 5", "bar 9"]）'
            )
        if len(range) != 2:
            raise ValueError(
                "range は [開始, 終了] の 2 要素で指定してください"
                f"（{len(range)} 個が渡されました）"
            )
        # どちらも**位置**。長さは受けない。
        from_spec, to_spec = parse_position(range[0]), parse_position(range[1])

    body = "\n".join(
        [
            f"local item_spec = {lua_literal(item)}",
            f"local from_spec = {lua_literal(from_spec)}",
            f"local to_spec = {lua_literal(to_spec)}",
            f"local targets = resolve_tracks({lua_literal(track)})",
            "local from_t = (from_spec ~= nil) and to_time(from_spec) or nil",
            "local to_t = (to_spec ~= nil) and to_time(to_spec) or nil",
            "if from_t ~= nil and to_t ~= nil and to_t < from_t then from_t, to_t = to_t, from_t end",
            "local out = arr({})",
            "local total = 0",
            "for _, t in ipairs(targets) do",
            "  local tr = t.tr",
            "  local recs",
            "  if item_spec ~= nil then",
            "    recs = { require_midi(tr, resolve_item(tr, item_spec)) }",
            "  else",
            "    recs = midi_items(tr)",
            "  end",
            "  for _, rec in ipairs(recs) do",
            "    local notes, outside = read_notes(rec.take, rec.item, from_t, to_t)",
            "    local info = item_summary(tr, rec)",
            "    info.notes = notes",
            "    info.count = #notes",
            "    info.outside_item = outside",
            f"    local cc, other, cc_total = CC.read(rec.take, from_t, to_t, {MAX_CC_ROWS})",
            "    info.cc_count = nil",
            "    if cc_total > 0 then info.cc, info.cc_count = cc, cc_total end",
            "    if cc_total > #cc then info.cc_truncated = true end",
            "    if other > 0 then info.other_events = other end",
            "    out[#out + 1] = info",
            "    total = total + #notes",
            "  end",
            "end",
            "return { items = out, count = total }",
        ]
    )
    # 読み取りは undo ブロックを作らない（空のブロックが履歴に積まれる）
    return tr.call(build_chunk(body), undo=None)


# --------------------------------------------------------------------------
# edit_midi
# --------------------------------------------------------------------------


def _selection(select: Any) -> dict[str, Any]:
    """``select`` を Lua に渡す形にする。"""
    if select in ("all", None):
        return {"kind": "all"}
    if select == "selected":
        # REAPER 上の選択。read_midi が各ノートの sel を返すので LLM からも見える。
        return {"kind": "selected"}
    if not isinstance(select, dict):
        raise TypeError(
            'select は "all" / "selected" か '
            '{"pitch_range": ["C2","C4"], "time_range": ["bar 5","bar 9"], "chan": 1} '
            f"で指定してください: {select!r}"
        )

    known = ("pitch_range", "time_range", "chan", "cc")
    unknown = [str(k) for k in select if k not in known]
    if unknown:
        raise ValueError(
            f"select に知らないキーがあります: {', '.join(unknown)}"
            f"（使えるのは {', '.join(known)}）"
        )
    if not select:
        raise ValueError(f"select が空です（全部なら \"all\"、条件を書くなら {known[0]} など）")

    out: dict[str, Any] = {"kind": "filter"}
    if "cc" in select:
        if "pitch_range" in select:
            raise ValueError("select の cc と pitch_range は同時に指定できません")
        cc = select["cc"]
        if isinstance(cc, str) and cc in _EVENT_KINDS[1:]:
            out["cc_kind"] = cc
        elif isinstance(cc, int) and not isinstance(cc, bool) and 0 <= cc <= 127:
            out["cc_kind"], out["cc_num"] = "cc", cc
        else:
            raise ValueError(
                f"select の cc は CC 番号（0〜127）か {' / '.join(_EVENT_KINDS[1:])} です: {cc!r}"
            )
    if "pitch_range" in select:
        low, high = _pair("pitch_range", select["pitch_range"])
        lo, hi = parse_note(low), parse_note(high)
        out["pitch_lo"], out["pitch_hi"] = min(lo, hi), max(lo, hi)
    if "time_range" in select:
        start, end = _pair("time_range", select["time_range"])
        out["from_spec"], out["to_spec"] = parse_position(start), parse_position(end)
    if "chan" in select:
        chan = select["chan"]
        if isinstance(chan, bool) or not isinstance(chan, int) or not 1 <= chan <= 16:
            raise ValueError(f"select の chan は 1〜16 で指定してください: {chan!r}")
        out["chan"] = chan
    return out


def _pair(key: str, value: Any) -> tuple[Any, Any]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence) or len(value) != 2:
        raise ValueError(
            f"select の {key} は [下, 上] の 2 要素で指定してください: {value!r}"
        )
    return value[0], value[1]


def _cc_edit(value: Any) -> dict[str, Any]:
    example = '{"set": 64} / {"add": -10} / {"scale": 0.5} / {"delete": true}'
    if not isinstance(value, dict) or len(value) != 1:
        raise ValueError(f"cc_edit は {example} のどれか 1 つで指定してください: {value!r}")
    ((op, arg),) = value.items()
    if op == "delete" and arg is True:
        return {"delete": True}
    if op in ("set", "add", "scale") and isinstance(arg, (int, float)) and not isinstance(arg, bool):
        if op == "scale" and arg < 0:
            raise ValueError(f"cc_edit の scale は 0 以上で指定してください: {arg}")
        if op != "scale" and int(arg) != arg:
            raise ValueError(f"cc_edit の {op} は整数で指定してください: {arg}")
        return {op: arg}
    raise ValueError(f"cc_edit は {example} のどれか 1 つで指定してください: {value!r}")


def _edit_cc(
    tr: Transport, track: Any, item: Any, selection: dict[str, Any], op: dict[str, Any]
) -> dict[str, Any]:
    kind = selection["cc_kind"]
    low, high = (-8192, 8191) if kind == "pitchbend" else (0, 127)
    if "set" in op and not low <= op["set"] <= high:
        raise ValueError(f"cc_edit の set が範囲外です: {op['set']}（{low}〜{high}）")
    body = "\n".join(
        [
            f"local item_spec = {lua_literal(item)}",
            f"local sel = {lua_literal(selection)}",
            f"local op = {lua_literal(op)}",
            f"local targets = resolve_tracks({lua_literal(track)})",
            "local recs = {}",
            # 先に全部の対象を決める。途中のトラックで失敗して半端に変わるのを防ぐ
            "for _, t in ipairs(targets) do",
            "  local rec",
            "  if item_spec ~= nil then rec = require_midi(t.tr, resolve_item(t.tr, item_spec))",
            "  else rec = single_midi_item(t.tr) end",
            "  if rec == nil then",
            "    error(string.format(\"トラック '%s' に MIDI アイテムがありません\", track_name(t.tr)), 0)",
            "  end",
            "  recs[#recs + 1] = { tr = t.tr, rec = rec }",
            "end",
            "local out, changed, clamped = arr({}), 0, 0",
            "for _, r in ipairs(recs) do",
            "  local n, c = CC.edit(r.rec.take, sel, op)",
            "  if n > 0 then touch_item(r.tr, r.rec.item) end",
            "  local info = item_summary(r.tr, r.rec)",
            "  info.changed = n",
            "  out[#out + 1] = info",
            "  changed, clamped = changed + n, clamped + c",
            "end",
            "_R.UpdateArrange()",
            "return { items = out, changed = changed, clamped = clamped > 0 and clamped or nil }",
        ]
    )
    name = f"CC{selection['cc_num']}" if kind == "cc" else kind
    return tr.call(build_chunk(body), undo=f"MCP: edit midi ({next(iter(op))} {name})")


def edit_midi(
    tr: Transport,
    track: Any,
    *,
    item: str | int | None = None,
    select: Any = "all",
    quantize: float | str | None = None,
    strength: float = 1.0,
    swing: float = 0.0,
    transpose: int | None = None,
    velocity: int | list[int] | None = None,
    length_scale: float | None = None,
    relative: bool = False,
    humanize: dict[str, Any] | None = None,
    scale: str | list[Any] | None = None,
    strum: str | float | dict[str, Any] | None = None,
    cc_edit: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """既存のノートをクオンタイズ・移調・ベロシティ調整する。1 往復・1 undo。

    適用の順番は固定: 移調 → スケール → クオンタイズ（スウィング）
    → ヒューマナイズ → ストラム → 長さの倍率 → ベロシティ。

    クオンタイズは**開始位置だけ**動かし、長さは保つ（長さを変えるなら ``length_scale``）。
    移調で 0〜127 を外れる音があるときは、1 音も動かさずに失敗する。
    """
    check_track_spec(track)
    if item is not None and (isinstance(item, bool) or not isinstance(item, (str, int))):
        raise TypeError('item は guid("{...}") か 0 始まりの index で指定してください')
    if not isinstance(relative, bool):
        raise TypeError("relative は true / false で指定してください")

    selection = _selection(select)
    note_ops = (quantize, transpose, velocity, length_scale, humanize, scale, strum)
    if "cc_kind" in selection or cc_edit is not None:
        if "cc_kind" not in selection or cc_edit is None:
            raise ValueError(
                'CC の編集は select={"cc": 1} と cc_edit={"add": -10} を両方指定してください'
            )
        if any(v is not None for v in note_ops) or relative or strength != 1.0 or swing != 0.0:
            raise ValueError("cc_edit はノートの編集（quantize / transpose など）と同時に使えません")
        return _edit_cc(tr, track, item, selection, _cc_edit(cc_edit))
    ops: dict[str, Any] = {}
    changed: list[str] = []

    if quantize is not None:
        grid = parse_duration(quantize)
        if grid["kind"] != "note":
            raise ValueError(
                f"quantize には音価を指定してください: {quantize!r}"
                '（例: "1/16" / "1/8" / "1/4t"）'
            )
        # 音価は拍子に左右されない（6/8 でも 1/4 は 1 QN）ので、ここで QN に直せる。
        ops["quantize"] = 4.0 * grid["num"] / grid["den"] * grid.get("mult", 1.0)
        ops["strength"] = _ratio("strength", strength, 0.0, 1.0)
        ops["swing"] = _ratio("swing", swing, 0.0, 1.0)
        changed.append("quantize")
    elif strength != 1.0 or swing != 0.0:
        raise ValueError("strength と swing は quantize と一緒に指定してください")

    if transpose is not None:
        if isinstance(transpose, bool) or not isinstance(transpose, int):
            raise TypeError("transpose は半音数（整数）で指定してください")
        if not -127 <= transpose <= 127:
            raise ValueError(f"transpose が範囲外です: {transpose}（-127〜127）")
        if transpose == 0:
            raise ValueError("transpose が 0 です（何も変わりません）")
        ops["transpose"] = transpose
        changed.append("transpose")

    if scale is not None:
        ops["scale"] = parse_scale(scale)
        changed.append("scale")

    if humanize is not None:
        ops["humanize"] = _humanize(humanize)
        changed.append("humanize")

    if strum is not None:
        ops["strum"] = _strum(strum)
        changed.append("strum")

    if isinstance(velocity, (list, tuple)):
        if relative:
            raise ValueError("velocity の傾斜（[始め, 終わり]）に relative は使えません")
        if len(velocity) != 2 or not all(
            isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 127 for v in velocity
        ):
            raise ValueError(
                "velocity の傾斜は [始め, 終わり]（1〜127 の整数 2 つ）で指定してください: "
                f"{velocity!r}"
            )
        ops["velocity_ramp"] = [int(velocity[0]), int(velocity[1])]
        changed.append("velocity")
    elif velocity is not None:
        if isinstance(velocity, bool) or not isinstance(velocity, int):
            raise TypeError("velocity は整数で指定してください")
        if relative:
            if not -126 <= velocity <= 126:
                raise ValueError(f"velocity の増減が範囲外です: {velocity}（-126〜126）")
        elif not 1 <= velocity <= 127:
            raise ValueError(
                f"velocity が範囲外です: {velocity}（1〜127）。"
                "増減で指定したいなら relative=true を付けてください"
            )
        ops["velocity"] = velocity
        changed.append("velocity")

    if length_scale is not None:
        if isinstance(length_scale, bool) or not isinstance(length_scale, (int, float)):
            raise TypeError("length_scale は倍率（数値）で指定してください")
        if length_scale <= 0:
            raise ValueError(f"length_scale は 0 より大きく指定してください: {length_scale}")
        ops["length_scale"] = float(length_scale)
        changed.append("length")

    if not changed:
        raise ValueError(
            "変更が 1 つも指定されていません"
            "（quantize / transpose / velocity / length_scale / humanize / scale / strum）"
        )
    hum = ops.get("humanize")
    if (
        isinstance(hum, dict)
        and hum.get("velocity")
        and ("velocity_ramp" in ops or ("velocity" in ops and not relative))
    ):
        # ベロシティは最後に当たるので、揺らしても全部上書きされる
        raise ValueError(
            "humanize の velocity と、velocity の絶対値・傾斜は同時に指定できません"
            "（後から上書きされて揺れが消えます）。relative=true の増減なら併用できます"
        )
    ops["relative"] = relative

    body = "\n".join(
        [
            f"local item_spec = {lua_literal(item)}",
            f"local sel = {lua_literal(selection)}",
            f"local ops = {lua_literal(ops)}",
            f"local targets = resolve_tracks({lua_literal(track)})",
            "local out = arr({})",
            "local changed_total, count_total = 0, 0",
            "local moved_total = {}",
            "for _, t in ipairs(targets) do",
            "  local tr = t.tr",
            "  local rec",
            "  if item_spec ~= nil then",
            "    rec = require_midi(tr, resolve_item(tr, item_spec))",
            "  else",
            "    rec = single_midi_item(tr)",
            "    if rec == nil then",
            '      error(string.format("トラック \'%s\' に MIDI アイテムがありません。"',
            '        .. "write_midi で作ってください", track_name(tr)), 0)',
            "    end",
            "  end",
            "  local idxs = select_notes(rec.take, sel)",
            "  if ops.transpose ~= nil then assert_transposable(rec.take, idxs, ops.transpose) end",
            "  local changed, moved = edit_notes(rec.take, idxs, ops, item_pos(rec.item))",
            "  for k, v in pairs(moved) do moved_total[k] = (moved_total[k] or 0) + v end",
            # クオンタイズや length_scale でノートがアイテムの外へ出ることがある。
            # はみ出したら伸ばす（縮めはしない）。
            "  grow_item_to_notes(rec.item, rec.take)",
            "  touch_item(tr, rec.item)",
            "  local info = item_summary(tr, rec)",
            "  info.changed = changed",
            "  out[#out + 1] = info",
            "  changed_total = changed_total + changed",
            "  count_total = count_total + info.note_count",
            "end",
            "_R.UpdateArrange()",
            "local res = { items = out, changed = changed_total, count = count_total }",
            "if next(moved_total) ~= nil then res.moved = moved_total end",
            # 同じ seed で呼べば同じ揺れになる
            "if ops.humanize ~= nil then res.seed = ops.humanize.seed end",
            "return res",
        ]
    )

    label = f"MCP: edit midi ({', '.join(changed)})"
    if relative and "velocity" in changed:
        label = f"MCP: edit midi ({', '.join(changed)}, relative)"
    return tr.call(build_chunk(body), undo=label)


def _ratio(name: str, value: Any, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} は {low}〜{high} の数値で指定してください: {value!r}")
    if not low <= value <= high:
        raise ValueError(f"{name} が範囲外です: {value}（{low}〜{high}）")
    return float(value)


# ------------------------------------------------------------- 仕上げ

_LETTERS = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}

#: スケールの音程（主音からの半音）。教会旋法は ionian = major、aeolian = minor
SCALES: dict[str, tuple[int, ...]] = {
    "major": (0, 2, 4, 5, 7, 9, 11),
    "minor": (0, 2, 3, 5, 7, 8, 10),
    "ionian": (0, 2, 4, 5, 7, 9, 11),
    "dorian": (0, 2, 3, 5, 7, 9, 10),
    "phrygian": (0, 1, 3, 5, 7, 8, 10),
    "lydian": (0, 2, 4, 6, 7, 9, 11),
    "mixolydian": (0, 2, 4, 5, 7, 9, 10),
    "aeolian": (0, 2, 3, 5, 7, 8, 10),
    "locrian": (0, 1, 3, 5, 6, 8, 10),
    "harmonic minor": (0, 2, 3, 5, 7, 8, 11),
    "melodic minor": (0, 2, 3, 5, 7, 9, 11),
    "major pentatonic": (0, 2, 4, 7, 9),
    "minor pentatonic": (0, 3, 5, 7, 10),
    "blues": (0, 3, 5, 6, 7, 10),
    "major blues": (0, 2, 3, 4, 7, 9),
}
_SCALE_ALIASES = {
    "maj": "major",
    "min": "minor",
    "m": "minor",
    "pentatonic": "major pentatonic",
    "major pent": "major pentatonic",
    "minor pent": "minor pentatonic",
    "minor blues": "blues",
}
_SCALE_EXAMPLES = '例: "A minor" / "C major pentatonic" / "D dorian" / ["C", "D", "Eb", "G", "A"]'


def _pitch_class(text: str) -> int:
    t = text.strip().replace("♯", "#").replace("♭", "b")
    if not t or t[0].upper() not in _LETTERS or any(c not in "#b" for c in t[1:]):
        raise ValueError(f"音名を解釈できません: {text!r}（{_SCALE_EXAMPLES}）")
    return (_LETTERS[t[0].upper()] + t.count("#") - t[1:].count("b")) % 12


def parse_scale(value: Any) -> list[int]:
    """スケールを、含まれる音（0〜11、C = 0）の昇順リストにする。

    名前は ``analyze_audio`` の ``key`` と同じ書き方（``"F minor"``）に加えて、
    教会旋法・ペンタトニック・ブルース。配列は音名の並び（オクターブは書かない）。
    """
    if isinstance(value, (list, tuple)):
        if not value:
            raise ValueError("scale の音が空です")
        pcs = set()
        for v in value:
            if isinstance(v, bool) or not isinstance(v, (str, int)):
                raise ValueError(f"scale の音を解釈できません: {v!r}（{_SCALE_EXAMPLES}）")
            pcs.add(v % 12 if isinstance(v, int) else _pitch_class(v))
        return sorted(pcs)
    if not isinstance(value, str):
        raise TypeError(f"scale は名前か音名の配列で指定してください（{_SCALE_EXAMPLES}）")
    text = " ".join(value.strip().split())
    if not text:
        raise ValueError(f"scale が空です（{_SCALE_EXAMPLES}）")
    head, _, rest = text.partition(" ")
    # "Am" / "F#m" のように主音にくっついた m
    if not rest and len(head) > 1 and head.endswith("m"):
        head, rest = head[:-1], "minor"
    tonic = _pitch_class(head)
    mode = rest.lower() or "major"
    mode = _SCALE_ALIASES.get(mode, mode)
    if mode not in SCALES:
        raise ValueError(f"スケールを解釈できません: {value!r}（モードは {' / '.join(SCALES)}）")
    return sorted((tonic + iv) % 12 for iv in SCALES[mode])


_MS_RE = re.compile(r"\s*([0-9]*\.?[0-9]+)\s*ms\s*", re.IGNORECASE)


def _small_time(value: Any, name: str) -> dict[str, float]:
    """``"10ms"`` / ``"0.01s"`` / 0.01（秒）/ ``"1/64"``（音価）を秒か QN にする。

    ヒューマナイズやストラムのずれなので 1 秒・1 拍までに限る（それより大きいのは書き間違い）。
    """
    if isinstance(value, str):
        m = _MS_RE.fullmatch(value)
        if m:
            value = float(m.group(1)) / 1000.0
    try:
        spec = parse_duration(value)
    except UnitError as exc:
        raise ValueError(f'{name} を解釈できません: {value!r}（例: "10ms" / "1/64"）') from exc
    if spec["kind"] == "sec":
        if spec["value"] > 1.0:
            raise ValueError(f"{name} が大きすぎます: {value!r}（1 秒まで）")
        return {"sec": float(spec["value"])}
    if spec["kind"] == "note":
        qn = 4.0 * spec["num"] / spec["den"] * spec.get("mult", 1.0)
        if qn > 1.0:
            raise ValueError(f"{name} が大きすぎます: {value!r}（1/4 まで）")
        return {"qn": qn}
    raise ValueError(f'{name} は秒か音価で指定してください: {value!r}（例: "10ms" / "1/64"）')


def _humanize(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError(
            'humanize は {"timing": "10ms", "velocity": 8, "seed": 42} の形で指定してください'
        )
    unknown = set(value) - {"timing", "velocity", "seed"}
    if unknown:
        raise ValueError(f"humanize の知らないキー: {sorted(unknown)}（timing / velocity / seed）")
    out: dict[str, Any] = {}
    if value.get("timing") is not None:
        out["timing"] = _small_time(value["timing"], "humanize.timing")
    vel = value.get("velocity")
    if vel is not None:
        if isinstance(vel, bool) or not isinstance(vel, int) or not 1 <= vel <= 64:
            raise ValueError(f"humanize.velocity は 1〜64 の整数で指定してください: {vel!r}")
        out["velocity"] = vel
    if not out:
        raise ValueError("humanize に timing も velocity もありません")
    seed = value.get("seed")
    if seed is None:
        seed = random.randrange(1, 2**31 - 1)
    elif isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError(f"humanize.seed は 0 以上の整数で指定してください: {seed!r}")
    out["seed"] = int(seed)
    return out


_STRUM_DIRECTIONS = ("down", "up", "alternate")


def _strum(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        unknown = set(value) - {"time", "direction"}
        if unknown:
            raise ValueError(f"strum の知らないキー: {sorted(unknown)}（time / direction）")
        if value.get("time") is None:
            raise ValueError('strum.time がありません（例: {"time": "30ms", "direction": "down"}）')
        direction = value.get("direction", "down")
        if direction not in _STRUM_DIRECTIONS:
            raise ValueError(
                f"strum.direction を解釈できません: {direction!r}"
                f"（{' / '.join(_STRUM_DIRECTIONS)}）"
            )
        out: dict[str, Any] = dict(_small_time(value["time"], "strum.time"))
    else:
        out = dict(_small_time(value, "strum"))
        direction = "down"
    out["direction"] = direction
    return out
