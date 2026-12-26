"""L1 ops: マーカーとリージョン。

**一覧は持たない。** マーカー一覧は ``get_project_state`` と
``reaper://project/state`` が返すので、ツール側で読み取る理由がない
（「Resource に逃がせないか」を先に考える）。
ここは書き込みだけを持つ。
"""

from __future__ import annotations

from typing import Any

from ..core.luagen import build_chunk, lua_literal
from ..core.units import parse_duration, parse_position
from ..transport.base import Transport
from .track import check_track_spec

__all__ = ["add_marker", "remove_markers", "regions_from_folders"]


def add_marker(
    tr: Transport,
    name: str | None = None,
    *,
    at: float | str,
    end: float | str | None = None,
    length: float | str | None = None,
) -> dict[str, Any]:
    """マーカーを 1 つ置く。``end`` か ``length`` があればリージョンになる。

    ``region=True`` のようなフラグは持たない。終端のないリージョンは存在しないので、
    終端が指定されたかどうかで一意に決まる。
    """
    if name is not None and not isinstance(name, str):
        raise TypeError("name は文字列で指定してください")
    if end is not None and length is not None:
        raise ValueError(
            "end と length は同時に指定できません"
            "（終端位置で言うなら end、長さで言うなら length のどちらか）"
        )

    at_spec = parse_position(at)
    end_spec = parse_position(end) if end is not None else None
    len_spec = parse_duration(length) if length is not None else None
    is_region = end_spec is not None or len_spec is not None

    body = "\n".join(
        [
            f"local s, e = to_span({lua_literal(at_spec)}, "
            f"{lua_literal(end_spec)}, {lua_literal(len_spec)})",
            f"local is_region = {lua_literal(is_region)}",
            f"local number = _R.AddProjectMarker2(0, is_region, s, e, {lua_literal(name or '')}, -1, 0)",
            # 失敗は例外ではなく -1 で返る（トラック FX と同じ作法）
            "if not number or number < 0 then",
            '  error("マーカーを作れませんでした（位置が不正な可能性があります）", 0)',
            "end",
            "_R.UpdateTimeline()",
            "local all = list_markers()",
            "local created = nil",
            "for _, m in ipairs(all) do",
            "  if m.number == number and m.region == is_region then created = m end",
            "end",
            "return { marker = created, markers = all, count = #all }",
        ]
    )

    kind = "region" if is_region else "marker"
    label = f"MCP: add {kind}" + (f" '{name}'" if name else "")
    return tr.call(build_chunk(body), undo=label)


def remove_markers(tr: Transport, target: Any) -> dict[str, Any]:
    """マーカー／リージョンを消す。名前（部分一致）でも番号でも、配列でもよい。"""
    if isinstance(target, (list, tuple)):
        if not target:
            raise ValueError("target が空の配列です")
        if not all(isinstance(t, (str, int)) and not isinstance(t, bool) for t in target):
            raise TypeError("target の配列にはマーカー名(str)か番号(int)だけを入れてください")
    elif isinstance(target, bool) or not isinstance(target, (str, int)):
        raise TypeError("target はマーカー名(str)・番号(int)、またはその配列で指定してください")

    body = "\n".join(
        [
            f"local targets = resolve_markers({lua_literal(target)})",
            "local out = arr({})",
            # 消した後では読めない。記録は削除前に取る。
            "for _, m in ipairs(targets) do out[#out + 1] = m end",
            "for _, m in ipairs(targets) do",
            "  if not _R.DeleteProjectMarker(0, m.number, m.region) then",
            '    error(string.format("%s を消せませんでした", marker_label(m)), 0)',
            "  end",
            "end",
            "_R.UpdateTimeline()",
            "local all = list_markers()",
            "return { removed = out, count = #out, markers = all }",
        ]
    )

    count = len(target) if isinstance(target, (list, tuple)) else 1
    label = f"MCP: remove {count} marker" + ("s" if count > 1 else "")
    return tr.call(build_chunk(body), undo=label)


_FOLDER_REGIONS = """
local n = _R.CountTracks(0)
local tracks, depth = {}, 0
for i = 0, n - 1 do
  local t = _R.GetTrack(0, i)
  local d = math.floor(_R.GetMediaTrackInfo_Value(t, "I_FOLDERDEPTH") + 0.5)
  tracks[i] = { tr = t, depth = depth, folder = d == 1,
                muted = _R.GetMediaTrackInfo_Value(t, "B_MUTE") > 0.5 }
  depth = math.max(0, depth + d)
end

local folders = {}
if spec ~= nil then
  for _, t in ipairs(resolve_tracks(spec)) do
    if not tracks[t.idx].folder then
      error(string.format("トラック '%s' はフォルダの親ではありません", track_name(t.tr)), 0)
    end
    folders[#folders + 1] = t.idx
  end
else
  for i = 0, n - 1 do
    if tracks[i].folder and tracks[i].depth == 0 then folders[#folders + 1] = i end
  end
  if #folders == 0 then error("フォルダになっているトラックがありません", 0) end
end

-- 鳴るアイテムの範囲。ミュートしたトラック（フォルダなら中身ごと）とアイテムは数えない
local function span_of(first)
  local s, e, count, quiet = nil, nil, 0, nil
  for i = first, n - 1 do
    local t = tracks[i]
    if i > first and t.depth <= tracks[first].depth then break end
    if quiet ~= nil and t.depth <= quiet then quiet = nil end
    if quiet == nil and t.muted then quiet = t.depth end
    if quiet == nil then
      for k = 0, _R.CountTrackMediaItems(t.tr) - 1 do
        local item = _R.GetTrackMediaItem(t.tr, k)
        if _R.GetMediaItemInfo_Value(item, "B_MUTE") < 0.5 then
          count = count + 1
          if s == nil or item_pos(item) < s then s = item_pos(item) end
          if e == nil or item_end(item) > e then e = item_end(item) end
        end
      end
    end
  end
  return s, e, count
end

-- 名前がリージョンの目印になる（もう一度呼んだら増やさずに範囲を直す）ので、重なりは先に止める
local existing = {}
for _, m in ipairs(list_markers()) do
  if m.region then
    local key = m.name:lower()
    existing[key] = existing[key] or {}
    table.insert(existing[key], m.number)
  end
end
local plan, skipped, seen = {}, arr({}), {}
for _, i in ipairs(folders) do
  local name = track_name(tracks[i].tr)
  local s, e, count = span_of(i)
  local why = nil
  if tracks[i].muted then why = "ミュートされています"
  elseif count == 0 then why = "鳴るアイテムがありません"
  elseif name == "" then why = "名前がありません" end
  if why ~= nil then
    skipped[#skipped + 1] = { track = name, index = i, reason = why }
  else
    local key = name:lower()
    if seen[key] then
      error(string.format("'%s' という名前のフォルダが 2 つあります。名前を変えてください", name), 0)
    end
    seen[key] = true
    if existing[key] ~= nil and #existing[key] > 1 then
      error(string.format("'%s' という名前のリージョンが %d 個あり、どれを直すか決められません",
        name, #existing[key]), 0)
    end
    plan[#plan + 1] = { name = name, s = s, e = e, count = count,
                        color = math.floor(_R.GetTrackColor(tracks[i].tr)),
                        number = existing[key] and existing[key][1] or nil }
  end
end

local out = arr({})
for _, p in ipairs(plan) do
  local number, ok = p.number, true
  if number ~= nil then
    ok = _R.SetProjectMarker4(0, number, true, p.s, p.e, p.name, p.color, 0)
  else
    number = _R.AddProjectMarker2(0, true, p.s, p.e, p.name, -1, p.color)
    ok = number ~= nil and number >= 0
  end
  if not ok then error(string.format("リージョン '%s' を作れませんでした", p.name), 0) end
  out[#out + 1] = { name = p.name, number = number, created = p.number == nil,
                    position = p.s, position_mbt = time_to_mbt(p.s),
                    end_position = p.e, length = p.e - p.s, items = p.count }
end
_R.UpdateTimeline()
return { regions = out, count = #out, skipped = skipped }
"""


def regions_from_folders(tr: Transport, track: Any = None) -> dict[str, Any]:
    """フォルダ（親トラック）ごとに、中の鳴るアイテムの範囲でリージョンを作る。

    名前と色は親トラックに合わせる。同じ名前のリージョンがあれば、増やさずに範囲を直す。
    ``track`` を省略すると一番外側のフォルダ全部。
    """
    if track is not None:
        check_track_spec(track)
    body = f"local spec = {lua_literal(track)}\n{_FOLDER_REGIONS}"
    return tr.call(build_chunk(body), undo="MCP: regions from folders")
