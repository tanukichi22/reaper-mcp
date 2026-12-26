"""L1 ops: REAPER 内蔵の Video Processor（映像用の FX）。

ふつうの FX と違い、中身は **EEL2 のコード**で、つまみもコードの ``//@param`` 行が決める。
REAPER 7.80 で確かめた前提:

* 挿す名前は英語の ``Video processor`` で固定（大文字小文字も区別する）。挿した後の名前は
  ``動画プロセッサ(&V)`` のように翻訳されるので、見分けるのは ``fx_ident``。
  ``EnumInstalledFX`` には出てこない
* コードは ``VIDEO_CODE`` で読み書きできる。書くほうに長さの制限は無いが、
  **読むほうは 4095 バイトで黙って切れる**。長いときはステートチャンクから読む
* コードを書き直すと、**つまみは全部コードの既定値に戻る**（エンベロープと wet は残る）
* コンパイルに失敗しても書き込みは成功し、エラーは API から見えない（core/videocode.py で先に確かめる）
* プリセットの中身もコードなので、適用すれば読める。プリセット名は翻訳される
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..core.luagen import build_chunk, lua_literal
from ..core.videocode import check_code, code_title
from ..transport.base import Transport
from .fx import _at_index, check_fx_spec, check_fx_target, fx_targets, normalize_params

__all__ = ["VIDEO_FX_NAME", "video_fx"]

VIDEO_FX_NAME = "Video processor"

ACTIONS = ("add", "set", "read", "remove")

_LIB = r"""
local VID = {}

function VID.is(tr, j)
  local ok, id = _R.TrackFX_GetNamedConfigParm(tr, j, "fx_ident")
  return ok and id == "__builtin_video_processor"
end

function VID.code(tr, j)
  local ok, code = _R.TrackFX_GetNamedConfigParm(tr, j, "VIDEO_CODE")
  code = ok and code or ""
  if #code < 4095 then return code end
  -- 切れている。チャンクの <CODE から、行頭の | を外して組み立てる
  local got, chunk
  if IS_TAKE then got, chunk = _R.GetItemStateChunk(_R.GetMediaItemTake_Item(tr), "", false)
  else got, chunk = _R.GetTrackStateChunk(tr, "", false) end
  local stop = got and chunk:find("\nFXID " .. fx_guid(tr, j), 1, true)
  local from, pos = nil, 1
  while stop do
    local s, e = chunk:find("\n<CODE\n", pos, true)
    if s == nil or s > stop then break end
    from, pos = e + 1, e
  end
  if from == nil then error("長いコードをチャンクから読めませんでした", 0) end
  local lines = {}
  for line in chunk:sub(from, stop):gmatch("([^\n]*)\n") do
    line = line:gsub("\r$", "")
    local body = line:match("^%s*|(.*)$")
    if body == nil then break end
    lines[#lines + 1] = body
  end
  return table.concat(lines, "\n")
end

function VID.title(code)
  local first = code:match("^([^\r\n]*)")
  if first:match("^%s*//@") then return nil end
  local title = first:match("^%s*//%s*(.-)%s*$")
  if title == "" then return nil end
  return title
end

function VID.row(tr, j)
  local row, code = fx_summary(tr, j), VID.code(tr, j)
  row.is_instrument = nil
  row.title = VID.title(code)
  row.params = list_params(tr, j, FX_PARAM_LIST_LIMIT)
  return row, code
end

function VID.label(tr, list)
  local parts = {}
  for _, j in ipairs(list) do
    parts[#parts + 1] = string.format("%d:%s %s", j, VID.title(VID.code(tr, j)) or "(無題)", fx_guid(tr, j))
  end
  return #parts > 0 and table.concat(parts, " / ") or "(なし)"
end

-- 名前はどれも同じなので、コードの 1 行目の題でも指せるようにする
function VID.find(tr, spec)
  local all = {}
  for j = 0, _R.TrackFX_GetCount(tr) - 1 do if VID.is(tr, j) then all[#all + 1] = j end end
  local out = all
  if type(spec) == "number" or (spec ~= nil and looks_like_guid(spec)) then
    out = { resolve_fx(tr, spec).idx }
    if not VID.is(tr, out[1]) then
      error(string.format("'%s' は Video Processor ではありません", fx_name(tr, out[1])), 0)
    end
  elseif spec ~= nil then
    local q, exact, part = spec:lower(), {}, {}
    if q ~= "video processor" then
      for _, j in ipairs(all) do
        local title = (VID.title(VID.code(tr, j)) or ""):lower()
        if title == q or fx_name(tr, j):lower() == q then exact[#exact + 1] = j
        elseif title:find(q, 1, true) then part[#part + 1] = j end
      end
      out = #exact > 0 and exact or part
    end
  end
  if #out == 0 then
    error(string.format("'%s' に%s Video Processor はありません。今あるもの: %s", track_name(tr),
      spec and string.format(" '%s' という", tostring(spec)) or "", VID.label(tr, all)), 0)
  end
  return out
end

function VID.one(tr, spec)
  local out = VID.find(tr, spec)
  if #out > 1 then
    error(string.format("'%s' に Video Processor が %d 個あります。fx に guid か index を渡してください: %s",
      track_name(tr), #out, VID.label(tr, out)), 0)
  end
  return out[1]
end

function VID.preset_names(tr)
  local tmp = insert_fx(tr, VIDEO_NAME, nil)
  local names, _, n = {}, _R.TrackFX_GetPresetIndex(tr, tmp)
  for i = 0, (n or 0) - 1 do
    _R.TrackFX_SetPresetByIndex(tr, tmp, i)
    local _, nm = _R.TrackFX_GetPreset(tr, tmp, "")
    names[#names + 1] = nm
  end
  _R.TrackFX_Delete(tr, tmp)
  return names
end

function VID.preset(tr, j, want)
  local names, q = VID.preset_names(tr), want:lower()
  local exact, part = nil, {}
  for i, nm in ipairs(names) do
    if nm:lower() == q then exact = exact or i
    elseif nm:lower():find(q, 1, true) then part[#part + 1] = i end
  end
  local hit = exact or (#part == 1 and part[1]) or nil
  if hit == nil then
    local list = names
    if #part > 1 then list = {} for _, i in ipairs(part) do list[#list + 1] = names[i] end end
    error(string.format("プリセット '%s' は%s。候補: %s", want,
      #part > 1 and "複数に当てはまります" or "ありません", table.concat(list, " | ")), 0)
  end
  _R.TrackFX_SetPresetByIndex(tr, j, hit - 1)
  return names[hit]
end

-- コードを書き直すとつまみが既定値に戻る。**既定値から動かしてあったものだけ**を同じ名前へ戻す。
-- 動かしていないものまで戻すと、コードで既定値を変えたのが効かなくなる。
function VID.write(tr, j, code)
  local defaults = {}
  for line in VID.code(tr, j):gmatch("[^\r\n]+") do
    local name, rest = line:match("^//@param[^']*'([^']*)'(.*)$")
    if name then defaults[name] = tonumber(rest:match("^%s*(%S+)")) or 0 end
  end
  local moved = {}
  for p = 0, _R.TrackFX_GetNumParams(tr, j) - 4 do
    local nm, v = param_name(tr, j, p), _R.TrackFX_GetParam(tr, j, p)
    if defaults[nm] and math.abs(v - defaults[nm]) > 1e-6 then moved[nm] = v end
  end
  _R.TrackFX_SetNamedConfigParm(tr, j, "VIDEO_CODE", code)
  local _, now = _R.TrackFX_GetNamedConfigParm(tr, j, "VIDEO_CODE")
  if (now or "") == "" then error("コードを書き込めませんでした", 0) end
  local kept = arr({})
  for p = 0, _R.TrackFX_GetNumParams(tr, j) - 4 do
    local nm = param_name(tr, j, p)
    local _, lo, hi = _R.TrackFX_GetParam(tr, j, p)
    local v = moved[nm]
    if v and v >= lo and v <= hi then
      _R.TrackFX_SetParam(tr, j, p, v)
      kept[#kept + 1] = nm
      moved[nm] = nil
    end
  end
  return kept
end
"""


def _targets(track: Any, item: Any) -> str:
    # 映像全体への効果はマスターに挿すのが普通なので、ここではマスターも指せる
    if item is None and isinstance(track, str) and track.strip().upper() == "MASTER":
        return "local targets = { { tr = _R.GetMasterTrack(0) } }"
    return fx_targets(track, item)


def video_fx(
    tr: Transport,
    action: str,
    track: Any = None,
    *,
    item: Any = None,
    fx: Any = None,
    code: str | None = None,
    preset: str | None = None,
    params: Mapping[str, Any] | None = None,
    at: int | None = None,
) -> dict[str, Any]:
    """Video Processor を挿す・変える・読む・消す。1 往復・1 undo（``read`` は undo なし）。"""
    if action not in ACTIONS:
        raise ValueError(f"action は {' / '.join(ACTIONS)} のどれかです: {action!r}")
    check_fx_target(track, item)
    if fx is not None:
        check_fx_spec(fx)
        if isinstance(fx, (list, tuple)):
            raise TypeError("video_fx の fx は 1 個だけ指定してください")
    if preset is not None and (not isinstance(preset, str) or not preset.strip()):
        raise TypeError("preset はプリセット名（文字列）で指定してください")
    if code is not None and preset is not None:
        raise ValueError("code と preset は同時に指定できません（プリセットの中身もコードです）")

    has_content = code is not None or preset is not None or bool(params)
    if action in ("read", "remove") and has_content:
        raise ValueError(f"action={action!r} に code / preset / params は指定できません")
    if action != "add" and at is not None:
        raise ValueError("at は action='add' のときだけ指定できます")
    if action == "add":
        if fx is not None:
            raise ValueError("fx は既にあるものを指す引数です。add では指定できません")
        if code is None and preset is None:
            raise ValueError("add には code か preset が要ります（空のままでは何も起きません）")
    if action == "set" and not has_content:
        raise ValueError("変更が 1 つも指定されていません（code / preset / params）")

    warnings: list[str] = []
    if code is not None:
        code = code.replace("\r\n", "\n") if isinstance(code, str) else code
        warnings = check_code(code)
    plan = normalize_params(params) if params else []

    head = [
        f"local IS_TAKE = {lua_literal(item is not None)}",
        f"local VIDEO_NAME = {lua_literal(VIDEO_FX_NAME)}",
        f"local spec = {lua_literal(fx)}",
        f"local code = {lua_literal(code)}",
        f"local preset = {lua_literal(preset.strip() if preset else None)}",
        f"local params = {lua_literal(plan)}",
        f"local at = {lua_literal(_at_index(at, what='at'))}",
        # テイクのときは _R と fx_summary が差し替わる。VID はその後に定義して差し替え後を使う
        _targets(track, item),
        _LIB,
        "local out = arr({})",
    ]
    apply = [
        "local function apply(tr, j)",
        "  local kept, used, rows",
        "  if preset ~= nil then used = VID.preset(tr, j, preset) end",
        "  if code ~= nil then kept = VID.write(tr, j, code) end",
        "  if #params > 0 then rows = set_params(tr, j, params) end",
        "  local row, now = VID.row(tr, j)",
        "  if used then row.preset, row.code = used, now end",
        "  if kept and #kept > 0 then row.kept = kept end",
        "  row.applied = rows",
        "  out[#out + 1] = row",
        "end",
    ]
    if action == "add":
        # 失敗したら挿したものを消してから止める（エラー = 何も起きていない）
        work = [
            *apply,
            "local refs = {}",
            "local ok, err = pcall(function()",
            "  for _, t in ipairs(targets) do",
            "    local j = insert_fx(t.tr, VIDEO_NAME, at)",
            "    refs[#refs + 1] = { tr = t.tr, guid = fx_guid(t.tr, j) }",
            "    apply(t.tr, j)",
            "  end",
            "end)",
            "if not ok then remove_inserted(refs) error(tostring(err), 0) end",
        ]
    elif action == "set":
        # 先に全部の対象を決める。1 本目だけ変えてから止まらないように
        work = [
            *apply,
            "for _, t in ipairs(targets) do t.j = VID.one(t.tr, spec) end",
            "for _, t in ipairs(targets) do apply(t.tr, t.j) end",
        ]
    elif action == "read":
        work = [
            "for _, t in ipairs(targets) do",
            "  for _, j in ipairs(VID.find(t.tr, spec)) do",
            "    local row, code = VID.row(t.tr, j)",
            "    row.code = code",
            "    out[#out + 1] = row",
            "  end",
            "end",
        ]
    else:
        work = [
            "for _, t in ipairs(targets) do t.j = VID.one(t.tr, spec) end",
            "for _, t in ipairs(targets) do",
            "  local row, code = VID.row(t.tr, t.j)",
            "  row.params, row.code = nil, code",
            "  out[#out + 1] = row",
            "  _R.TrackFX_Delete(t.tr, t.j)",
            "end",
        ]
    key = "deleted" if action == "remove" else "fx"
    body = "\n".join([*head, *work, f"return {{ {key} = out, count = #out }}"])

    undo = None
    if action != "read":
        title = (code_title(code) if code else None) or preset
        undo = f"MCP: {action} video fx" + (f" ({title[:60]})" if title else "")
    result = tr.call(build_chunk(body), undo=undo)
    if warnings:
        result["warnings"] = warnings
    return result
