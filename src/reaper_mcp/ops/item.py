"""L1 ops: メディアアイテム。

**範囲の検査はここで全部やる**（``ops/midi.py`` と同じ理由）。
``SetMediaItemInfo_Value`` は範囲外の値を拒否もクランプもせず、
8 秒のアイテムに 100 秒のフェードも、``playrate = 0``（再生が止まる）も
そのまま保存する（実測）。失敗が成功として返る。

ファイルの検査だけは Lua 側にある。相対パスの基準がプロジェクト
（``GetProjectPathEx``）にあり、Python から知るには往復が 1 回増えるから。
``PCM_Source_CreateFromFile`` は**存在しないファイルでも成功する**ので、
``file_exists`` と「長さ > 0」の両方で判定する。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ..core.luagen import build_chunk, lua_literal
from ..core.units import (
    UnitError,
    parse_db,
    parse_delta,
    parse_duration,
    parse_fade_shape,
    parse_position,
)
from ..transport.base import Transport
from .track import UNSET, _Unset, check_track_spec

__all__ = [
    "list_items",
    "add_item",
    "edit_item",
    "check_item_spec",
    "KINDS",
    "MAX_FILES",
    "MAX_EMPTY",
    "COMPACT_OVER",
    "DEFAULT_LIMIT",
    "ATTR_NAMES",
]

#: ``list_items(kind=...)`` で絞れる種別。``empty`` は take の無いアイテム。
KINDS = ("audio", "midi", "empty")

#: 1 回の呼び出しで置けるファイル数。コストは 100 個で 4msなので
#: 性能ではなく、返り値と引数が人にも LLM にも読める大きさに留めるための上限。
MAX_FILES = 64

#: 空アイテム（メモの札）を 1 回で作れる数。コード進行なら 1 小節 1 個で数百個になる。
MAX_EMPTY = 512

#: 空アイテムをこれより多く作ったら、返す行を guid・位置・メモだけに縮める。
#: 157 個のコード札で全部の行を返すと約 5 万文字になり、読み手に届かなかった。
COMPACT_OVER = 16

#: ``list_items`` が返す最大件数。実プロジェクトのアイテムは数百〜数千個ある。
DEFAULT_LIMIT = 200

#: ``add_item`` / ``edit_item`` が共通で受ける属性。
ATTR_NAMES = (
    "position",
    "length",
    "offset",
    "gain",
    "fade_in",
    "fade_out",
    "fade_in_shape",
    "fade_out_shape",
    "mute",
    "loop",
    "name",
    "notes",
    "playrate",
    "pitch",
    "preserve_pitch",
    "selected",
    "snap_offset",
)

#: ``edit_item(takes=...)`` → REAPER のアクション（REAPER 7.80 で実測）。
#: 「トラックへ展開」（40224）は載せない。元のアイテムが残って二重に鳴り、
#: 名前の無いトラックが増えるため。
TAKE_ACTIONS = {
    "crop": 40131,
    "explode_in_order": 40643,
    "explode_in_place": 40642,
}

_ITEM_EXAMPLES = 'guid("{...}") / 0 始まりの index / "selected"、またはその配列'


def check_item_spec(item: Any) -> None:
    """アイテム指定が「guid / index / "selected" / その配列」の形か確かめる。"""
    if item is None:
        return
    values = item if isinstance(item, (list, tuple)) else [item]
    if isinstance(item, (list, tuple)) and not values:
        raise ValueError("item が空の配列です")
    for one in values:
        if isinstance(one, bool) or not isinstance(one, (str, int)):
            raise TypeError(f"item は {_ITEM_EXAMPLES} で指定してください: {one!r}")
        if isinstance(one, str) and not one.strip():
            raise ValueError(f"item が空です（{_ITEM_EXAMPLES}）")


# --------------------------------------------------------------------------
# 属性の正規化
#
# ここは「構文」の正規化と範囲検査まで。秒には直さない。
# 適用順は Lua 側の ITEM_ATTR_ORDER が持つ（長さを決めてからフェードを丸めるため）。
# --------------------------------------------------------------------------


def _length_or_zero(value: Any, what: str) -> dict[str, Any]:
    """長さ。**0 を許す**（フェード無し・オフセット無しは 0 で表す）。"""
    if isinstance(value, bool):
        raise TypeError(f"{what} に真偽値は指定できません")
    if isinstance(value, (int, float)) and float(value) == 0.0:
        return {"kind": "sec", "value": 0.0}
    try:
        return parse_duration(value)
    except UnitError as exc:
        raise UnitError(f"{what}: {exc}") from None


def _flag(value: Any, what: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{what} は true / false で指定してください: {value!r}")
    return value


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{what} は数値で指定してください: {value!r}")
    return float(value)


def build_attrs(
    *,
    relative: bool = False,
    position: Any = UNSET,
    length: Any = UNSET,
    offset: Any = UNSET,
    gain: Any = UNSET,
    fade_in: Any = UNSET,
    fade_out: Any = UNSET,
    fade_in_shape: Any = UNSET,
    fade_out_shape: Any = UNSET,
    mute: Any = UNSET,
    loop: Any = UNSET,
    name: Any = UNSET,
    notes: Any = UNSET,
    playrate: Any = UNSET,
    pitch: Any = UNSET,
    preserve_pitch: Any = UNSET,
    selected: Any = UNSET,
    snap_offset: Any = UNSET,
) -> tuple[dict[str, Any], list[str]]:
    """属性を Lua に渡す形にする。返り値は (attrs, 指定された名前の順序)。"""
    attrs: dict[str, Any] = {}
    given: list[str] = []

    if not isinstance(position, _Unset):
        # relative のときだけ符号付きの長さ（"-1 bar"）。絶対位置とは別の文法
        attrs["position"] = parse_delta(position) if relative else parse_position(position)
        given.append("position")

    if not isinstance(length, _Unset):
        attrs["length"] = parse_delta(length) if relative else parse_duration(length)
        given.append("length")

    if not isinstance(offset, _Unset):
        attrs["offset"] = _length_or_zero(offset, "offset")
        given.append("offset")

    if not isinstance(gain, _Unset):
        attrs["gain"] = parse_db(gain)
        given.append("gain")

    for key, value in (("fade_in", fade_in), ("fade_out", fade_out)):
        if not isinstance(value, _Unset):
            attrs[key] = _length_or_zero(value, key)
            given.append(key)

    for key, value in (("fade_in_shape", fade_in_shape), ("fade_out_shape", fade_out_shape)):
        if not isinstance(value, _Unset):
            attrs[key] = parse_fade_shape(value)
            given.append(key)

    for key, value in (
        ("mute", mute),
        ("loop", loop),
        ("preserve_pitch", preserve_pitch),
        ("selected", selected),
    ):
        if not isinstance(value, _Unset):
            attrs[key] = _flag(value, key)
            given.append(key)

    if not isinstance(name, _Unset):
        if not isinstance(name, str):
            raise TypeError("name は文字列で指定してください")
        attrs["name"] = name
        given.append("name")

    if not isinstance(notes, _Unset):
        if not isinstance(notes, str):
            raise TypeError("notes は文字列で指定してください（空文字で消す）")
        attrs["notes"] = notes
        given.append("notes")

    if not isinstance(playrate, _Unset):
        rate = _number(playrate, "playrate")
        if rate <= 0:
            raise ValueError(
                f"playrate は 0 より大きい値で指定してください: {rate:g}"
                "（0 にすると再生が止まります）"
            )
        if rate > 100:
            raise ValueError(f"playrate が大きすぎます: {rate:g}（0 より大きく 100 まで）")
        attrs["playrate"] = rate
        given.append("playrate")

    if not isinstance(pitch, _Unset):
        semitones = _number(pitch, "pitch")
        if not -48.0 <= semitones <= 48.0:
            raise ValueError(f"pitch が範囲外です: {semitones:g}（-48〜48 半音）")
        attrs["pitch"] = semitones
        given.append("pitch")

    if not isinstance(snap_offset, _Unset):
        attrs["snap_offset"] = _length_or_zero(snap_offset, "snap_offset")
        given.append("snap_offset")

    return attrs, given


# --------------------------------------------------------------------------
# list_items
# --------------------------------------------------------------------------


def list_items(
    tr: Transport,
    track: Any = None,
    *,
    item: Any = None,
    range: Sequence[float | str] | None = None,  # noqa: A002 - LLM から見える名前を優先
    kind: str | None = None,
    name: str | None = None,
    selected: bool = False,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """メディアアイテムを絞り込んで一覧する（読み取り。undo ブロックは作らない）。

    ``track`` も ``item`` も省略すると**プロジェクト全体**を返す。
    条件は AND。``limit`` を超えたぶんは切るが、``total`` と ``truncated`` で必ず伝える。
    """
    if track is not None:
        check_track_spec(track)
    check_item_spec(item)

    if kind is not None and kind not in KINDS:
        raise ValueError(f"kind は {' / '.join(KINDS)} のどれかで指定してください: {kind!r}")
    if name is not None and not isinstance(name, str):
        raise TypeError("name は文字列（部分一致）で指定してください")
    if not isinstance(selected, bool):
        raise TypeError("selected は true / false で指定してください")
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise TypeError("limit は整数で指定してください")
    if not 1 <= limit <= 1000:
        raise ValueError(f"limit は 1〜1000 で指定してください: {limit}")

    opts: dict[str, Any] = {"limit": limit, "selected": selected}
    if kind is not None:
        opts["kind"] = kind
    if name is not None:
        opts["name"] = name
    if range is not None:
        # どちらも**位置**。長さは受けない
        opts["from_spec"], opts["to_spec"] = _range_specs(range)

    body = "\n".join(
        [
            f"local track_spec = {lua_literal(track)}",
            f"local item_spec = {lua_literal(item)}",
            f"local opts = {lua_literal(opts)}",
            "if opts.from_spec ~= nil then",
            "  opts.from_t, opts.to_t = to_time(opts.from_spec), to_time(opts.to_spec)",
            "  if opts.to_t < opts.from_t then opts.from_t, opts.to_t = opts.to_t, opts.from_t end",
            "end",
            "local targets",
            "if track_spec == nil and item_spec == nil then",
            "  targets = all_items()",
            "else",
            "  targets = resolve_items(track_spec, item_spec)",
            "end",
            "local items, total = arr({}), 0",
            "for _, t in ipairs(targets) do",
            "  local row = item_row(t.tr, t.item, t.idx)",
            "  if item_matches(row, opts) then",
            "    total = total + 1",
            "    if #items < opts.limit then items[#items + 1] = row end",
            "  end",
            "end",
            "return { items = items, count = #items, total = total,",
            "         truncated = total > #items }",
        ]
    )
    return tr.call(build_chunk(body), undo=None)


def _range_specs(range_: Sequence[Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    if isinstance(range_, (str, bytes)) or not isinstance(range_, Sequence):
        raise TypeError('range は [開始, 終了] の 2 要素で指定してください（例 ["bar 5", "bar 9"]）')
    if len(range_) != 2:
        raise ValueError(
            f"range は [開始, 終了] の 2 要素で指定してください（{len(range_)} 個が渡されました）"
        )
    return parse_position(range_[0]), parse_position(range_[1])


# --------------------------------------------------------------------------
# add_item
# --------------------------------------------------------------------------


def add_item(
    tr: Transport,
    track: Any,
    file: str | Sequence[str] | None = None,
    *,
    at: str | float | None = None,
    length: str | float | Sequence[str | float] | None = None,
    **attrs: Any,
) -> dict[str, Any]:
    """音声ファイルをトラックに置く。複数ファイル・複数トラックでも 1 往復・1 undo。

    ``file`` が配列なら ``at`` から**順に隙間なく**並べる
    （``write_midi`` の書き込みカーソルと同じ規則）。
    ``at`` を省略すると編集カーソルの位置に置く。
    ``length`` を省略するとソースの長さそのまま（``.mid`` は QN を秒に直した値）。

    ``file`` を省くと**空アイテム**（テイクの無い、メモを書いておく札）を作る。
    このときは ``length`` が要る。``notes`` を配列にすると 1 つずつ別のアイテムにして
    ``at`` から隙間なく並べ、``length`` も同じ数の配列にできる（コード進行の札など）。
    """
    check_track_spec(track)

    unknown = [key for key in attrs if key not in ATTR_NAMES]
    if unknown:
        raise TypeError(
            f"知らない引数です: {', '.join(sorted(unknown))}"
            f"（使えるのは {', '.join(ATTR_NAMES)}）"
        )
    if "position" in attrs:
        # 置く位置は at。2 つの名前で同じことをさせない
        raise TypeError("add_item では position ではなく at を使ってください")

    at_spec = parse_position(at) if at is not None else None

    if file is None:
        return _add_empty_items(tr, track, at_spec, length, attrs)

    files = list(file) if isinstance(file, (list, tuple)) else [file]
    if not files:
        raise ValueError("file が空です（置くファイルのパスを指定してください）")
    if len(files) > MAX_FILES:
        raise ValueError(
            f"一度に置けるファイルは {MAX_FILES} 個までです（{len(files)} 個が渡されました）。"
            "分けて呼んでください"
        )
    for one in files:
        if not isinstance(one, str) or not one.strip():
            raise TypeError(
                "file は音声ファイルのパス（絶対パスかプロジェクトからの相対パス）"
                f"かその配列で指定してください: {one!r}"
            )
    files = [one.strip() for one in files]

    if isinstance(length, (list, tuple)):
        raise TypeError("length の配列は空アイテム（file を省いたとき）でだけ使えます")
    if isinstance(attrs.get("notes"), (list, tuple)):
        raise TypeError("notes の配列は空アイテム（file を省いたとき）でだけ使えます")
    len_spec = parse_duration(length) if length is not None else None
    attr_values, _given = build_attrs(relative=False, **attrs)

    body = "\n".join(
        [
            f"local files = {lua_literal(files)}",
            f"local at_spec = {lua_literal(at_spec)}",
            f"local len_spec = {lua_literal(len_spec)}",
            f"local attrs = {lua_literal(attr_values)}",
            f"local targets = resolve_tracks({lua_literal(track)})",
            "",
            "-- **1 本でも通らなければ 1 つも置かない**（部分適用を残さない）。",
            "-- ソースは検査用に開いて閉じ、実体はアイテムごとに作り直す。",
            "local media = {}",
            "for i, f in ipairs(files) do",
            "  local path = resolve_media_file(f)",
            "  local probe, len, is_qn = open_source(path)",
            "  _R.PCM_Source_Destroy(probe)",
            "  media[i] = { path = path, length = len, is_qn = is_qn }",
            "end",
            "",
            "-- at を省いたら編集カーソル。ファイルには本来の位置が無く、",
            "-- ユーザーが今見ている場所しか手掛かりが無い",
            "local start_t = (at_spec ~= nil) and to_time(at_spec) or _R.GetCursorPosition()",
            "",
            "-- 位置と長さを先に全部決める。二重配置もここで弾く（作る前に止める）",
            "local plans = {}",
            "for ti, t in ipairs(targets) do",
            "  local cursor, plan = start_t, {}",
            "  for i, m in ipairs(media) do",
            "    local src_len = source_seconds(m.length, m.is_qn, cursor)",
            "    local len = src_len",
            "    if len_spec ~= nil then len = to_len(len_spec, cursor) end",
            "    local dup = same_source_at(t.tr, cursor, m.path)",
            "    if dup ~= nil then",
            "      error(string.format(",
            '        "トラック \'%s\' の %s には既に同じファイル（%s）のアイテムがあります: %s。"',
            '        .. "重ねたいなら位置をずらすか、既存のものを edit_item で変えてください",',
            "        track_name(t.tr), time_to_mbt(cursor), path_name(m.path),",
            "        item_guid(dup)), 0)",
            "    end",
            "    plan[i] = { pos = cursor, len = len, src_len = src_len, path = m.path }",
            "    cursor = cursor + len",
            "  end",
            "  plans[ti] = plan",
            "end",
            "",
            "local out = arr({})",
            "for ti, t in ipairs(targets) do",
            "  for _, p in ipairs(plans[ti]) do",
            "    local src = _R.PCM_Source_CreateFromFile(p.path)",
            "    local item, take = new_audio_item(t.tr, src, p.pos, p.len)",
            "    apply_item_attrs(item, attrs, false)",
            "    touch_item(t.tr, item)",
            "    local row = item_row(t.tr, item, nil)",
            "    row.created = true",
            "    local offs = _R.GetMediaItemTakeInfo_Value(take, \"D_STARTOFFS\")",
            "    local rate = _R.GetMediaItemTakeInfo_Value(take, \"D_PLAYRATE\")",
            "    if rate <= 0 then rate = 1 end",
            "    local content = (p.src_len - offs) / rate",
            "    row.content_length = content",
            "    -- 伸ばしたぶんは黙って無音になり、LOOP が立っていれば黙って繰り返す。",
            "    -- どちらも返り値に出ないと嘘になる",
            "    if row.loop then",
            "      if content > 0 then row.repeats = p.len / content end",
            "    elseif p.len > content + 1e-6 then",
            "      row.tail_silence = p.len - content",
            "    end",
            "    row.overlaps = arr(overlapping_guids(t.tr, p.pos, p.pos + p.len, item))",
            "    out[#out + 1] = row",
            "  end",
            "end",
            "_R.UpdateArrange()",
            "return { items = out, count = #out }",
        ]
    )

    total = len(files) * (len(track) if isinstance(track, (list, tuple)) else 1)
    label = f"MCP: add {total} item" + ("s" if total > 1 else "")
    return tr.call(build_chunk(body), undo=label)


def _add_empty_items(
    tr: Transport,
    track: Any,
    at_spec: dict[str, Any] | None,
    length: Any,
    attrs: dict[str, Any],
) -> dict[str, Any]:
    """テイクの無いアイテムを並べる。notes が配列なら 1 つずつ別のアイテムにする。"""
    attrs = dict(attrs)
    notes = attrs.pop("notes", None)
    note_list = list(notes) if isinstance(notes, (list, tuple)) else [notes]
    if not note_list:
        raise ValueError("notes が空の配列です")
    if len(note_list) > MAX_EMPTY:
        raise ValueError(
            f"一度に作れる空アイテムは {MAX_EMPTY} 個までです"
            f"（{len(note_list)} 個が渡されました）。分けて呼んでください"
        )
    for one in note_list:
        if one is not None and not isinstance(one, str):
            raise TypeError(f"notes は文字列かその配列で指定してください: {one!r}")

    if length is None:
        raise ValueError(
            "file を省くと空アイテムを作ります。その長さ length を指定してください"
            '（例 "1 bar"）。音声ファイルを置くなら file を指定してください'
        )
    lengths = list(length) if isinstance(length, (list, tuple)) else [length] * len(note_list)
    if len(lengths) != len(note_list):
        raise ValueError(
            f"length の配列（{len(lengths)} 個）と notes の配列（{len(note_list)} 個）の"
            "数が違います"
        )
    len_specs = [parse_duration(one) for one in lengths]

    take_only = sorted(
        k for k in ("name", "offset", "playrate", "pitch", "preserve_pitch") if k in attrs
    )
    if take_only:
        raise ValueError(
            f"空アイテムにはテイクが無いので {', '.join(take_only)} は設定できません"
            "（文字を書くなら notes を使ってください）"
        )
    attr_values, _given = build_attrs(relative=False, **attrs)

    total = len(note_list) * (len(track) if isinstance(track, (list, tuple)) else 1)
    body = "\n".join(
        [
            f"local notes = {lua_literal([n or '' for n in note_list])}",
            f"local len_specs = {lua_literal(len_specs)}",
            f"local at_spec = {lua_literal(at_spec)}",
            f"local attrs = {lua_literal(attr_values)}",
            f"local compact = {lua_literal(total > COMPACT_OVER)}",
            f"local targets = resolve_tracks({lua_literal(track)})",
            "local start_t = (at_spec ~= nil) and to_time(at_spec) or _R.GetCursorPosition()",
            "local out = arr({})",
            "for _, t in ipairs(targets) do",
            "  local cursor = start_t",
            "  for i, note in ipairs(notes) do",
            "    local len = to_len(len_specs[i], cursor)",
            "    local item = new_empty_item(t.tr, cursor, len)",
            '    if note ~= "" then _R.GetSetMediaItemInfo_String(item, "P_NOTES", note, true) end',
            "    apply_item_attrs(item, attrs, false)",
            "    touch_item(t.tr, item)",
            "    local overlaps = overlapping_guids(t.tr, cursor, cursor + len, item)",
            "    local row",
            "    if compact then",
            "      -- 数百個の札に 1 行 20 キーを返すと読めない。取っ手と位置とメモだけにする",
            "      row = { guid = item_guid(item), track = track_name(t.tr),",
            "        position_mbt = time_to_mbt(cursor), end_mbt = time_to_mbt(cursor + len) }",
            '      if note ~= "" then row.notes = note end',
            "      if #overlaps > 0 then row.overlaps = arr(overlaps) end",
            "    else",
            "      row = item_row(t.tr, item, nil)",
            "      row.created = true",
            "      row.overlaps = arr(overlaps)",
            "    end",
            "    out[#out + 1] = row",
            "    cursor = cursor + len",
            "  end",
            "end",
            "_R.UpdateArrange()",
            "local res = { items = out, count = #out }",
            "if compact then res.compact = true end",
            "return res",
        ]
    )
    label = f"MCP: add {total} empty item" + ("s" if total > 1 else "")
    return tr.call(build_chunk(body), undo=label)


# --------------------------------------------------------------------------
# edit_item
# --------------------------------------------------------------------------


def edit_item(
    tr: Transport,
    track: Any = None,
    item: Any = None,
    *,
    to_track: str | int | None = None,
    split: str | float | None = None,
    delete: bool = False,
    relative: bool = False,
    active_take: str | int | None = None,
    takes: str | None = None,
    rename_from: list[str] | None = None,
    **attrs: Any,
) -> dict[str, Any]:
    """既存アイテムの属性を変える。割る・消す・別トラックへ移すのもここ。

    ``track`` だけを指定するとそのトラックのアイテム全部が対象になる
    （「同じ変更を全部に」という複数形の既定）。
    ``relative=True`` のとき ``position`` / ``length`` / ``gain`` は増減として扱う。

    ``active_take`` は先に切り替えるので、同じ呼び出しの ``name`` や ``pitch`` は
    切り替えた後のテイクに付く。``rename_from`` は時間順（同じ位置なら上のトラックから）に
    名前を当てる。どちらも、1 つでも当てはまらなければ何も変えずに止まる。
    """
    if track is not None:
        check_track_spec(track)
    check_item_spec(item)
    if track is None and item is None:
        raise ValueError(
            "track か item のどちらかを指定してください"
            f"（item は {_ITEM_EXAMPLES}）"
        )
    if not isinstance(delete, bool):
        raise TypeError("delete は true / false で指定してください")
    if not isinstance(relative, bool):
        raise TypeError("relative は true / false で指定してください")

    unknown = [key for key in attrs if key not in ATTR_NAMES]
    if unknown:
        raise TypeError(
            f"知らない引数です: {', '.join(sorted(unknown))}"
            f"（使えるのは {', '.join(ATTR_NAMES)}）"
        )
    attr_values, given = build_attrs(relative=relative, **attrs)
    names = _rename_list(rename_from)
    if names is not None and "name" in given:
        raise ValueError("name と rename_from は同時に指定できません")
    if active_take is not None and (
        isinstance(active_take, bool)
        or not isinstance(active_take, (str, int))
        or (isinstance(active_take, str) and not active_take.strip())
    ):
        raise TypeError("active_take はテイク名か 0 始まりの番号で指定してください")
    extra = active_take is not None or names is not None

    if takes is not None:
        if takes not in TAKE_ACTIONS:
            raise ValueError(f"takes は {' / '.join(TAKE_ACTIONS)} のどれかです: {takes!r}")
        if given or extra or delete or relative or split is not None or to_track is not None:
            raise ValueError("takes は他の引数と一緒に使えません。2 回に分けて呼んでください")
        return _edit_takes(tr, track, item, takes)

    if delete:
        if given or extra or split is not None or to_track is not None:
            raise ValueError(
                "delete=True は他の引数と一緒に使えません（消すものは変えられません）"
            )
        return _delete_items(tr, track, item)

    if split is not None:
        if given or extra or to_track is not None:
            raise ValueError(
                "split は他の引数と一緒に使えません。"
                "割ってから変えるなら、2 回に分けて呼んでください"
            )
        return _split_items(tr, track, item, parse_position(split))

    if to_track is not None:
        if isinstance(to_track, bool) or not isinstance(to_track, (str, int)):
            raise TypeError("to_track はトラック名(str)かインデックス(int)を 1 つ指定してください")
    elif not given and not extra:
        raise ValueError(
            "変更が 1 つも指定されていません"
            f"（{', '.join(ATTR_NAMES)} / to_track / split / delete"
            " / active_take / takes / rename_from）"
        )
    if relative and not ({"position", "length", "gain"} & set(given)):
        raise ValueError(
            "relative=True は position / length / gain と一緒に使ってください"
            "（他の属性に増減はありません）"
        )

    plan_lua = _TAKE_PLAN_LUA.format(
        active=lua_literal(active_take), names=lua_literal(names)
    ).splitlines()
    body = "\n".join(
        [
            f"local attrs = {lua_literal(attr_values)}",
            f"local relative = {lua_literal(relative)}",
            f"local to_track_spec = {lua_literal(to_track)}",
            f"local targets = resolve_items({lua_literal(track)}, {lua_literal(item)})",
            "local dst = (to_track_spec ~= nil) and resolve_track(to_track_spec) or nil",
            *(plan_lua if extra else ()),
            "local done = {}",
            "for _, t in ipairs(targets) do",
            "  local tr, item = t.tr, t.item",
            "  local moved = false",
            "  if dst ~= nil and dst ~= tr then",
            "    -- GUID は移動しても変わらない（実測）",
            "    if not _R.MoveMediaItemToTrack(item, dst) then",
            '      error(string.format("アイテム %s を \'%s\' へ移せませんでした",',
            "        item_guid(item), track_name(dst)), 0)",
            "    end",
            "    touch_item(tr, item)",
            "    tr, moved = dst, true",
            "  end",
            *(["  if new_active[item] ~= nil then _R.SetActiveTake(new_active[item]) end"]
              if extra else ()),
            "  local changed, clamped = apply_item_attrs(item, attrs, relative)",
            *(_TAKE_APPLY_LUA.splitlines() if extra else ()),
            "  if moved then changed[#changed + 1] = \"track\" end",
            "  touch_item(tr, item)",
            "  done[#done + 1] = { tr = tr, item = item, changed = changed, clamped = clamped }",
            "end",
            "-- 行は**全部動かし終えてから**作る。index は位置順なので、",
            "-- 途中で読むと「動かしている最中の順番」が返り値に残る",
            "local out = arr({})",
            "for _, d in ipairs(done) do",
            "  local row = item_row(d.tr, d.item, nil)",
            "  row.changed = arr(d.changed)",
            "  if #d.clamped > 0 then row.clamped = arr(d.clamped) end",
            "  out[#out + 1] = row",
            "end",
            "_R.UpdateArrange()",
            "return { items = out, count = #out, skipped = arr({}) }",
        ]
    )

    label_parts = list(given) + (["track"] if to_track is not None else [])
    if active_take is not None:
        label_parts.append("active take")
    if names is not None:
        label_parts.append("names")
    label = f"MCP: edit item ({', '.join(label_parts)}"
    label += ", relative)" if relative else ")"
    return tr.call(build_chunk(body), undo=label)


#: 切り替えるテイクと新しい名前を、**何も変えずに**先に全部決める。
_TAKE_PLAN_LUA = """\
local active_spec, new_names = {active}, {names}
local new_active, new_name = {{}}, {{}}
if active_spec ~= nil then
  for _, t in ipairs(targets) do
    local n = _R.GetMediaItemNumTakes(t.item)
    local labels, exact, partial = {{}}, {{}}, {{}}
    for i = 0, n - 1 do
      local tk = _R.GetMediaItemTake(t.item, i)
      if tk ~= nil then
        local nm = item_display_name(tk, take_source_info(tk))
        labels[#labels + 1] = string.format("%d:%s", i, nm)
        if type(active_spec) == "number" then
          if i == active_spec then exact[1] = tk end
        elseif nm:lower() == active_spec:lower() then exact[#exact + 1] = tk
        elseif nm:lower():find(active_spec:lower(), 1, true) then partial[#partial + 1] = tk end
      end
    end
    local hits = (#exact > 0) and exact or partial
    if #hits ~= 1 then
      error(string.format("アイテム %s（%s）の%s '%s' が%s。あるテイク: %s",
        item_guid(t.item), time_to_mbt(item_pos(t.item)),
        type(active_spec) == "number" and "テイク番号" or "テイク", tostring(active_spec),
        #hits == 0 and "ありません" or string.format(" %d 個に一致します。番号で指定してください", #hits),
        #labels > 0 and table.concat(labels, " / ") or "(なし)"), 0)
    end
    new_active[t.item] = hits[1]
  end
end
if new_names ~= nil then
  if #new_names ~= #targets then
    error(string.format("名前が %d 個、対象のアイテムが %d 個で合いません。何も変えていません",
      #new_names, #targets), 0)
  end
  local order = {{}}
  for _, t in ipairs(targets) do
    take_for(t.item, "name")  -- テイクの無いアイテムがあれば、ここで止まる
    order[#order + 1] = {{ item = t.item, pos = item_pos(t.item), track = track_index(t.tr), idx = t.idx }}
  end
  table.sort(order, function(a, b)
    if math.abs(a.pos - b.pos) > 1e-9 then return a.pos < b.pos end
    if a.track ~= b.track then return a.track < b.track end
    return a.idx < b.idx
  end)
  for i, o in ipairs(order) do new_name[o.item] = new_names[i] end
end"""


_TAKE_APPLY_LUA = """\
  if new_active[item] ~= nil then changed[#changed + 1] = "active_take" end
  if new_name[item] ~= nil then
    _R.GetSetMediaItemTakeInfo_String(take_for(item, "name"), "P_NAME", new_name[item], true)
    changed[#changed + 1] = "name"
  end"""


def _rename_list(names: Any) -> list[str] | None:
    if names is None:
        return None
    if not isinstance(names, (list, tuple)) or not names:
        raise TypeError('rename_from は名前の配列で指定してください（例 ["SE_01", "SE_02"]）')
    if not all(isinstance(n, str) and n.strip() for n in names):
        raise ValueError("rename_from に空の名前か、文字列でないものがあります")
    return list(names)


def _edit_takes(tr: Transport, track: Any, item: Any, how: str) -> dict[str, Any]:
    """テイクを整理する。アクションは**選択アイテム**に効くので、選択を控えて戻す。"""
    body = "\n".join(
        [
            f"local targets = resolve_items({lua_literal(track)}, {lua_literal(item)})",
            "local todo, skipped = {}, arr({})",
            "for _, t in ipairs(targets) do",
            "  if _R.GetMediaItemNumTakes(t.item) > 1 then",
            "    todo[#todo + 1] = t",
            "  else",
            "    skipped[#skipped + 1] = { guid = item_guid(t.item), track = track_name(t.tr),",
            '      reason = "テイクが 1 つ以下です" }',
            "  end",
            "end",
            "if #todo == 0 then return { items = arr({}), count = 0, skipped = skipped } end",
            "",
            "-- アクションの後はアイテムが作り直されるので、結果は「元から居たもの以外」で見分ける",
            "local todo_set, others, selected = {}, {}, {}",
            "for _, t in ipairs(todo) do todo_set[t.item] = true end",
            "for _, row in ipairs(all_items()) do",
            "  if not todo_set[row.item] then others[item_guid(row.item)] = true end",
            "end",
            "for _, row in ipairs(selected_item_rows()) do selected[item_guid(row.item)] = true end",
            "_R.SelectAllMediaItems(0, false)",
            "for _, t in ipairs(todo) do _R.SetMediaItemSelected(t.item, true) end",
            f"local ok, err = pcall(function() _R.Main_OnCommand({TAKE_ACTIONS[how]}, 0) end)",
            "_R.SelectAllMediaItems(0, false)",
            "local out = arr({})",
            "for _, row in ipairs(all_items()) do",
            "  local g = item_guid(row.item)",
            "  if selected[g] then _R.SetMediaItemSelected(row.item, true) end",
            "  if not others[g] then",
            "    local r = item_row(row.tr, row.item, row.idx)",
            f"    if {lua_literal(how == 'explode_in_order')} then",
            "      -- 後ろへ並べるので、次のアイテムに被ることがある。止めずに知らせる",
            "      local hits = overlapping_guids(row.tr, item_pos(row.item), item_end(row.item), row.item)",
            "      if #hits > 0 then r.overlaps = arr(hits) end",
            "    end",
            "    out[#out + 1] = r",
            "    touch_item(row.tr, row.item)",
            "  end",
            "end",
            "_R.UpdateArrange()",
            "if not ok then error(err, 0) end",
            "return { items = out, count = #out, processed = #todo, skipped = skipped }",
        ]
    )
    return tr.call(build_chunk(body), undo=f"MCP: takes {how.replace('_', ' ')}")


def _delete_items(tr: Transport, track: Any, item: Any) -> dict[str, Any]:
    body = "\n".join(
        [
            f"local targets = resolve_items({lua_literal(track)}, {lua_literal(item)})",
            "local out = arr({})",
            "-- 消す前に記録する（delete_track と同じ作法）",
            "for _, t in ipairs(targets) do out[#out + 1] = item_row(t.tr, t.item, t.idx) end",
            "for _, t in ipairs(targets) do",
            "  touch_item(t.tr, t.item)",
            "  _R.DeleteTrackMediaItem(t.tr, t.item)",
            "end",
            "_R.UpdateArrange()",
            "return { deleted = out, count = #out }",
        ]
    )
    return tr.call(build_chunk(body), undo="MCP: delete items")


def _split_items(
    tr: Transport, track: Any, item: Any, split_spec: dict[str, Any]
) -> dict[str, Any]:
    body = "\n".join(
        [
            f"local split_spec = {lua_literal(split_spec)}",
            f"local targets = resolve_items({lua_literal(track)}, {lua_literal(item)})",
            "local at = to_time(split_spec)",
            "local halves, skipped = {}, arr({})",
            "for _, t in ipairs(targets) do",
            "  local right, why = split_item(t.item, at)",
            "  if right == nil then",
            "    -- 割れないものは飛ばす。「カーソルの位置で割れるものだけ割る」が",
            "    -- DAW の普通の挙動なので、1 つ外れても全体は失敗にしない",
            "    skipped[#skipped + 1] = { guid = item_guid(t.item),",
            "      track = track_name(t.tr), reason = why }",
            "  else",
            "    touch_item(t.tr, t.item)",
            "    touch_item(t.tr, right)",
            "    halves[#halves + 1] = { tr = t.tr, left = t.item, right = right }",
            "  end",
            "end",
            "-- 割ると右半分が挿し込まれて index がずれるので、行は全部割り終えてから作る",
            "local out = arr({})",
            "for _, h in ipairs(halves) do",
            "  local left_row = item_row(h.tr, h.left, nil)",
            '  left_row.changed = arr({ "split" })',
            "  local right_row = item_row(h.tr, h.right, nil)",
            "  right_row.created = true",
            "  right_row.split_from = left_row.guid",
            "  out[#out + 1] = left_row",
            "  out[#out + 1] = right_row",
            "end",
            "_R.UpdateArrange()",
            "return { items = out, count = #out, skipped = skipped }",
        ]
    )
    return tr.call(build_chunk(body), undo="MCP: split items")
