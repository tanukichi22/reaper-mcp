"""L1 ops: トラック。

``set_track`` は **複数トラック × 複数属性** の変更を
1 チャンク = 1 往復 = 1 undo にまとめる。

対象を 1 本しか取れないと「ギター 2 本を 3dB 下げて」が 2 往復 2 undo になり、
「1 往復でまとめて変える」という主張が成立しない。
"""

from __future__ import annotations

import re
from typing import Any

from ..core.luagen import build_chunk, lua_literal
from ..core.units import parse_db, parse_pan
from ..transport.base import Transport

__all__ = [
    "check_track_spec",
    "set_track",
    "add_track",
    "delete_track",
    "route",
    "SEND_MODES",
    "UNSET",
    "TrackSpec",
]

#: トラックの指定。名前（部分一致可）か 0 始まりの index、またはその配列。
TrackSpec = "str | int | list[str | int]"


class _Unset:
    """None を「明示的に指定された値」として扱うためのセンチネル。"""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "UNSET"

    def __bool__(self) -> bool:
        return False


UNSET = _Unset()

# 既存トラックをフォルダの親にする / 解く。I_FOLDERDEPTH は「このトラックの後で深さがいくつ変わるか」
# なので、生の値を書かせると閉じ忘れで後ろのトラックが全部フォルダに吸い込まれる。
# 「直後の n 本を子にする」とだけ言わせ、開閉の対はここで保つ。
# 全部を表 d の上で計算してから書き込むので、エラーのときは 1 本も変わらない。
_FOLDER_CHILDREN_LUA = """\
local function set_folder_children(ptr, pidx, n)
  local total = _R.CountTracks(0)
  local d = {}
  for i = 0, total - 1 do
    d[i] = math.floor(_R.GetMediaTrackInfo_Value(_R.GetTrack(0, i), "I_FOLDERDEPTH") + 0.5)
  end
  local orig = {}
  for i = 0, total - 1 do orig[i] = d[i] end
  -- 既にフォルダの親なら、まず解く（子は 1 段上がる。閉じていたトラックの -1 を 1 つ戻す）
  if d[pidx] > 0 then
    local run, j = d[pidx], pidx
    while run > 0 and j < total - 1 do
      j = j + 1
      run = run + d[j]
    end
    d[pidx] = 0
    if j > pidx then d[j] = d[j] + 1 end
  end
  if n > 0 then
    if pidx + n > total - 1 then
      error(string.format("%s の後ろには %d 本しかありません（%d 本を子にはできません）",
        track_name(ptr), total - 1 - pidx, n), 0)
    end
    -- 親自身がフォルダを閉じている（最後の子）なら、直後のトラックはもう外側にいる
    local run = d[pidx]
    for k = pidx + 1, pidx + n do
      if run < 0 then
        error(string.format("%s の後ろ %d 本は、今いるフォルダの外にはみ出します"
          .. "（%s の手前でフォルダが閉じています）",
          track_name(ptr), n, track_name(_R.GetTrack(0, k))), 0)
      end
      run = run + d[k]
    end
    if run > 0 then
      error(string.format("%s の後ろ %d 本で切ると、フォルダ %s の途中で割れます",
        track_name(ptr), n, track_name(_R.GetTrack(0, pidx + n))), 0)
    end
    d[pidx] = 1
    d[pidx + n] = d[pidx + n] - 1
  end
  for i = 0, total - 1 do
    if d[i] ~= orig[i] then
      _R.SetMediaTrackInfo_Value(_R.GetTrack(0, i), "I_FOLDERDEPTH", d[i])
    end
  end
  local children = arr({})
  for k = pidx + 1, pidx + n do children[#children + 1] = track_name(_R.GetTrack(0, k)) end
  return children
end"""


def check_track_spec(track: Any) -> None:
    """トラック指定が「名前 / index / その配列」の形をしているか確かめる。"""
    if isinstance(track, (str, int)) and not isinstance(track, bool):
        return
    if isinstance(track, (list, tuple)) and track:
        if all(isinstance(t, (str, int)) and not isinstance(t, bool) for t in track):
            return
        raise TypeError("track の配列にはトラック名(str)かインデックス(int)だけを入れてください")
    if isinstance(track, (list, tuple)):
        raise ValueError("track が空の配列です")
    raise TypeError(
        "track はトラック名(str)・インデックス(int)、またはその配列で指定してください"
    )


def set_track(
    tr: Transport,
    track: Any,
    *,
    name: str | None | _Unset = UNSET,
    volume: float | str | None | _Unset = UNSET,
    pan: float | str | None | _Unset = UNSET,
    mute: bool | None | _Unset = UNSET,
    solo: bool | None | _Unset = UNSET,
    armed: bool | None | _Unset = UNSET,
    selected: bool | None | _Unset = UNSET,
    folder_children: int | None | _Unset = UNSET,
    relative: bool = False,
) -> dict[str, Any]:
    """トラックの複数属性をまとめて変更し、変更後の状態を返す。

    ``track`` は配列でもよい。その場合は同じ値を全対象に適用する（1 往復・1 undo）。
    指定しなかった属性は触らない（UNSET センチネルで区別する）。

    ``relative=True`` のとき ``volume`` と ``pan`` は現在値からの増減として扱う。

    ``folder_children=n`` はトラックをフォルダの親にし、直後の n 本を子にする
    （既にフォルダなら組み直す）。0 でフォルダを解く。子の名前を ``children`` に返す。
    """
    check_track_spec(track)

    statements: list[str] = []
    changed: list[str] = []

    if not isinstance(name, _Unset):
        if not isinstance(name, str):
            raise TypeError("name は文字列で指定してください")
        if isinstance(track, (list, tuple)) and len(track) > 1:
            raise ValueError(
                "name は複数トラックにまとめて指定できません"
                "（全部同じ名前になってしまいます）。1 本ずつ指定してください"
            )
        statements.append(
            f'_R.GetSetMediaTrackInfo_String(tr, "P_NAME", {lua_literal(name)}, true)'
        )
        changed.append("name")

    if not isinstance(volume, _Unset):
        db = parse_db(volume)
        if relative:
            statements.append(f"add_db(tr, {lua_literal(db)})")
        else:
            statements.append(
                f'_R.SetMediaTrackInfo_Value(tr, "D_VOL", db2vol({lua_literal(db)}))'
            )
        changed.append("volume")

    if not isinstance(pan, _Unset):
        value = parse_pan(pan)
        if relative:
            statements.append(f"add_pan(tr, {lua_literal(value)})")
        else:
            statements.append(f'_R.SetMediaTrackInfo_Value(tr, "D_PAN", {lua_literal(value)})')
        changed.append("pan")

    for flag, param, value in (
        ("mute", "B_MUTE", mute),
        ("armed", "I_RECARM", armed),
    ):
        if not isinstance(value, _Unset):
            if not isinstance(value, bool):
                raise TypeError(f"{flag} は true / false で指定してください")
            statements.append(
                f'_R.SetMediaTrackInfo_Value(tr, "{param}", {lua_literal(1 if value else 0)})'
            )
            changed.append(flag)

    if not isinstance(solo, _Unset):
        if not isinstance(solo, bool):
            raise TypeError("solo は true / false で指定してください")
        # I_SOLO: 0=off, 2=solo-in-place（REAPER の既定挙動に合わせる）
        statements.append(
            f'_R.SetMediaTrackInfo_Value(tr, "I_SOLO", {lua_literal(2 if solo else 0)})'
        )
        changed.append("solo")

    if not isinstance(selected, _Unset):
        if not isinstance(selected, bool):
            raise TypeError("selected は true / false で指定してください")
        statements.append(f"_R.SetTrackSelected(tr, {lua_literal(selected)})")
        changed.append("selected")

    prelude: list[str] = []
    ret_children = ""
    if not isinstance(folder_children, _Unset):
        if isinstance(folder_children, bool) or not isinstance(folder_children, int):
            raise TypeError("folder_children は 0 以上の整数で指定してください")
        if folder_children < 0:
            raise ValueError("folder_children は 0 以上の整数で指定してください（0 でフォルダを解く）")
        if isinstance(track, (list, tuple)) and len(track) > 1:
            raise ValueError("folder_children は 1 本ずつ指定してください")
        prelude = [_FOLDER_CHILDREN_LUA, "local children"]
        statements.append(f"children = set_folder_children(tr, t.idx, {folder_children})")
        changed.append("folder_children")
        ret_children = ", children = children"

    if not statements:
        raise ValueError(
            "変更する属性が 1 つも指定されていません"
            "（name / volume / pan / mute / solo / armed / selected / folder_children）"
        )

    indented = "\n".join(f"  {line}" for line in statements)
    body = "\n".join(
        [
            *prelude,
            f"local targets = resolve_tracks({lua_literal(track)})",
            "local out = arr({})",
            "for _, t in ipairs(targets) do",
            "  local tr = t.tr",
            indented,
            "  out[#out + 1] = track_summary(tr, t.idx)",
            "end",
            f"return {{ tracks = out, changed = arr({lua_literal(changed)}), count = #out{ret_children} }}",
        ]
    )

    label = ", ".join(changed)
    if relative:
        label += ", relative"
    count = len(track) if isinstance(track, (list, tuple)) else 1
    undo = f"MCP: set track ({label})" + (f" x{count}" if count > 1 else "")
    return tr.call(build_chunk(body), undo=undo)


# --------------------------------------------------------------------- 作成


def add_track(
    tr: Transport,
    name: str | list[str] | None = None,
    *,
    at: int | None = None,
    count: int = 1,
    folder: bool = False,
) -> dict[str, Any]:
    """トラックを作る。複数本でも 1 往復・1 undo。

    ``name`` が配列ならその数だけ作る。文字列 + ``count`` なら
    ``"Drum 1"`` … ``"Drum 4"`` と連番で名付ける。
    ``at`` を省略すると末尾に足す。

    既にある名前は拒否する。guid があるので同名でも指すことはできるが、
    「バスをもう一度作る」という取り違えをその場で止めるほうが短い。
    エラーには既存トラックの guid が入るので、そのまま使えば往復は増えない。
    """
    if isinstance(name, (list, tuple)):
        if not name:
            raise ValueError("name が空の配列です")
        if not all(isinstance(n, str) for n in name):
            raise TypeError("name の配列には文字列だけを入れてください")
        names: list[str] = list(name)
    else:
        if name is not None and not isinstance(name, str):
            raise TypeError("name は文字列か文字列の配列で指定してください")
        if isinstance(count, bool) or not isinstance(count, int):
            raise TypeError("count は整数で指定してください")
        if not 1 <= count <= 128:
            raise ValueError(f"count は 1〜128 で指定してください（{count} が指定されました）")
        if name is None:
            names = [""] * count
        elif count == 1:
            names = [name]
        else:
            names = [f"{name} {i}" for i in range(1, count + 1)]

    if at is not None:
        if isinstance(at, bool) or not isinstance(at, int):
            raise TypeError("at は 0 始まりの整数で指定してください")
        if at < 0:
            raise ValueError("at は 0 以上で指定してください")

    if folder and len(names) < 2:
        raise ValueError("folder=True は 2 本以上作るときにだけ使えます")

    # 同じ名前を 2 本作ると名前では指し分けられない（guid でなら指せる）。
    # 1 回の呼び出しの中の重複はここで、既存トラックとの重複は Lua 側で弾く。
    seen: dict[str, str] = {}
    for nm in names:
        if not nm:
            continue
        if nm.lower() in seen:
            raise ValueError(
                f"同じ名前のトラックを 2 本作ろうとしています: {nm!r}。"
                "同名だと名前で指し分けられないので、別の名前にしてください"
                "（連番が欲しいなら name と count を使ってください）"
            )
        seen[nm.lower()] = nm

    body = "\n".join(
        [
            f"local names = {lua_literal(names)}",
            f"local at = {lua_literal(at)}",
            f"local folder = {lua_literal(folder)}",
            # 1 本でも名前がぶつかったら何も作らずに失敗する（部分適用を残さない）
            "for _, nm in ipairs(names) do assert_name_free(nm) end",
            "local total = _R.CountTracks(0)",
            "local base = at or total",
            "if base > total then base = total end",
            "local out = arr({})",
            "for i, nm in ipairs(names) do",
            "  local idx = base + i - 1",
            # InsertTrackAtIndex は値を返さない（実機で確認）。GetTrack で取り直す。
            "  _R.InsertTrackAtIndex(idx, true)",
            "  local t = _R.GetTrack(0, idx)",
            '  if nm ~= "" then _R.GetSetMediaTrackInfo_String(t, "P_NAME", nm, true) end',
            "  if folder then",
            '    if i == 1 then _R.SetMediaTrackInfo_Value(t, "I_FOLDERDEPTH", 1)',
            '    elseif i == #names then _R.SetMediaTrackInfo_Value(t, "I_FOLDERDEPTH", -1) end',
            "  end",
            "  out[#out + 1] = track_summary(t, idx)",
            "end",
            "_R.TrackList_AdjustWindows(false)",
            "return { tracks = out, count = #out, track_count = _R.CountTracks(0) }",
        ]
    )

    label = f"MCP: add {len(names)} track" + ("s" if len(names) > 1 else "")
    return tr.call(build_chunk(body), undo=label)


def delete_track(tr: Transport, track: Any) -> dict[str, Any]:
    """トラックを消す。複数本でも 1 往復・1 undo。

    削除すると index がずれるので、**先に全対象を解決してポインタを集めてから**消す。
    """
    check_track_spec(track)

    body = "\n".join(
        [
            f"local targets = resolve_tracks({lua_literal(track)})",
            "local out = arr({})",
            "for _, t in ipairs(targets) do",
            "  out[#out + 1] = track_summary(t.tr, t.idx)",  # 消す前に記録する
            "end",
            "for _, t in ipairs(targets) do",
            "  _R.DeleteTrack(t.tr)",
            "end",
            "_R.TrackList_AdjustWindows(false)",
            "return { deleted = out, count = #out, track_count = _R.CountTracks(0) }",
        ]
    )

    count = len(track) if isinstance(track, (list, tuple)) else 1
    label = f"MCP: delete {count} track" + ("s" if count > 1 else "")
    return tr.call(build_chunk(body), undo=label)


# ------------------------------------------------------------------ ルーティング

#: I_SENDMODE の値。0=post-fader(post-pan) / 1=pre-fx / 3=post-fx(pre-fader)
SEND_MODES = {"post-fader": 0, "pre-fx": 1, "post-fx": 3}


def route(
    tr: Transport,
    src: Any,
    dest: str | int,
    *,
    volume: float | str | None | _Unset = UNSET,
    pan: float | str | None | _Unset = UNSET,
    mode: str | None | _Unset = UNSET,
    midi_only: bool | None | _Unset = UNSET,
    sidechain: bool | str | None | _Unset = UNSET,
    src_channels: str | None | _Unset = UNSET,
    dst_channels: str | None | _Unset = UNSET,
    remove: bool = False,
) -> dict[str, Any]:
    """``src`` から ``dest`` へセンドを張る（``remove=True`` なら外す）。

    ``src`` は配列でよい（「ドラム 4 本を Bus へ」が 1 往復・1 undo になる）。
    既に同じ宛先へのセンドがあれば作り直さず、その設定だけを変える
    （``CreateTrackSend`` は重複を許すので、この確認は必須）。
    """
    check_track_spec(src)
    if isinstance(dest, bool) or not isinstance(dest, (str, int)):
        raise TypeError("dest はトラック名(str)かインデックス(int)を 1 つだけ指定してください")

    settings: list[str] = []
    changed: list[str] = []

    if not isinstance(volume, _Unset):
        db = lua_literal(parse_db(volume))
        settings.append(f'_R.SetTrackSendInfo_Value(s, 0, i, "D_VOL", db2vol({db}))')
        changed.append("volume")
    if not isinstance(pan, _Unset):
        value = lua_literal(parse_pan(pan))
        settings.append(f'_R.SetTrackSendInfo_Value(s, 0, i, "D_PAN", {value})')
        changed.append("pan")
    if not isinstance(mode, _Unset):
        if mode not in SEND_MODES:
            raise ValueError(
                f"mode を解釈できません: {mode!r}（{' / '.join(SEND_MODES)} のどれか）"
            )
        settings.append(f'_R.SetTrackSendInfo_Value(s, 0, i, "I_SENDMODE", {SEND_MODES[mode]})')
        changed.append("mode")
    if not isinstance(midi_only, _Unset):
        if not isinstance(midi_only, bool):
            raise TypeError("midi_only は true / false で指定してください")
        # I_SRCCHAN = -1 でオーディオを切り、MIDI だけを送る
        settings.append(
            f'_R.SetTrackSendInfo_Value(s, 0, i, "I_SRCCHAN", {-1 if midi_only else 0})'
        )
        changed.append("midi_only")

    # サイドチェイン。送り先のチャンネル位置。None なら触らない
    sc_pos = None if isinstance(sidechain, _Unset) or sidechain is None else parse_sidechain(sidechain)
    if sc_pos is not None:
        if midi_only is True:
            raise ValueError(
                "sidechain と midi_only=True は同時に指定できません（MIDI だけでは検出に届きません）"
            )
        settings.append(f'_R.SetTrackSendInfo_Value(s, 0, i, "I_DSTCHAN", {sc_pos})')
        if isinstance(midi_only, _Unset):
            # MIDI だけのセンドのままでは音が届かない。オーディオを送る形に戻す
            settings.append(
                'if _R.GetTrackSendInfo_Value(s, 0, i, "I_SRCCHAN") == -1 then '
                '_R.SetTrackSendInfo_Value(s, 0, i, "I_SRCCHAN", 0) end'
            )
        changed.append("sidechain")
        if sc_pos > 0 and isinstance(mode, _Unset):
            # 新しく張るサイドチェインはプリフェーダー（post-fx）。送り元のフェーダーを
            # 下げるとダッキングまで浅くなるのを避ける。既にあるセンドの mode は触らない
            settings.append(
                "if created then "
                f'_R.SetTrackSendInfo_Value(s, 0, i, "I_SENDMODE", {SEND_MODES["post-fx"]}) end'
            )

    src_chan = None if isinstance(src_channels, _Unset) else parse_channels(src_channels, "src_channels")
    dst_chan = None if isinstance(dst_channels, _Unset) else parse_channels(dst_channels, "dst_channels")
    if src_chan is not None:
        if midi_only is True:
            raise ValueError("src_channels と midi_only=True は同時に指定できません")
        settings.append(f'_R.SetTrackSendInfo_Value(s, 0, i, "I_SRCCHAN", {src_chan})')
        changed.append("src_channels")
    if dst_chan is not None:
        if sc_pos is not None:
            raise ValueError("dst_channels と sidechain は同時に指定できません（どちらも送り先の位置です）")
        settings.append(f'_R.SetTrackSendInfo_Value(s, 0, i, "I_DSTCHAN", {dst_chan})')
        changed.append("dst_channels")

    if remove and settings:
        raise ValueError("remove=True と設定値は同時に指定できません")

    if remove:
        action = [
            "  local i = find_send(s, dst)",
            "  if i == nil then",
            '    error(string.format("%s から %s へのセンドはありません",',
            "      track_name(s), track_name(dst)), 0)",
            "  end",
            "  out[#out + 1] = send_summary(s, i)",
            "  _R.RemoveTrackSend(s, 0, i)",
        ]
    else:
        action = [
            "  local i = find_send(s, dst)",
            "  local created = false",
            "  if i == nil then",
            "    i = _R.CreateTrackSend(s, dst)",
            "    created = true",
            "    if i < 0 then",
            '      error(string.format("%s から %s へセンドを作れませんでした",',
            "        track_name(s), track_name(dst)), 0)",
            "    end",
            "  end",
            *[f"  {line}" for line in settings],
            "  local info = send_summary(s, i)",
            "  info.created = created",
            "  out[#out + 1] = info",
        ]

    before: list[str] = []
    after = ["return { sends = out, count = #out }"]
    if src_chan is not None or dst_chan is not None:
        # 送り元・送り先のチャンネル数が足りなければ増やす（減らさない）
        before = [_RAISE_NCHAN_LUA]
        if dst_chan is not None:
            before.append(f"raise_nchan(dst, {_channels_needed(dst_chan)})")
        if src_chan is not None:
            action.insert(0, f"  raise_nchan(s, {_channels_needed(src_chan)})")
        after = [
            "return { sends = out, count = #out, channels_raised = (#raised > 0) and raised or nil }"
        ]
    if sc_pos is not None and sc_pos > 0:
        need = sc_pos + 2
        before = before + [
            # 送り先のチャンネル数が足りなければ増やす（減らさない）。足りないまま
            # I_DSTCHAN を入れても REAPER は true を返し、音は届かない
            'local nchan0 = _R.GetMediaTrackInfo_Value(dst, "I_NCHAN")',
            f'if nchan0 < {need} then _R.SetMediaTrackInfo_Value(dst, "I_NCHAN", {need}) end',
        ]
        channels = lua_literal(f"{sc_pos + 1}/{sc_pos + 2}")
        after = [
            f"local listeners = sidechain_listeners(dst, {{{sc_pos}, {sc_pos + 1}}})",
            'local nchan1 = _R.GetMediaTrackInfo_Value(dst, "I_NCHAN")',
            "local effective = false",
            "for _, l in ipairs(listeners) do",
            '  if l.detector ~= "main" then effective = true end',
            "end",
            f"local sc = {{ channels = {channels}, listeners = listeners, effective = effective }}",
            "if nchan1 ~= nchan0 then sc.nchan = { nchan0, nchan1 } end",
            "return { sends = out, count = #out, sidechain = sc"
            + (", channels_raised = (#raised > 0) and raised or nil }" if src_chan is not None else " }"),
        ]

    body = "\n".join(
        [
            f"local sources = resolve_tracks({lua_literal(src)})",
            f"local dst = resolve_track({lua_literal(dest)})",
            *before,
            "local out = arr({})",
            "for _, t in ipairs(sources) do",
            "  local s = t.tr",
            "  if s == dst then",
            '    error(string.format("%s から自分自身へは送れません", track_name(s)), 0)',
            "  end",
            *action,
            "end",
            *after,
        ]
    )

    verb = "remove send" if remove else "send"
    label = f"MCP: {verb}" + (f" ({', '.join(changed)})" if changed else "")
    count = len(src) if isinstance(src, (list, tuple)) else 1
    result = tr.call(build_chunk(body), undo=label + (f" x{count}" if count > 1 else ""))
    sc = result.get("sidechain") if isinstance(result, dict) else None
    if isinstance(sc, dict):
        hint = sidechain_hint(sc)
        if hint:
            sc["hint"] = hint
    return result


#: チャンネル数を増やして、増やした分を返り値に残す
_RAISE_NCHAN_LUA = """\
local raised = arr({})
local function raise_nchan(t, need)
  local now = _R.GetMediaTrackInfo_Value(t, "I_NCHAN")
  if now >= need then return end
  _R.SetMediaTrackInfo_Value(t, "I_NCHAN", need)
  raised[#raised + 1] = { track = track_name(t), from = now, to = need }
end"""


def parse_channels(value: Any, what: str) -> int | None:
    """``"3/4"`` → 2、``"3"`` → 2 + 1024（モノラル）。REAPER の I_SRCCHAN / I_DSTCHAN の形。"""
    if value is None:
        return None
    m = re.fullmatch(r"\s*(\d+)\s*(?:/\s*(\d+)\s*)?", value) if isinstance(value, str) else None
    if m:
        a = int(m.group(1))
        if m.group(2) is None and 1 <= a <= 128:
            return a - 1 + 1024
        if m.group(2) is not None and int(m.group(2)) == a + 1 and 1 <= a <= 127:
            return a - 1
    raise ValueError(
        f'{what} を解釈できません: {value!r}（"3/4" のような隣り合った 2ch か、"3" で 1ch。128ch まで）'
    )


def _channels_needed(chan: int) -> int:
    """その位置を使うのに要るトラックのチャンネル数（偶数）。"""
    last = chan % 1024 + (1 if chan >= 1024 else 2)
    return last + last % 2


def parse_sidechain(value: Any) -> int:
    """``sidechain`` を送り先のチャンネル位置（``I_DSTCHAN``、0 始まり）に直す。

    ``True`` / ``"3/4"`` → 2、``"5/6"`` → 4、``False`` → 0（普通のセンドに戻す）。
    """
    if value is True:
        return 2
    if value is False:
        return 0
    if isinstance(value, str):
        m = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", value)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if b == a + 1 and a % 2 == 1 and 1 <= a <= 127:
                return a - 1
    raise ValueError(
        f'sidechain を解釈できません: {value!r}'
        '（true / "3/4" / "5/6" … / false。奇数から始まる隣り合った 2ch）'
    )


#: 検出入力を補助（ピン 3/4）にする SignIn の表示値。実機で確認
AUX_DETECTOR = 2


def sidechain_hint(sc: dict[str, Any]) -> str | None:
    """効いていないサイドチェインの直し方。**勝手には直さない**（ReaEQ の帯域と同じ方針）。"""
    if sc.get("effective"):
        return None
    listeners = sc.get("listeners") or []
    if not listeners:
        return (
            f"送り先に {sc.get('channels')}ch を読む FX がまだありません。"
            "ReaComp / ReaGate などを挿すと、入力ピン 3/4 が既定で 3/4ch に割り当たります"
            "（挿したあと検出入力を補助にしてください）"
        )
    first = listeners[0]
    return (
        f"{first.get('fx')}（index {first.get('index')}）の検出入力がメインのままです。"
        f'set_fx で params={{"SignIn": {AUX_DETECTOR}}} にすると補助入力（ピン 3/4）を読みます'
    )


# --------------------------------------------------------------------- フリーズ

#: ステレオ / マルチチャンネルでフリーズ / 解除（REAPER 7.80 で実測）
FREEZE_STEREO, FREEZE_MULTI, UNFREEZE = 41223, 40877, 41644
#: フリーズは書き出しなので、長い曲では時間がかかる
FREEZE_TIMEOUT = 600.0

# **フリーズできないトラックで実行すると、REAPER がダイアログを出して止まる**
#（"Nothing to render!" / "nothing to unfreeze!"。REAPER 7.80 で実測）。
# なので、鳴るものが届くトラックだけを選んでから実行する。
_FREEZE_LUA = """
local n = _R.CountTracks(0)
local index, parent, stack = {}, {}, {}
for i = 0, n - 1 do
  local t = _R.GetTrack(0, i)
  index[t] = i
  parent[i] = stack[#stack]
  local d = math.floor(_R.GetMediaTrackInfo_Value(t, "I_FOLDERDEPTH") + 0.5)
  if d > 0 then stack[#stack + 1] = i end
  for _ = 1, -d do stack[#stack] = nil end
end

local function frozen(t)
  if _R.GetMediaTrackInfo_Value(t, "I_FREEZECOUNT") > 0 then return true end
  -- I_FREEZECOUNT を知らない版は 0 を返すので、チャンクでも確かめる
  local ok, chunk = _R.GetTrackStateChunk(t, "", false)
  return ok and chunk:find("\\n%s*<FREEZE") ~= nil
end

-- 鳴るものが届くか。自分のアイテム・受けているセンド・フォルダの子をたどる
local function has_sound(i, seen)
  local t = _R.GetTrack(0, i)
  if seen[i] or _R.GetMediaTrackInfo_Value(t, "B_MUTE") > 0.5 then return false end
  seen[i] = true
  for k = 0, _R.CountTrackMediaItems(t) - 1 do
    local item = _R.GetTrackMediaItem(t, k)
    local take = _R.GetActiveTake(item)
    if _R.GetMediaItemInfo_Value(item, "B_MUTE") < 0.5 and take ~= nil
      and _R.GetMediaItemTake_Source(take) ~= nil then return true end
  end
  for j = 0, n - 1 do
    local s = _R.GetTrack(0, j)
    if parent[j] == i and _R.GetMediaTrackInfo_Value(s, "B_MAINSEND") > 0.5
      and has_sound(j, seen) then return true end
    for k = 0, _R.GetTrackNumSends(s, 0) - 1 do
      if _R.GetTrackSendInfo_Value(s, 0, k, "P_DESTTRACK") == t
        and _R.GetTrackSendInfo_Value(s, 0, k, "B_MUTE") < 0.5
        and has_sound(j, seen) then return true end
    end
  end
  return false
end

local todo, skipped = {}, arr({})
for _, t in ipairs(targets) do
  local why = nil
  if freeze then
    if frozen(t.tr) then why = "既にフリーズされています"
    elseif _R.GetMediaTrackInfo_Value(t.tr, "B_MUTE") > 0.5 then why = "ミュートされています"
    elseif not has_sound(t.idx, {}) then why = "鳴るアイテムがありません" end
  elseif not frozen(t.tr) then why = "フリーズされていません" end
  if why then
    skipped[#skipped + 1] = { track = track_name(t.tr), index = t.idx, reason = why }
  else todo[#todo + 1] = t end
end

local selected = {}
for i = 0, n - 1 do
  local t = _R.GetTrack(0, i)
  if _R.IsTrackSelected(t) then selected[#selected + 1] = t end
end
local function select_only(list)
  for i = 0, _R.CountTracks(0) - 1 do _R.SetTrackSelected(_R.GetTrack(0, i), false) end
  for _, t in ipairs(list) do _R.SetTrackSelected(t, true) end
end
local offline = arr({})
local ok, err = pcall(function()
  if freeze then
    -- フリーズも書き出しなので、素材がオフラインだと無音になる
    if #todo > 0 then offline = media_online() end
    -- 3ch 以上を使うトラックは、ステレオにすると 3/4ch から先が消える
    for _, action in ipairs({ FREEZE_STEREO, FREEZE_MULTI }) do
      local list = {}
      for _, t in ipairs(todo) do
        local multi = _R.GetMediaTrackInfo_Value(t.tr, "I_NCHAN") > 2
        if multi == (action == FREEZE_MULTI) then list[#list + 1] = t.tr end
      end
      if #list > 0 then select_only(list); _R.Main_OnCommand(action, 0) end
    end
  else
    -- 重ねてフリーズされていることがある。全部ほどけるまで繰り返す
    for _ = 1, 32 do
      local list = {}
      for _, t in ipairs(todo) do if frozen(t.tr) then list[#list + 1] = t.tr end end
      if #list == 0 then break end
      select_only(list)
      _R.Main_OnCommand(UNFREEZE, 0)
    end
  end
end)
select_only(selected)
if not ok then error(err, 0) end

local out = arr({})
for _, t in ipairs(todo) do
  if frozen(t.tr) ~= freeze then
    error(string.format("トラック '%s' を%sできませんでした", track_name(t.tr),
      freeze and "フリーズ" or "解除"), 0)
  end
  local row = track_summary(t.tr, t.idx)
  if freeze then
    row.files = arr({})
    for k = 0, _R.CountTrackMediaItems(t.tr) - 1 do
      local take = _R.GetActiveTake(_R.GetTrackMediaItem(t.tr, k))
      if take ~= nil then
        row.files[#row.files + 1] = _R.GetMediaSourceFileName(_R.GetMediaItemTake_Source(take), "")
      end
    end
    if #row.files == 0 then row.silent = true end
  end
  out[#out + 1] = row
end
_R.TrackList_AdjustWindows(false)
_R.UpdateArrange()
return { tracks = out, count = #out, skipped = skipped, offline = offline }
""".replace("FREEZE_STEREO", str(FREEZE_STEREO)).replace("FREEZE_MULTI", str(FREEZE_MULTI)).replace(
    "UNFREEZE", str(UNFREEZE)
)


def freeze_tracks(
    tr: Transport, track: Any, freeze: bool, *, timeout: float = FREEZE_TIMEOUT
) -> dict[str, Any]:
    """トラックをフリーズする / 解く。FX とアイテムは REAPER が控えておき、解くと元に戻る。

    フリーズはフェーダーの手前で書き出し、FX を外して書いたファイルを鳴らす形に変える。
    undo でも戻るが、書かれた音声ファイルは残る。
    """
    check_track_spec(track)
    if not isinstance(freeze, bool):
        raise TypeError("freeze は true / false で指定してください")
    body = "\n".join(
        [
            f"local targets = resolve_tracks({lua_literal(track)})",
            f"local freeze = {lua_literal(freeze)}",
            _FREEZE_LUA,
        ]
    )
    label = "MCP: freeze tracks" if freeze else "MCP: unfreeze tracks"
    from .render import add_offline_warning  # render が track を読むので、ここで読む

    result = tr.call(build_chunk(body), undo=label, timeout=timeout)
    add_offline_warning(result, result.pop("offline", None))
    return result
