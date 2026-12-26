"""L1: manifest（効果音のレイヤー構成）をまとめて置く — 1 往復・1 undo。

manifest は「どのトラックを作り、どのファイルをどこに置くか」を書いた JSON。
動画に効果音を付ける作業などで AI やスクリプトが作り、ここで REAPER に書き込む。
`add_track` / `set_track` / `add_fx` / `add_item` / `markers` を数十〜数百回呼ぶ代わりに、
**全部を 1 つの Lua チャンクにして 1 回で送る**。undo も 1 回で全体が戻る。

manifest の形::

    {
      "reference": {"file": "ref.mp4", "position": 0, "mute": true},   # 任意。video_track があれば置かない
      "video_track": "SFX_Sample",      # 任意。動画のあるトラック
      "video_source": "00.mp4",         # 任意。動画のファイル名。このファイルのアイテムの頭（トリム分をさかのぼった動画の 0 秒）を 0 秒にする
      "groups": [{"name": "01 Whoosh", "color": [70, 120, 220], "volume": 0,
                  "tracks": [{"name": "Whoosh", "pan": 0, "volume": 0,
                              "fx": [{"name": "ReaEQ", "params": {"freq_high_pass_5": "300Hz"}}]}]}],
      "items": [{"track": "Whoosh", "file": "a.wav", "position": 0.83, "offset": 0.1, "length": 0.6,
                 "gain_db": -4, "pitch": 0, "playrate": 1, "fade_in": 0.003, "fade_out": 0.08, "name": "H1 whoosh"}],
      "markers": [{"t": 0.825, "name": "H1 thrust"}]
    }

時刻（items の position と markers の t）は秒。video_track か video_source があれば動画の頭からの秒。

動画の 0 秒の決め方:
- video_source あり: そのファイル名（フォルダは見ず、大文字小文字は区別しない）を元にしたアイテムを探す。
  video_track があればそのトラックだけ、無ければ全トラックから。アイテムの頭をトリムしていれば、その分さかのぼった
  位置（動画の 0 秒）を 0 秒にする。1 本のトラックに動画を何本並べていてもよい。見つからない・2 つ以上あるときは何も作らずに止める。
  同じ名前のマーカー（replace で消す・あれば足さない）は、この動画のアイテムの範囲にあるものだけを見る。
  トラックは名前で指すので、動画ごとにトラック名を変える（動画のファイル名を頭に付けるなど）。
- video_track だけ: そのトラックで一番早いアイテムの位置（前からの動き。動画が 1 本だけのとき）。

**途中で失敗したら何も残さない。** ファイルと動画トラックを先に全部確かめてから作り、
作り始めてから失敗したら作ったトラックを消して止める（部分適用を残さない）。
``replace=True`` のときは、同じ名前の既存トラックとマーカーを、新しいものを全部作り終えてから消す。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core.luagen import build_chunk, lua_literal
from ..core.units import parse_db, parse_duration, parse_pan
from ..transport.base import Transport
from .fx import check_plugin_names, normalize_params
from .item import build_attrs

__all__ = ["place_manifest", "load_manifest", "REF_TRACK", "MAX_ITEMS"]

REF_TRACK = "REF (original)"
MAX_ITEMS = 2000
MAX_TRACKS = 256

_ITEM_KEYS = {"track", "file", "position", "offset", "length", "gain_db", "pitch", "playrate",
              "fade_in", "fade_out", "name", "preserve_pitch", "mute"}


def load_manifest(manifest: str | dict[str, Any]) -> tuple[dict[str, Any], Path | None]:
    """パスなら読む。返り値は (manifest, 相対パスの基準フォルダ)。"""
    if isinstance(manifest, dict):
        return manifest, None
    if not isinstance(manifest, str) or not manifest.strip():
        raise TypeError("manifest は JSON ファイルのパスか、manifest そのもの（オブジェクト）で指定してください")
    path = Path(manifest.strip())
    if not path.is_file():
        raise FileNotFoundError(f"manifest が見つかりません: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as e:
        raise ValueError(f"manifest の JSON が読めません（{path}）: {e}") from e
    if not isinstance(data, dict):
        raise TypeError("manifest の中身はオブジェクト（{...}）にしてください")
    return data, path.parent


def _abs(file: Any, base: Path | None, what: str) -> str:
    if not isinstance(file, str) or not file.strip():
        raise TypeError(f"{what} の file はファイルのパスで指定してください: {file!r}")
    s = file.strip()
    if base is None or Path(s).is_absolute():
        return s  # 書かれたとおりに渡す（区切り文字も変えない）。相対なら REAPER 側がプロジェクト基準で探す
    return str((base / s).resolve())


def _seconds(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{what} は秒（数値）で指定してください: {value!r}")
    return float(value)


def _color(value: Any, what: str) -> list[int] | None:
    if value is None:
        return None
    if (not isinstance(value, (list, tuple)) or len(value) != 3
            or not all(isinstance(c, (int, float)) and not isinstance(c, bool) and 0 <= c <= 255 for c in value)):
        raise ValueError(f"{what} の color は [r, g, b]（0〜255）で指定してください: {value!r}")
    return [int(c) for c in value]


def _plan(m: dict[str, Any], base: Path | None) -> dict[str, Any]:
    """manifest を検査して、Lua に渡す形に直す。"""
    # 知らない欄は読まずに返り値の ignored に出す（manifest は作る側の記録欄も持つ。打ち間違いはそこで気づける）
    ignored = sorted(set(m) - {"reference", "video_track", "video_source", "groups", "items", "markers"})
    ignored_item_keys: set[str] = set()

    video = m.get("video_track")
    if video is not None and (not isinstance(video, str) or not video.strip()):
        raise TypeError("video_track はトラック名（文字列）で指定してください")
    vsrc = m.get("video_source")
    if vsrc is not None:
        if not isinstance(vsrc, str) or not vsrc.strip():
            raise TypeError("video_source は動画のファイル名（文字列）で指定してください")
        vsrc = Path(vsrc.strip().replace("\\", "/")).name

    ref = None
    if m.get("reference") and not video and not vsrc:
        r = m["reference"]
        if not isinstance(r, dict):
            raise TypeError("reference は {\"file\": ..., \"mute\": true} の形で指定してください")
        ref = {"file": _abs(r.get("file"), base, "reference"),
               "position": _seconds(r.get("position", 0.0), "reference.position"),
               "mute": bool(r.get("mute", True))}

    groups_in = m.get("groups") or []
    if not isinstance(groups_in, list):
        raise TypeError("groups は配列で指定してください")
    groups = []
    names: set[str] = {REF_TRACK.lower()} if ref else set()
    track_names: set[str] = set()

    def claim(nm: Any, what: str) -> str:
        if not isinstance(nm, str) or not nm.strip():
            raise TypeError(f"{what} の name は空でない文字列で指定してください")
        if nm.lower() in names:
            raise ValueError(f"トラック名が重複しています: {nm!r}（名前で指すので manifest の中で一意にしてください）")
        names.add(nm.lower())
        return nm

    for gi, g in enumerate(groups_in):
        if not isinstance(g, dict):
            raise TypeError(f"groups[{gi}] はオブジェクトで指定してください")
        gname = claim(g.get("name"), f"groups[{gi}]")
        tracks = []
        for ti, t in enumerate(g.get("tracks") or []):
            if not isinstance(t, dict):
                raise TypeError(f"groups[{gi}].tracks[{ti}] はオブジェクトで指定してください")
            tname = claim(t.get("name"), f"{gname} の tracks[{ti}]")
            track_names.add(tname)
            fx = []
            for fi, f in enumerate(t.get("fx") or []):
                if isinstance(f, str):
                    f = {"name": f}
                if not isinstance(f, dict):
                    raise TypeError(f"{tname} の fx[{fi}] は {{\"name\": ..., \"params\": {{...}}}} で指定してください")
                fname = check_plugin_names(f.get("name"))
                if len(fname) != 1:
                    raise ValueError(f"{tname} の fx[{fi}] の name は 1 つにしてください")
                fx.append({"name": fname[0],
                           "params": normalize_params(f["params"]) if f.get("params") else []})
            tracks.append({
                "name": tname,
                "volume": parse_db(t["volume"]) if t.get("volume") is not None else None,
                "pan": parse_pan(t["pan"]) if t.get("pan") is not None else None,
                "fx": fx,
            })
        groups.append({
            "name": gname,
            "color": _color(g.get("color"), gname),
            "volume": parse_db(g["volume"]) if g.get("volume") is not None else None,
            "tracks": tracks,
        })
    if len(names) > MAX_TRACKS:
        raise ValueError(f"トラックが多すぎます（{len(names)} 本。{MAX_TRACKS} 本まで）")

    items_in = m.get("items") or []
    if not isinstance(items_in, list):
        raise TypeError("items は配列で指定してください")
    if len(items_in) > MAX_ITEMS:
        raise ValueError(f"アイテムが多すぎます（{len(items_in)} 個。{MAX_ITEMS} 個まで。manifest を分けてください）")
    items = []
    for ii, it in enumerate(items_in):
        if not isinstance(it, dict):
            raise TypeError(f"items[{ii}] はオブジェクトで指定してください")
        ignored_item_keys.update(set(it) - _ITEM_KEYS)
        track = it.get("track")
        if track not in track_names:
            raise ValueError(f"items[{ii}] の track {track!r} は groups にありません")
        attrs: dict[str, Any] = {}
        for key in ("offset", "fade_in", "fade_out", "pitch", "playrate", "name", "mute"):
            if it.get(key) is not None:
                attrs[key] = it[key]
        if it.get("gain_db") is not None:
            attrs["gain"] = float(it["gain_db"])
        if it.get("preserve_pitch") is not None:
            attrs["preserve_pitch"] = it["preserve_pitch"]
        elif it.get("pitch") not in (None, 0) or it.get("playrate") not in (None, 1, 1.0):
            # 素材の音程を変える／速度を変えるときは、音程を保たない（テープのように変わる）のが既定
            attrs["preserve_pitch"] = False
        attr_values, _ = build_attrs(relative=False, **attrs)
        items.append({
            "track": track,
            "file": _abs(it.get("file"), base, f"items[{ii}]"),
            "position": _seconds(it.get("position"), f"items[{ii}].position"),
            "length": parse_duration(it["length"]) if it.get("length") is not None else None,
            "attrs": attr_values,
        })

    markers = []
    for mi, mk in enumerate(m.get("markers") or []):
        if not isinstance(mk, dict) or not isinstance(mk.get("name"), str):
            raise TypeError(f"markers[{mi}] は {{\"t\": 秒, \"name\": \"...\"}} で指定してください")
        markers.append({"t": _seconds(mk.get("t"), f"markers[{mi}].t"), "name": mk["name"]})

    if not groups and not items and not ref and not markers:
        raise ValueError("manifest が空です（groups / items / markers のどれかが要ります）")
    plan = {"video_track": video, "video_source": vsrc, "reference": ref, "groups": groups, "items": items, "markers": markers}
    ignored += [f"items[].{k}" for k in sorted(ignored_item_keys)]
    return plan, ignored


_BODY = r"""
local M = __MANIFEST__
local replace = __REPLACE__

local function find_track_exact(nm)
  for i = 0, _R.CountTracks(0) - 1 do
    local t = _R.GetTrack(0, i)
    local _, cur = _R.GetSetMediaTrackInfo_String(t, "P_NAME", "", false)
    if cur == nm then return t end
  end
  return nil
end

-- 1) 動画の 0 秒がタイムラインのどこか
local origin = 0
-- 下のブロックの中だけで使う関数・変数は do ... end に閉じる（チャンク全体のローカル変数は 200 個まで）
if M.video_source ~= nil then do
  local function src_basename(item)
    local take = _R.GetActiveTake(item)
    if take == nil or _R.TakeIsMIDI(take) then return nil end
    local src = _R.GetMediaItemTake_Source(take)
    if src == nil then return nil end
    local path = _R.GetMediaSourceFileName(src, "")
    if path == nil or path == "" then return nil end
    return (path:match("([^/\\]+)$") or path)
  end
  local want = string.lower(M.video_source)
  local scope = {}
  if M.video_track ~= nil then
    local vt = find_track_exact(M.video_track)
    if vt == nil then error(string.format("動画トラック '%s' がありません", M.video_track), 0) end
    scope[1] = vt
  else
    for i = 0, _R.CountTracks(0) - 1 do scope[#scope + 1] = _R.GetTrack(0, i) end
  end
  local hits, seen, names = {}, {}, {}
  for _, t in ipairs(scope) do
    for i = 0, _R.CountTrackMediaItems(t) - 1 do
      local it = _R.GetTrackMediaItem(t, i)
      local bn = src_basename(it)
      if bn ~= nil then
        if string.lower(bn) == want then hits[#hits + 1] = { item = it, track = t } end
        if not seen[bn] and #names < 10 then seen[bn] = true; names[#names + 1] = bn end
      end
    end
  end
  local where = M.video_track ~= nil and string.format("トラック '%s'", M.video_track) or "どのトラック"
  if #hits == 0 then
    error(string.format("%sにも動画 '%s' のアイテムがありません（あるのは: %s）", where, M.video_source,
      #names > 0 and table.concat(names, ", ") or "なし"), 0)
  end
  if #hits > 1 then
    local at = {}
    for _, h in ipairs(hits) do
      at[#at + 1] = string.format("%s @ %.3f 秒", track_name(h.track),
        _R.GetMediaItemInfo_Value(h.item, "D_POSITION"))
    end
    error(string.format("動画 '%s' のアイテムが %d 個あります（%s）。1 つにするか video_track で絞ってください",
      M.video_source, #hits, table.concat(at, ", ")), 0)
  end
  local it = hits[1].item
  local take = _R.GetActiveTake(it)
  local pos = _R.GetMediaItemInfo_Value(it, "D_POSITION")
  local offs = _R.GetMediaItemTakeInfo_Value(take, "D_STARTOFFS")
  local rate = _R.GetMediaItemTakeInfo_Value(take, "D_PLAYRATE")
  if rate == nil or rate <= 0 then rate = 1 end
  origin = pos - offs / rate
  M.video_item = { track = track_name(hits[1].track), position = pos, start_offset = offs, source = src_basename(it) }
  -- 同じ名前のマーカーは、この動画のアイテムの範囲にあるものだけを「同じもの」とみなす（ほかの動画のマーカーは残す）
  M.video_span = { pos - 0.001, pos + _R.GetMediaItemInfo_Value(it, "D_LENGTH") + 0.001 }
end
elseif M.video_track ~= nil then
  local vt = find_track_exact(M.video_track)
  if vt == nil then error(string.format("動画トラック '%s' がありません", M.video_track), 0) end
  local n = _R.CountTrackMediaItems(vt)
  if n == 0 then error(string.format("動画トラック '%s' にアイテムがありません", M.video_track), 0) end
  origin = math.huge
  for i = 0, n - 1 do
    local p = _R.GetMediaItemInfo_Value(_R.GetTrackMediaItem(vt, i), "D_POSITION")
    if p < origin then origin = p end
  end
end

-- 2) ファイルを全部先に確かめる（作る前に止める）
local media = {}
local function probe(f)
  if media[f] ~= nil then return media[f] end
  local path = resolve_media_file(f)
  local src, len, is_qn = open_source(path)
  _R.PCM_Source_Destroy(src)
  media[f] = { path = path, length = len, is_qn = is_qn }
  return media[f]
end
if M.reference ~= nil then probe(M.reference.file) end
for _, it in ipairs(M.items) do probe(it.file) end

-- 3) 置き換える既存トラック（名前の完全一致）。置き換えないなら名前がぶつかったら止める
local new_names = {}
if M.reference ~= nil then new_names[#new_names + 1] = REF_TRACK end
for _, g in ipairs(M.groups) do
  new_names[#new_names + 1] = g.name
  for _, t in ipairs(g.tracks) do new_names[#new_names + 1] = t.name end
end
local old_tracks = {}
if replace then
  local want = {}
  for _, nm in ipairs(new_names) do want[nm] = true end
  for i = 0, _R.CountTracks(0) - 1 do
    local t = _R.GetTrack(0, i)
    local _, cur = _R.GetSetMediaTrackInfo_String(t, "P_NAME", "", false)
    if want[cur] then old_tracks[#old_tracks + 1] = { tr = t, name = cur } end
  end
else
  for _, nm in ipairs(new_names) do
    if find_track_exact(nm) ~= nil then
      error(string.format("トラック '%s' は既にあります。置き直すなら replace=true にしてください", nm), 0)
    end
  end
end

local function color_native(c)
  local r, g, b = c[1], c[2], c[3]
  local n = _R.ColorToNative and _R.ColorToNative(r, g, b) or (r + g * 256 + b * 65536)
  return n | 0x1000000
end

-- 4) 作る。失敗したら作ったトラックを消してから止める
local created, T = {}, {}
local placed, overlaps = 0, arr({})
local function new_track(nm)
  local idx = _R.CountTracks(0)
  _R.InsertTrackAtIndex(idx, true)
  local t = _R.GetTrack(0, idx)
  _R.GetSetMediaTrackInfo_String(t, "P_NAME", nm, true)
  created[#created + 1] = t
  T[nm] = t
  return t
end
local function place_item(t, f, pos, len_spec, attrs, label)
  local m = media[f]
  local len = source_seconds(m.length, m.is_qn, pos)
  if len_spec ~= nil then len = to_len(len_spec, pos) end
  local src = _R.PCM_Source_CreateFromFile(m.path)
  local item = new_audio_item(t, src, pos, len)
  apply_item_attrs(item, attrs, false)
  touch_item(t, item)
  placed = placed + 1
  local ov = overlapping_guids(t, pos, pos + len, item)
  if #ov > 0 then overlaps[#overlaps + 1] = { track = track_name(t), item = label, position = pos, count = #ov } end
end

local ok, err = pcall(function()
  if M.reference ~= nil then
    local t = new_track(REF_TRACK)
    place_item(t, M.reference.file, M.reference.position, nil, {}, REF_TRACK)
    if M.reference.mute then _R.SetMediaTrackInfo_Value(t, "B_MUTE", 1) end
  end
  for _, g in ipairs(M.groups) do
    local parent = new_track(g.name)
    if g.volume ~= nil then _R.SetMediaTrackInfo_Value(parent, "D_VOL", db2vol(g.volume)) end
    local kids = {}
    for _, td in ipairs(g.tracks) do
      local t = new_track(td.name)
      kids[#kids + 1] = t
      if td.volume ~= nil then _R.SetMediaTrackInfo_Value(t, "D_VOL", db2vol(td.volume)) end
      if td.pan ~= nil then _R.SetMediaTrackInfo_Value(t, "D_PAN", td.pan) end
      for _, f in ipairs(td.fx) do
        local j = insert_fx(t, f.name, nil)
        if #f.params > 0 then set_params(t, j, f.params) end
      end
    end
    if #kids > 0 then
      _R.SetMediaTrackInfo_Value(parent, "I_FOLDERDEPTH", 1)
      _R.SetMediaTrackInfo_Value(kids[#kids], "I_FOLDERDEPTH", -1)
    end
    if g.color ~= nil then
      _R.SetMediaTrackInfo_Value(parent, "I_CUSTOMCOLOR", color_native(g.color))
      -- 子は少し明るくして、フォルダ（親）と見分けやすくする
      local light = {}
      for k = 1, 3 do light[k] = math.min(255, math.floor(g.color[k] + (255 - g.color[k]) * 0.35)) end
      for _, t in ipairs(kids) do _R.SetMediaTrackInfo_Value(t, "I_CUSTOMCOLOR", color_native(light)) end
    end
  end
  for _, it in ipairs(M.items) do
    place_item(T[it.track], it.file, origin + it.position, it.length, it.attrs, it.attrs.name or it.file)
  end
end)
if not ok then
  for i = #created, 1, -1 do _R.DeleteTrack(created[i]) end
  _R.TrackList_AdjustWindows(false)
  _R.UpdateArrange()
  error(tostring(err), 0)
end

-- 5) 置き換え: 新しいものを全部作れてから、古いトラックと同名のマーカーを消す
local removed = arr({})
for i = #old_tracks, 1, -1 do
  removed[#removed + 1] = old_tracks[i].name
  _R.DeleteTrack(old_tracks[i].tr)
end
local want_mk = {}
for _, mk in ipairs(M.markers) do want_mk[mk.name] = true end
local existing = list_markers()
local have = {}
for i = #existing, 1, -1 do
  local m = existing[i]
  if not m.region and want_mk[m.name]
     and (M.video_span == nil or (m.position >= M.video_span[1] and m.position <= M.video_span[2])) then
    if replace then
      _R.DeleteProjectMarker(0, m.number, false)
      removed[#removed + 1] = "marker " .. m.name
    else
      have[m.name] = true
    end
  end
end

-- 6) マーカー（置き換えないときは同名があれば足さない）
local added = 0
for _, mk in ipairs(M.markers) do
  if not have[mk.name] then
    _R.AddProjectMarker2(0, false, origin + mk.t, 0, mk.name, -1, 0)
    added = added + 1
  end
end

local tracks = {}
for nm, t in pairs(T) do tracks[nm] = track_guid(t) end
_R.TrackList_AdjustWindows(false)
_R.UpdateArrange()
return { origin = origin, video_item = M.video_item, tracks = tracks, track_count = #created, items = placed,
         markers = added, removed = removed, overlaps = overlaps }
"""


def place_manifest(tr: Transport, manifest: str | dict[str, Any], *, replace: bool = False) -> dict[str, Any]:
    """manifest のトラック・FX・アイテム・マーカーを 1 往復・1 undo で置く。"""
    m, base = load_manifest(manifest)
    plan, ignored = _plan(m, base)
    if not isinstance(replace, bool):
        raise TypeError("replace は true / false で指定してください")
    body = (_BODY.replace("__MANIFEST__", lua_literal(plan))
            .replace("__REPLACE__", lua_literal(replace)))
    body = f"local REF_TRACK = {lua_literal(REF_TRACK)}\n" + body
    n_tracks = (1 if plan["reference"] else 0) + sum(1 + len(g["tracks"]) for g in plan["groups"])
    label = f"MCP: place manifest ({n_tracks} tracks, {len(plan['items'])} items)"
    result = tr.call(build_chunk(body), undo=label)
    if ignored and isinstance(result, dict):
        result["ignored"] = ignored
    return result
