"""Lua コード生成。

**このモジュールがサーバの心臓部。**
LLM は Lua を書かない。ここの決定論的なコードだけが Lua を組み立てる。
したがって「Lua 生成が正しいこと」をテストすれば、大半のバグは死ぬ。

`PRELUDE` は bridge.lua ではなく **ここ** に置く。
そうすることでヘルパを増やしても REAPER 側の再インストールが不要のまま保たれる。
"""

from __future__ import annotations

import math
from typing import Any

__all__ = ["lua_literal", "PRELUDE", "build_chunk", "BODY_MARKER", "BODY_END", "LuaGenError"]


class LuaGenError(ValueError):
    """Python の値を Lua リテラルに変換できなかった。"""


# Lua の短縮エスケープ。それ以外の制御文字は \ddd（10進3桁）で出す。
_SHORT_ESCAPES = {
    "\\": "\\\\",
    '"': '\\"',
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
    "\a": "\\a",
    "\b": "\\b",
    "\f": "\\f",
    "\v": "\\v",
    "\0": "\\0",
}

# Lua の予約語。テーブルキーの短縮記法 {name = v} が使えない
_LUA_KEYWORDS = frozenset(
    """and break do else elseif end false for function goto if in local nil not or
    repeat return then true until while""".split()
)


def _lua_string(s: str) -> str:
    out = ['"']
    for ch in s:
        esc = _SHORT_ESCAPES.get(ch)
        if esc is not None:
            out.append(esc)
        elif ch < " " or ch == "\x7f":
            out.append("\\%03d" % ord(ch))
        else:
            # 非 ASCII はそのまま通す。リクエストは UTF-8 で書き、
            # REAPER の Lua は文字列をバイト列として扱うので往復する。
            out.append(ch)
    out.append('"')
    return "".join(out)


def _lua_number(v: float | int) -> str:
    if isinstance(v, bool):  # bool は int のサブクラスなので先に弾く
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if math.isnan(v):
        return "(0/0)"
    if math.isinf(v):
        return "math.huge" if v > 0 else "-math.huge"
    # %.17g は float を確実に往復させる
    return repr(float(v)) if "e" not in repr(float(v)) else "%.17g" % v


def _is_ident(key: str) -> bool:
    if not key or key in _LUA_KEYWORDS:
        return False
    if not (key[0].isalpha() or key[0] == "_"):
        return False
    return all(c.isalnum() or c == "_" for c in key) and key.isascii()


def lua_literal(value: Any, _depth: int = 0) -> str:
    """Python の値を Lua のリテラル式に変換する。

    これが唯一の値の受け渡し経路なので、ここで閉じている限り
    Lua インジェクションは構造的に起こらない。
    """
    if _depth > 32:
        raise LuaGenError("nesting too deep")

    if value is None:
        return "nil"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return _lua_number(value)
    if isinstance(value, str):
        return _lua_string(value)
    if isinstance(value, (list, tuple)):
        inner = ", ".join(lua_literal(v, _depth + 1) for v in value)
        return "{" + inner + "}"
    if isinstance(value, dict):
        parts = []
        for k, v in value.items():
            rhs = lua_literal(v, _depth + 1)
            if isinstance(k, str) and _is_ident(k):
                parts.append(f"{k} = {rhs}")
            elif isinstance(k, (str, int, float)) and not isinstance(k, bool):
                parts.append(f"[{lua_literal(k, _depth + 1)}] = {rhs}")
            else:
                raise LuaGenError(f"unsupported table key: {k!r}")
        return "{" + ", ".join(parts) + "}"

    raise LuaGenError(f"cannot convert {type(value).__name__} to a lua literal")


# --------------------------------------------------------------------------
# Prelude — 全チャンクの先頭に注入される Lua ヘルパ群。
#
# すべて local なのでサンドボックス環境を汚さない。
# ここを増やしても bridge.lua は変更不要（= ユーザーの再インストール不要）。
# --------------------------------------------------------------------------

PRELUDE = r"""
local _R = reaper

local function vol2db(v)
  if not v or v <= 0.0000000298 then return -150.0 end
  return 20.0 * math.log(v, 10)
end

local function db2vol(d)
  if not d or d <= -150.0 then return 0.0 end
  return 10.0 ^ (d / 20.0)
end

local function track_name(tr)
  local _, nm = _R.GetSetMediaTrackInfo_String(tr, "P_NAME", "", false)
  return nm or ""
end

-- REAPER 7.62 実機で確認: "GUID" は {8-4-4-4-12} の大文字 16 進を返す。
-- 並べ替えでも改名でも変わらず、.rpp に保存されるのでセッションをまたいでも同じ。
-- ("P_TRACK_GUID" は存在しない。false が返る)
local function track_guid(tr)
  local ok, g = _R.GetSetMediaTrackInfo_String(tr, "GUID", "", false)
  if not ok then return "" end
  return g or ""
end

-- 名前と GUID は形で見分ける。中身が 16 進とハイフンだけの {...} は名前として現実的でない。
local function looks_like_guid(s)
  return type(s) == "string" and s:match("^%s*{[0-9A-Fa-f%-]+}%s*$") ~= nil
end

-- spec は 0 始まりのインデックス(number)かトラック名(string)。
-- 名前は 完全一致 > 部分一致 の順で解決し、曖昧なら候補を挙げて失敗する。
local function resolve_track(spec)
  local n = _R.CountTracks(0)
  if n == 0 then error("project has no tracks", 0) end

  if type(spec) == "number" then
    local i = math.floor(spec)
    if i < 0 or i >= n then
      error(string.format("track index %d out of range (0..%d)", i, n - 1), 0)
    end
    return _R.GetTrack(0, i), i
  end

  -- GUID は一意で、並べ替えにも改名にも耐える。**古ければ黙って別のトラックに当たらず、
  -- 必ず失敗する**のが index との違い。
  if looks_like_guid(spec) then
    local want = tostring(spec):match("^%s*(.-)%s*$"):lower()
    for i = 0, n - 1 do
      local tr = _R.GetTrack(0, i)
      if track_guid(tr):lower() == want then return tr, i end
    end
    error(string.format(
      "GUID %s のトラックはありません（消されたか、別のプロジェクトのものです）",
      tostring(spec)), 0)
  end

  local q = tostring(spec):lower()
  local exact, partial = {}, {}
  for i = 0, n - 1 do
    local tr = _R.GetTrack(0, i)
    local nm = track_name(tr):lower()
    if nm == q then
      exact[#exact + 1] = { tr, i }
    elseif nm ~= "" and nm:find(q, 1, true) then
      partial[#partial + 1] = { tr, i }
    end
  end

  local hits = (#exact > 0) and exact or partial
  if #hits == 0 then
    error(string.format("no track matching '%s'", tostring(spec)), 0)
  end
  if #hits > 1 then
    -- 同名トラックが複数あると「より具体的な名前」は存在しない。
    -- そのまま「名前を絞れ」と言うと LLM が同じ呼び出しを繰り返して詰む。
    local names, handles, all_same = {}, {}, true
    local first = track_name(hits[1][1]):lower()
    for _, h in ipairs(hits) do
      names[#names + 1] = string.format("%d:%s", h[2], track_name(h[1]))
      handles[#handles + 1] = string.format("%d=%s", h[2], track_guid(h[1]))
      if track_name(h[1]):lower() ~= first then all_same = false end
    end
    local hint
    if all_same then
      -- 逃げ道に index ではなく guid を出す。index は並べ替えや挿入でずれるうえ、
      -- ずれても**別のトラックに当たって成功する**。
      hint = string.format(
        "。同名なので名前では選べません。guid で指定してください: %s",
        table.concat(handles, " / "))
    else
      hint = "。もっと具体的な名前か guid で指定してください"
    end
    error(string.format("ambiguous track '%s' -> %s%s",
      tostring(spec), table.concat(names, ", "), hint), 0)
  end
  return hits[1][1], hits[1][2]
end

-- 同名トラックを作らせない。guid があるので同名でも**指すことはできる**が、
-- 「LLM が Drum Bus を二度作る」取り違えはここで止めたい。
-- そのとき欲しいのは 2 本目ではなく既にある 1 本なので、**その guid をエラーで渡す**。
-- 作る前に弾くので何も挿入されない。
local function assert_name_free(nm)
  if nm == nil or nm == "" then return end
  local q = tostring(nm):lower()
  for i = 0, _R.CountTracks(0) - 1 do
    local tr = _R.GetTrack(0, i)
    if track_name(tr):lower() == q then
      error(string.format(
        "トラック '%s' は既にあります (index %d, guid %s)。"
        .. "そのまま使うならこの guid を指定してください。"
        .. "別のトラックが要るなら違う名前にしてください（同名は名前で指し分けられません）",
        tostring(nm), i, track_guid(tr)), 0)
    end
  end
end

-- spec は単体（index か名前）でも配列でもよい。
-- **対象指定は必ず複数形を通す**。
-- 同じトラックを 2 回指しても 1 回だけ処理する。
local function resolve_tracks(spec)
  local list = (type(spec) == "table") and spec or { spec }
  if #list == 0 then error("track が空です", 0) end

  local out, seen = {}, {}
  for _, one in ipairs(list) do
    local tr, idx = resolve_track(one)
    if not seen[idx] then
      seen[idx] = true
      out[#out + 1] = { tr = tr, idx = idx }
    end
  end
  return out
end

-- 相対値。読んで足して書くまでを 1 チャンクに閉じるので往復は増えない。
local function add_db(tr, delta)
  local db = vol2db(_R.GetMediaTrackInfo_Value(tr, "D_VOL")) + delta
  if db > 24.0 then db = 24.0 elseif db < -150.0 then db = -150.0 end
  _R.SetMediaTrackInfo_Value(tr, "D_VOL", db2vol(db))
end

local function add_pan(tr, delta)
  local p = _R.GetMediaTrackInfo_Value(tr, "D_PAN") + delta
  if p > 1.0 then p = 1.0 elseif p < -1.0 then p = -1.0 end
  _R.SetMediaTrackInfo_Value(tr, "D_PAN", p)
end

local function track_index(tr)
  for i = 0, _R.CountTracks(0) - 1 do
    if _R.GetTrack(0, i) == tr then return i end
  end
  return -1
end

-- I_SENDMODE: 0=post-fader(post-pan) / 1=pre-fx / 3=post-fx(pre-fader)
local SEND_MODE_NAME = { [0] = "post-fader", [1] = "pre-fx", [3] = "post-fx" }

-- CreateTrackSend は同じ宛先への send を **何度でも重複して作る**（実機で確認）。
-- 張る前に必ずここで既存を探すこと。
local function find_send(src, dst)
  for i = 0, _R.GetTrackNumSends(src, 0) - 1 do
    if _R.GetTrackSendInfo_Value(src, 0, i, "P_DESTTRACK") == dst then return i end
  end
  return nil
end

-- I_DSTCHAN: 下位 10 bit が送り先のチャンネル位置（0 始まり）、1024 が立つとモノラル。
-- REAPER 7.80 実機: 送り先の I_NCHAN が 2 のまま 2（3/4ch）を入れても
-- 受け付けて true を返すが、**チャンネル数は増えない**（届かない）。増やすのは呼ぶ側。
-- I_SRCCHAN も下位 10 bit は同じ。上の桁は 0=ステレオ / 1=モノラル / n=2n チャンネル。
local function send_channels(src, i, param)
  local d = math.floor(_R.GetTrackSendInfo_Value(src, 0, i, param))
  if d < 0 then return nil end
  local pos, wide = d % 1024, math.floor(d / 1024)
  if param == "I_DSTCHAN" then wide = wide % 2 end
  if wide == 1 then return tostring(pos + 1) end
  if wide >= 2 then return string.format("%d-%d", pos + 1, pos + 2 * wide) end
  return string.format("%d/%d", pos + 1, pos + 2)
end

local function send_summary(src, i)
  local dst = _R.GetTrackSendInfo_Value(src, 0, i, "P_DESTTRACK")
  local mode = _R.GetTrackSendInfo_Value(src, 0, i, "I_SENDMODE")
  return {
    index      = i,
    source     = track_name(src),
    dest       = track_name(dst),
    dest_index = track_index(dst),
    volume_db  = vol2db(_R.GetTrackSendInfo_Value(src, 0, i, "D_VOL")),
    pan        = _R.GetTrackSendInfo_Value(src, 0, i, "D_PAN"),
    mode       = SEND_MODE_NAME[mode] or tostring(mode),
    midi_only  = _R.GetTrackSendInfo_Value(src, 0, i, "I_SRCCHAN") == -1,
    source_channels = send_channels(src, i, "I_SRCCHAN"),
    dest_channels = send_channels(src, i, "I_DSTCHAN"),
  }
end

-- ------------------------------------------------------------------ 時間
--
-- **Python は構文を正規化し、Lua が音楽的な時間を解決する**。
-- 小節を秒に直すにはテンポマップが要るので、ここでしか解けない。
--
-- REAPER 7.62 実機で測った前提。推測ではない:
--   * TimeMap2_beatsToTime(0, 0.0, m) の m は **0 始まり**。画面表示は 1 始まり。
--     120bpm 4/4 で m=0,1,2 → 0.0, 2.0, 4.0 秒。
--   * measuresIn を渡したときの beats は **拍子の分母の単位**であって QN ではない。
--     6/8 では 1 拍 = 8 分音符 = 0.25 秒（120bpm）。ここを QN と誤ると x/8 が全部ずれる。
--   * measuresIn を渡さない beats は QN。**同じ引数名で単位が違う。** 混ぜないこと。
--   * TimeMap2_timeToBeats の戻りは (小節内の拍, 小節 0 始まり, 分子, 総拍, 分母)。
--   * 小節線上でも「小節内の拍」は厳密に 0 にならない（実測 1e-11）。
--     **境界の判定に == を使わないこと。**
local TICKS_PER_BEAT = 960.0

local function to_time(spec)
  if type(spec) == "number" then return spec end
  if type(spec) ~= "table" or spec.kind == nil then
    error("位置を解釈できません: " .. tostring(spec), 0)
  end
  local k = spec.kind
  if k == "sec" then return spec.value end
  -- ユーザーと LLM が見る番号は 1 始まり。0 始まりに直すのはこの 2 行だけ。
  if k == "bar" then return _R.TimeMap2_beatsToTime(0, 0.0, spec.value - 1) end
  if k == "mbt" then
    local beats = (spec.beat - 1) + (spec.ticks / TICKS_PER_BEAT)
    return _R.TimeMap2_beatsToTime(0, beats, spec.bar - 1)
  end
  error("未知の位置です: " .. tostring(k), 0)
end

local function time_sig_denom(at)
  local _, _, _, _, cdenom = _R.TimeMap2_timeToBeats(0, at)
  if not cdenom or cdenom <= 0 then return 4 end
  return cdenom
end

-- 長さは「どこから測るか」で変わる（テンポ変化・拍子変化）。必ず at を渡す。
local function to_len(spec, at)
  at = at or 0.0
  if type(spec) == "number" then return spec end
  if type(spec) ~= "table" or spec.kind == nil then
    error("長さを解釈できません: " .. tostring(spec), 0)
  end
  local k = spec.kind
  if k == "sec" then return spec.value end

  if k == "bars" then
    -- 1 小節の秒数は一定ではない。小節線を数えて求める。
    local _, measures = _R.TimeMap2_timeToBeats(0, at)
    local whole = math.floor(spec.value)
    local from = _R.TimeMap2_beatsToTime(0, 0.0, measures)
    local to = _R.TimeMap2_beatsToTime(0, 0.0, measures + whole)
    local frac = spec.value - whole
    if frac > 0 then
      local nxt = _R.TimeMap2_beatsToTime(0, 0.0, measures + whole + 1)
      to = to + (nxt - to) * frac
    end
    return to - from
  end

  local qn
  if k == "note" then
    qn = 4.0 * spec.num / spec.den * (spec.mult or 1.0)
  elseif k == "beats" then
    -- 「拍」は拍子の分母が示す音価。6/8 の 1 拍は 8 分音符（= 0.5 QN）。
    qn = spec.value * (4.0 / time_sig_denom(at))
  else
    error("未知の長さです: " .. tostring(k), 0)
  end
  return _R.TimeMap2_QNToTime(0, _R.TimeMap2_timeToQN(0, at) + qn) - at
end

-- 位置と「終端位置 または 長さ」から秒の区間を作る。逆順なら入れ替える。
local function to_span(at_spec, end_spec, len_spec)
  local s = to_time(at_spec)
  if end_spec ~= nil then
    local e = to_time(end_spec)
    if e < s then return e, s end
    return s, e
  end
  if len_spec ~= nil then return s, s + to_len(len_spec, s) end
  return s, s
end

-- 秒 → "5.1.0"。write と read の表記を揃えるために返り値で必ず使う。
local function time_to_mbt(t)
  local beats_in, measures, cml = _R.TimeMap2_timeToBeats(0, t)
  local beat = math.floor(beats_in)
  local ticks = math.floor((beats_in - beat) * TICKS_PER_BEAT + 0.5)
  -- 小節線の直前が 3.9999… になる丸め落ちを繰り上げで吸収する
  if ticks >= TICKS_PER_BEAT then beat = beat + 1; ticks = 0 end
  if cml and cml > 0 and beat >= cml then measures = measures + 1; beat = 0 end
  return string.format("%d.%d.%d", measures + 1, beat + 1, ticks)
end

-- テンポ／拍子マーカー。空なら []（曲の先頭の値は TimeMap_GetTimeSigAtTime が持つ）。
-- timesig が 0/0 のマーカーはテンポだけ変える（実機の「拍子なし」）。
local function list_tempo_map()
  local out = arr({})
  local n = _R.CountTempoTimeSigMarkers(0)
  for i = 0, n - 1 do
    local ok, timepos, _, _, bpm, num, den, linear = _R.GetTempoTimeSigMarker(0, i)
    if ok then
      local row = { at = time_to_mbt(timepos), time = timepos, bpm = bpm }
      if num ~= 0 and den ~= 0 then row.time_sig = arr({ num, den }) end
      if linear then row.linear = true end
      out[#out + 1] = row
    end
  end
  return out
end

-- その秒にあるマーカーの index。無ければ nil。
-- FindTempoTimeSigMarker は「その時点で効いている」= 直前も含むので使わない。
local function find_tempo_at(t)
  local n = _R.CountTempoTimeSigMarkers(0)
  for i = 0, n - 1 do
    local ok, timepos = _R.GetTempoTimeSigMarker(0, i)
    if ok and math.abs(timepos - t) < 1e-7 then return i, timepos end
  end
  return nil
end

-- --------------------------------------------------------------- マーカー

-- EnumProjectMarkers3 は **位置順**に返す。番号(number)は作成順のままなので
-- 「3 番目のマーカー」と「番号 3 のマーカー」は一致しない。number で指す。
local function list_markers()
  local out = arr({})
  local i = 0
  while true do
    local ok, isrgn, pos, rgnend, name, number, color = _R.EnumProjectMarkers3(0, i)
    if not ok or ok == 0 then break end
    local m = {
      number = number,
      name = name or "",
      region = isrgn and true or false,
      position = pos,
      position_mbt = time_to_mbt(pos),
    }
    if isrgn then
      m.end_position = rgnend
      m.length = rgnend - pos
    end
    if color and color ~= 0 then m.color = color end
    out[#out + 1] = m
    i = i + 1
  end
  return out
end

local function marker_label(m)
  return string.format("%d:%s%s", m.number,
    (m.name ~= "" and m.name or "(名前なし)"), m.region and " [region]" or "")
end

-- 名前（部分一致）か番号で指す。曖昧なら候補を挙げて失敗する（トラックと同じ UX）。
local function resolve_markers(spec)
  local all = list_markers()
  if #all == 0 then error("プロジェクトにマーカーがありません", 0) end

  local list = (type(spec) == "table") and spec or { spec }
  if #list == 0 then error("消す対象が空です", 0) end

  local out, seen = {}, {}
  for _, one in ipairs(list) do
    local hits = {}
    if type(one) == "number" then
      for _, m in ipairs(all) do
        if m.number == math.floor(one) then hits[#hits + 1] = m end
      end
      if #hits == 0 then
        local names = {}
        for _, m in ipairs(all) do names[#names + 1] = marker_label(m) end
        error(string.format("番号 %d のマーカーはありません。現在: %s",
          math.floor(one), table.concat(names, ", ")), 0)
      end
    else
      local q = tostring(one):lower()
      local exact = {}
      for _, m in ipairs(all) do
        local nm = m.name:lower()
        if nm == q then exact[#exact + 1] = m
        elseif nm ~= "" and nm:find(q, 1, true) then hits[#hits + 1] = m end
      end
      if #exact > 0 then hits = exact end
      if #hits == 0 then
        -- 名前で当たらなければ "marker 3" / "region 1" を種別付きの番号指定として読む。
        -- 番号列はマーカーとリージョンで別なので、これが番号衝突の唯一の逃げ道になる。
        local kind, num = q:match("^%s*(%a+)%s*#?%s*(%d+)%s*$")
        if kind == "marker" or kind == "region" then
          local want_region = (kind == "region")
          for _, m in ipairs(all) do
            if m.region == want_region and m.number == tonumber(num) then
              hits[#hits + 1] = m
            end
          end
        end
      end
      if #hits == 0 then
        local names = {}
        for _, m in ipairs(all) do names[#names + 1] = marker_label(m) end
        error(string.format("'%s' に一致するマーカーはありません。現在: %s",
          tostring(one), table.concat(names, ", ")), 0)
      end
    end
    if #hits > 1 then
      local names, same_number = {}, true
      for _, m in ipairs(hits) do
        names[#names + 1] = marker_label(m)
        if m.number ~= hits[1].number then same_number = false end
      end
      -- 番号まで同じ（= マーカーとリージョンで番号列が別）なら「番号で指定」は詰む。
      local hint = "。番号で指定してください"
      if same_number then
        hint = string.format(
          '。番号が同じなので "marker %d" / "region %d" のように種別を付けて指定してください',
          hits[1].number, hits[1].number)
      end
      error(string.format("'%s' が複数のマーカーに一致します -> %s%s",
        tostring(one), table.concat(names, ", "), hint), 0)
    end
    local key = (hits[1].region and "r" or "m") .. tostring(hits[1].number)
    if not seen[key] then
      seen[key] = true
      out[#out + 1] = hits[1]
    end
  end
  return out
end

-- ----------------------------------------------------------- トランスポート

-- GetPlayState はビットマスク: 1=再生 / 2=一時停止 / 4=録音
local function transport_state()
  local st = math.floor(_R.GetPlayState() or 0)
  local playing = (st & 1) ~= 0
  local paused = (st & 2) ~= 0
  local recording = (st & 4) ~= 0
  local name = "stopped"
  if recording then name = "recording"
  elseif paused then name = "paused"
  elseif playing then name = "playing" end

  local ts_start, ts_end = _R.GetSet_LoopTimeRange(false, false, 0, 0, false)
  local cursor = _R.GetCursorPosition()
  return {
    state = name,
    playing = playing,
    paused = paused,
    recording = recording,
    cursor = cursor,
    cursor_mbt = time_to_mbt(cursor),
    play_position = _R.GetPlayPosition(),
    time_selection = arr({ ts_start, ts_end }),
    time_selection_mbt = arr({ time_to_mbt(ts_start), time_to_mbt(ts_end) }),
    loop = _R.GetSetRepeat(-1) == 1,
    tempo = _R.Master_GetTempo(),
  }
end

local function track_summary(tr, i)
  return {
    frozen = _R.GetMediaTrackInfo_Value(tr, "I_FREEZECOUNT") > 0 or nil,
    index = i,
    name = track_name(tr),
    guid = track_guid(tr),
    volume_db = vol2db(_R.GetMediaTrackInfo_Value(tr, "D_VOL")),
    pan = _R.GetMediaTrackInfo_Value(tr, "D_PAN"),
    mute = _R.GetMediaTrackInfo_Value(tr, "B_MUTE") > 0.5,
    solo = _R.GetMediaTrackInfo_Value(tr, "I_SOLO") > 0,
    armed = _R.GetMediaTrackInfo_Value(tr, "I_RECARM") > 0,
    selected = _R.IsTrackSelected(tr),
    item_count = _R.CountTrackMediaItems(tr),
    folder_depth = _R.GetMediaTrackInfo_Value(tr, "I_FOLDERDEPTH"),
    fx_count = _R.TrackFX_GetCount(tr),
  }
end

-- ------------------------------------------------------------------ MIDI
--
-- REAPER 7.62 実機で測った前提。推測ではない:
--   * take の PPQ は 960 tick / QN で、**原点はアイテムの先頭**。
--     プロジェクト先頭は負の PPQ になる。位置は必ず MIDI_GetPPQPosFromProjTime で解く。
--   * MBT の tick（1/960 拍）と PPQ の tick（1/960 QN）は**別物**。
--     4/4 では一致するので気づけない。両者は直接変換せず、必ず秒を経由する。
--   * MIDI_InsertNote は範囲外の値を拒否せず**黙って化かす**（pitch は mod 128、
--     vel 0 はノートごと消える）。それでも true を返す。検査は Python 側で済ませてある。
--   * アイテム長とソース長は別物。D_LENGTH を伸ばしてもソース末尾は動かず、
--     既定の B_LOOPSRC = 1 と合わさって**中身が繰り返す**。書いたら必ず fit_item を通す。

local NOTE_NAMES = { "C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B" }

-- C3 = 60 固定（REAPER の表示オフセット設定には追従しない）。0 = "C-2" / 127 = "G8"。
-- Python 側の parse_note と対で往復する。片方だけ直すと読み書きがずれる。
local function note_name(pitch)
  local p = math.floor(pitch)
  return NOTE_NAMES[(p % 12) + 1] .. tostring(math.floor(p / 12) - 2)
end

local function item_pos(item)
  return _R.GetMediaItemInfo_Value(item, "D_POSITION")
end

local function item_end(item)
  return item_pos(item) + _R.GetMediaItemInfo_Value(item, "D_LENGTH")
end

local function item_guid(item)
  local ok, g = _R.GetSetMediaItemInfo_String(item, "GUID", "", false)
  if not ok then return "" end
  return g or ""
end

-- take の無い空アイテムで TakeIsMIDI を呼ぶと **Lua エラーになる**（実測）。
-- nil を先に見ること。MIDI でなければ nil を返す。
local function midi_take(item)
  local take = _R.GetActiveTake(item)
  if take == nil then return nil end
  if not _R.TakeIsMIDI(take) then return nil end
  return take
end

local function track_item_index(tr, item)
  for i = 0, _R.CountTrackMediaItems(tr) - 1 do
    if _R.GetTrackMediaItem(tr, i) == item then return i end
  end
  return -1
end

local function item_record(tr, idx)
  local item = _R.GetTrackMediaItem(tr, idx)
  return {
    item = item, take = midi_take(item), idx = idx, guid = item_guid(item),
    pos = item_pos(item), len = _R.GetMediaItemInfo_Value(item, "D_LENGTH"),
  }
end

local function item_label(rec)
  return string.format("%d:%s (%s〜%s)", rec.idx, rec.guid,
    time_to_mbt(rec.pos), time_to_mbt(rec.pos + rec.len))
end

local function midi_items(tr)
  local out = {}
  for i = 0, _R.CountTrackMediaItems(tr) - 1 do
    local rec = item_record(tr, i)
    if rec.take ~= nil then out[#out + 1] = rec end
  end
  return out
end

local function note_count(take)
  local _, notes = _R.MIDI_CountEvts(take)
  return notes or 0
end

-- ノート以外のイベント（CC・ピッチベンド・アフタータッチ・プログラムチェンジ）。
-- prelude の local は 200 個までなので、関数はテーブル 1 つにまとめる。
--
-- REAPER 7.80 実機で測った前提:
--   * MIDI_InsertCC は範囲外の値を拒否せず**黙って化かす**（値 200 → 72）。それでも true を返す
--   * 補間の形はイベントごとに持つ（MIDI_SetCCShape）。既定は 0 = square。
--     **エンベロープとは 0 と 1 が逆**（CC は 0 = square / 1 = linear）
--   * 同じ位置に同じ CC を入れると**重複して 2 つ残る**
--   * アイテムより後ろに書くとソースが伸びる（ノートと同じ）
local CC = {
  STATUS = { cc = 176, program = 192, aftertouch = 208, pitchbend = 224 },
  KIND = { [176] = "cc", [192] = "program", [208] = "aftertouch", [224] = "pitchbend" },
  SHAPES = { [0] = "square", [1] = "linear", [2] = "slow", [3] = "fast_start",
             [4] = "fast_end", [5] = "bezier" },
  LIMITS = { cc = { 0, 127 }, program = { 0, 127 }, aftertouch = { 0, 127 },
             pitchbend = { -8192, 8191 } },
}

function CC.count(take)
  local _, _, ccs = _R.MIDI_CountEvts(take)
  return ccs or 0
end

-- 値を持つのは msg3（CC）/ msg2（program・aftertouch）/ 14 bit（pitchbend、中央 = 0）
function CC.get(take, i)
  local ok, sel, mute, ppq, status, chan, m2, m3 = _R.MIDI_GetCC(take, i)
  if not ok then return nil end
  local e = { i = i, ppq = ppq, chan = chan, kind = CC.KIND[status], sel = sel, mute = mute }
  if e.kind == "cc" then e.num, e.value = m2, m3
  elseif e.kind == "pitchbend" then e.value = m3 * 128 + m2 - 8192
  else e.value = m2 end
  return e
end

function CC.bytes(kind, num, value)
  if kind == "cc" then return num, value end
  if kind == "pitchbend" then
    local v = value + 8192
    return v % 128, math.floor(v / 128)
  end
  return value, 0
end

function CC.same_lane(a, b)
  return a.kind == b.kind and a.num == b.num and a.chan == b.chan
end

-- 書くレーンの既存イベントを消す。clear_all（replace）ならレーンごと、
-- そうでなければ書く範囲（1 点ならその位置、ランプなら始点〜終点）だけ。
-- 残すと、同じ位置に 2 つ並んだり、ランプの途中で古い値に跳ねたりする。
function CC.clear(take, plan, clear_all)
  for i = CC.count(take) - 1, 0, -1 do
    local e = CC.get(take, i)
    if e ~= nil and e.kind ~= nil then
      for _, p in ipairs(plan) do
        if CC.same_lane(e, p) and (clear_all
            or (e.ppq >= p.from_ppq - 0.5 and e.ppq <= p.to_ppq + 0.5)) then
          _R.MIDI_DeleteCC(take, i)
          break
        end
      end
    end
  end
end

-- plan = { {at=秒, fin=秒 or nil, kind, num, chan, from, to, shape, tension}, ... }
function CC.insert(take, plan, clear_all)
  if #plan == 0 then return 0 end
  for _, p in ipairs(plan) do
    p.from_ppq = math.floor(_R.MIDI_GetPPQPosFromProjTime(take, p.at) + 0.5)
    p.to_ppq = p.from_ppq
    if p.fin ~= nil then
      p.to_ppq = math.floor(_R.MIDI_GetPPQPosFromProjTime(take, p.fin) + 0.5)
      if p.to_ppq <= p.from_ppq then p.to_ppq = p.from_ppq + 1 end
    end
  end
  CC.clear(take, plan, clear_all)

  -- 点の列に直す。続くランプの継ぎ目（終点と次の始点）が同じ値なら 1 点にまとめ、
  -- 違う値なら両方残す（そこで値が跳ぶ、という書き方なので）。
  local list, index = {}, {}
  local function key(e, ppq, value)
    return string.format("%s:%s:%d:%d:%d", e.kind, tostring(e.num), e.chan, ppq, value)
  end
  local function put(p, ppq, value, shape)
    local k = key(p, ppq, value)
    local e = index[k]
    if e == nil then
      e = { p = p, ppq = ppq, value = value, shape = 0 }
      index[k] = e
      list[#list + 1] = e
    end
    if shape ~= nil then e.shape, e.tension = shape, p.tension end
  end
  for _, p in ipairs(plan) do
    if p.fin == nil then
      put(p, p.from_ppq, p.from, p.shape)
    else
      -- なめらかな変化は REAPER の補間に任せる。2 点で済むので後から直しやすい
      put(p, p.from_ppq, p.from, p.shape or 1)
      put(p, p.to_ppq, p.to, nil)
    end
  end

  local shaped = false
  for _, e in ipairs(list) do
    local m2, m3 = CC.bytes(e.p.kind, e.p.num, e.value)
    _R.MIDI_InsertCC(take, false, e.p.mute or false, e.ppq, CC.STATUS[e.p.kind], e.p.chan, m2, m3)
    if e.shape ~= 0 then shaped = true end
  end
  _R.MIDI_Sort(take)
  if shaped then
    -- 挿入した位置は並び順で決まる（末尾とは限らない）ので、最後に 1 回なめて形を付ける
    for i = 0, CC.count(take) - 1 do
      local e = CC.get(take, i)
      local want = e ~= nil and e.kind ~= nil
        and index[key(e, math.floor(e.ppq + 0.5), e.value)] or nil
      if want and want.shape ~= 0 then
        _R.MIDI_SetCCShape(take, i, want.shape, want.tension or 0.0, true)
      end
    end
    _R.MIDI_Sort(take)
  end
  return #list
end

-- write_midi の notes にそのまま足せる形で返す。2 番目は、書ける形で表せない
-- イベント（ポリフォニックアフタータッチ）の数、3 番目は limit で切る前の数。
function CC.read(take, from_t, to_t, limit)
  local out, other, total = {}, 0, 0
  for i = 0, CC.count(take) - 1 do
    local e = CC.get(take, i)
    if e ~= nil then
      local t = _R.MIDI_GetProjTimeFromPPQPos(take, e.ppq)
      local keep = (from_t == nil or t >= from_t - 1e-9) and (to_t == nil or t < to_t - 1e-9)
      if keep and e.kind == nil then other = other + 1
      elseif keep then
        total = total + 1
        if #out < limit then
          local row = { start = time_to_mbt(t), chan = e.chan + 1 }
          if e.kind == "cc" then row.cc, row.value = e.num, e.value
          else row[e.kind] = e.value end
          local ok, shape, tension = _R.MIDI_GetCCShape(take, i)
          if ok and shape ~= 0 and e.kind ~= "program" then
            row.shape = CC.SHAPES[shape]
            if shape == 5 and tension ~= 0 then row.tension = tension end
          end
          if e.mute then row.mute = true end
          out[#out + 1] = row
        end
      end
    end
  end
  return arr(out), other, total
end

-- edit_midi の cc_edit。op = {set=} / {add=} / {scale=} / {delete=true}
function CC.edit(take, sel, op)
  local from_t = sel.from_spec ~= nil and to_time(sel.from_spec) or nil
  local to_t = sel.to_spec ~= nil and to_time(sel.to_spec) or nil
  local hits, clamped = 0, 0
  for i = CC.count(take) - 1, 0, -1 do
    local e = CC.get(take, i)
    local hit = e ~= nil and e.kind == sel.cc_kind and e.num == sel.cc_num
      and (sel.chan == nil or e.chan + 1 == sel.chan)
    if hit and (from_t ~= nil or to_t ~= nil) then
      local t = _R.MIDI_GetProjTimeFromPPQPos(take, e.ppq)
      if from_t ~= nil and t < from_t - 1e-9 then hit = false end
      if to_t ~= nil and t >= to_t - 1e-9 then hit = false end
    end
    if hit then
      hits = hits + 1
      if op.delete then
        _R.MIDI_DeleteCC(take, i)
      else
        local v = op.set or (op.add and e.value + op.add) or e.value * op.scale
        v = math.floor(v + 0.5)
        local lo, hi = CC.LIMITS[e.kind][1], CC.LIMITS[e.kind][2]
        if v < lo then v, clamped = lo, clamped + 1
        elseif v > hi then v, clamped = hi, clamped + 1 end
        local m2, m3 = CC.bytes(e.kind, e.num, v)
        -- 位置と形は触らない（nil = 変えない）
        _R.MIDI_SetCC(take, i, nil, nil, nil, nil, nil, m2, m3, true)
      end
    end
  end
  _R.MIDI_Sort(take)
  return hits, clamped
end

-- 返り値用。pos / len は**その場で読み直す**（fit_item の後に呼ばれる）。
local function item_summary(tr, rec)
  local pos = item_pos(rec.item)
  local len = _R.GetMediaItemInfo_Value(rec.item, "D_LENGTH")
  local ccs = rec.take and CC.count(rec.take) or 0
  return {
    track = track_name(tr),
    index = track_item_index(tr, rec.item),
    guid = item_guid(rec.item),
    position = pos,
    position_mbt = time_to_mbt(pos),
    length = len,
    end_mbt = time_to_mbt(pos + len),
    note_count = rec.take and note_count(rec.take) or 0,
    -- ノート以外のイベントがあるときだけ出す（書き換えの返り値で存在に気づけるように）
    cc_count = ccs > 0 and ccs or nil,
  }
end

-- spec は GUID（"{...}"）か 0 始まりの index。index は**全アイテム**の位置順。
local function resolve_item(tr, spec)
  local n = _R.CountTrackMediaItems(tr)
  if n == 0 then
    error(string.format("トラック '%s' にアイテムがありません。write_midi で作ってください",
      track_name(tr)), 0)
  end
  if type(spec) == "number" then
    local i = math.floor(spec)
    if i < 0 or i >= n then
      error(string.format("トラック '%s' のアイテム index %d は範囲外です (0..%d)",
        track_name(tr), i, n - 1), 0)
    end
    return item_record(tr, i)
  end
  if looks_like_guid(spec) then
    local want = tostring(spec):match("^%s*(.-)%s*$"):lower()
    for i = 0, n - 1 do
      local rec = item_record(tr, i)
      if rec.guid:lower() == want then return rec end
    end
    error(string.format(
      "GUID %s のアイテムはトラック '%s' にありません（消されたか、別のトラックのものです）",
      tostring(spec), track_name(tr)), 0)
  end
  error(string.format(
    'アイテムは guid（"{...}"）か 0 始まりの index で指定してください: %s', tostring(spec)), 0)
end

local function require_midi(tr, rec)
  if rec.take == nil then
    error(string.format(
      "トラック '%s' のアイテム %d は MIDI アイテムではありません（MIDI にしか書けません）",
      track_name(tr), rec.idx), 0)
  end
  return rec
end

-- MIDI アイテムがちょうど 1 つならそれ、0 個なら nil。
-- 複数なら候補を挙げて失敗する（**書きは曖昧なら止まる**）。
local function single_midi_item(tr)
  local items = midi_items(tr)
  if #items == 0 then return nil end
  if #items == 1 then return items[1] end
  local labels = {}
  for _, rec in ipairs(items) do labels[#labels + 1] = item_label(rec) end
  error(string.format(
    "トラック '%s' に MIDI アイテムが %d 個あります。item に guid を指定してください: %s",
    track_name(tr), #items, table.concat(labels, " / ")), 0)
end

-- 書き込みカーソルの初期値。
-- at があればそれ、無ければ最初に start を持つノート、それも無ければ 1 小節目。
local function default_cursor(notes)
  for _, n in ipairs(notes) do
    if n.start ~= nil then return to_time(n.start) end
  end
  return to_time({ kind = "bar", value = 1 })
end

local function overlapping_items(tr, s, e)
  local out = {}
  for _, rec in ipairs(midi_items(tr)) do
    if rec.pos < e - 1e-9 and (rec.pos + rec.len) > s + 1e-9 then out[#out + 1] = rec end
  end
  return out
end

-- 同じ位置に MIDI アイテムを 2 つ作れてしまう（実測）。両方鳴るので耳でしか気づけない。
-- add_track の同名チェックと同じで、**作る前に**止めて取っ手（guid）を渡す。
local function assert_no_overlap(tr, s, e)
  local hits = overlapping_items(tr, s, e)
  if #hits == 0 then return end
  local labels = {}
  for _, rec in ipairs(hits) do labels[#labels + 1] = item_label(rec) end
  error(string.format(
    '%s〜%s には既に MIDI アイテムがあります: %s。'
    .. '置き換えるなら item="%s"、足すなら mode="merge" を付けてください',
    time_to_mbt(s), time_to_mbt(e), table.concat(labels, " / "), hits[1].guid), 0)
end

-- merge / append の宛先。重なりが 1 つならそれ、0 なら nil、複数なら候補を挙げて失敗する。
local function pick_overlapping(tr, s, e)
  local hits = overlapping_items(tr, s, e)
  if #hits == 0 then return nil end
  if #hits == 1 then return hits[1] end
  local labels = {}
  for _, rec in ipairs(hits) do labels[#labels + 1] = item_label(rec) end
  error(string.format(
    "%s〜%s に MIDI アイテムが %d 個重なっています。item に guid を指定してください: %s",
    time_to_mbt(s), time_to_mbt(e), #hits, table.concat(labels, " / ")), 0)
end

-- ノート列を「秒」に展開する。**アイテムを作る前に範囲を知る必要がある**ので、
-- 挿入（PPQ が要る = take が要る）とは分けてある。
-- カーソルの規則: start があればそこへ跳び、無ければ続きに置く。
local function plan_notes(notes, cursor)
  local start_cursor = cursor
  local out, first, last = {}, nil, cursor
  local ccs = {}
  for i, n in ipairs(notes) do
    local at = cursor
    if n.start ~= nil then at = to_time(n.start) end
    if n.kind ~= nil then
      -- ノート以外は**カーソルを動かさない**（次のノートと同じ位置に置ける）
      local fin = nil
      if n.len ~= nil then
        fin = at + to_len(n.len, at)
        if fin <= at then error(string.format("notes[%d] の長さが 0 以下になりました", i), 0) end
      end
      if first == nil or at < first then first = at end
      if (fin or at) > last then last = fin or at end
      ccs[#ccs + 1] = { at = at, fin = fin, kind = n.kind, num = n.num, chan = n.chan,
                        from = n.from, to = n.to, shape = n.shape, tension = n.tension,
                        mute = n.mute }
      goto continue
    end
    local len = to_len(n.len, at)
    if len <= 0 then
      error(string.format("notes[%d] の長さが 0 以下になりました", i), 0)
    end
    cursor = at + len
    if cursor > last then last = cursor end
    if not n.rest then
      if first == nil or at < first then first = at end
      out[#out + 1] = { at = at, fin = at + len, pitches = n.pitches,
                        vel = n.vel, chan = n.chan, sel = n.sel, mute = n.mute }
    end
    ::continue::
  end
  return out, first or start_cursor, last, ccs
end

-- **ループの中で MIDI_Sort を呼ばない**（性能の地雷）。末尾で 1 回だけ。
local function insert_notes(take, plan)
  local written = 0
  for _, e in ipairs(plan) do
    local sp = _R.MIDI_GetPPQPosFromProjTime(take, e.at)
    local ep = _R.MIDI_GetPPQPosFromProjTime(take, e.fin)
    if ep <= sp then ep = sp + 1 end
    for _, pitch in ipairs(e.pitches) do
      _R.MIDI_InsertNote(take, e.sel or false, e.mute or false,
        sp, ep, e.chan, pitch, e.vel, true)
      written = written + 1
    end
  end
  _R.MIDI_Sort(take)
  return written
end

local function clear_notes(take)
  for i = note_count(take) - 1, 0, -1 do
    _R.MIDI_DeleteNote(take, i)
  end
end

-- アイテムをこの範囲に合わせ、**ループを切る**。
-- D_LENGTH だけ変えるとソース末尾は付いてこず、既定の B_LOOPSRC = 1 と合わさって
-- 中身が繰り返す（実測）。返り値と鳴る音が食い違うのを防ぐ。
local function fit_item(item, s, e)
  if e - s < 1e-6 then e = s + 1e-6 end
  _R.MIDI_SetItemExtents(item, _R.TimeMap2_timeToQN(0, s), _R.TimeMap2_timeToQN(0, e))
  _R.SetMediaItemInfo_Value(item, "B_LOOPSRC", 0)
end

-- 編集（クオンタイズ・length_scale）でノートがアイテムの外へ出ることがある。
-- はみ出したら伸ばす。**縮めはしない**（アイテムの端はユーザーが決めたものかもしれない）。
local function grow_item_to_notes(item, take)
  local last = nil
  for i = 0, note_count(take) - 1 do
    local ok, _, _, _, ep = _R.MIDI_GetNote(take, i)
    if ok then
      local e = _R.MIDI_GetProjTimeFromPPQPos(take, ep)
      if last == nil or e > last then last = e end
    end
  end
  if last ~= nil and last > item_end(item) then fit_item(item, item_pos(item), last) end
end

-- **アイテムと MIDI の変更は、これを呼ばないと undo 履歴に積まれない**（実機で確認）。
-- `Undo_EndBlock` の flags を -1（全部）にしても駄目で、`UpdateItemInProject` でも
-- `MarkProjectDirty` でも駄目。トラックを dirty にして初めて REAPER が気づく。
-- 忘れると「LLM が書いた MIDI を Ctrl+Z で戻せない」という、
-- **fake では絶対に出ない**壊れ方になる（fake は undo ブロックの有無しか見ていない）。
local function touch_item(tr, item)
  _R.MarkTrackItemsDirty(tr, item)
end

local function new_midi_item(tr, s, e)
  if e - s < 1e-6 then e = s + 1e-6 end
  local item = _R.CreateNewMIDIItemInProj(tr, s, e, false)
  if item == nil then
    error(string.format("トラック '%s' に MIDI アイテムを作れませんでした", track_name(tr)), 0)
  end
  return { item = item, take = midi_take(item), idx = track_item_index(tr, item),
           guid = item_guid(item), pos = s, len = e - s }
end

-- write と read で表記を揃える。
-- start は MBT（テンポマップを解かないと意味が取れない）、len は秒（音価に逆変換すると
-- 1 tick のズレで "1/4" が別の音価に化けて往復が壊れる）。
local function read_notes(take, item, from_t, to_t)
  local out = arr({})
  local outside = 0
  local ipos, iend = item_pos(item), item_end(item)
  for i = 0, note_count(take) - 1 do
    local ok, sel, mute, sp, ep, chan, pitch, vel = _R.MIDI_GetNote(take, i)
    if ok then
      local s = _R.MIDI_GetProjTimeFromPPQPos(take, sp)
      local e = _R.MIDI_GetProjTimeFromPPQPos(take, ep)
      local keep = true
      if from_t ~= nil and e <= from_t + 1e-9 then keep = false end
      if to_t ~= nil and s >= to_t - 1e-9 then keep = false end
      if keep then
        local note = { note = note_name(pitch), start = time_to_mbt(s),
                       len = e - s, vel = vel, chan = chan + 1 }
        if sel then note.sel = true end
        if mute then note.mute = true end
        out[#out + 1] = note
        -- アイテムを縮めてもノートは消えない（見えなくなるだけ）。黙って隠さない。
        if s < ipos - 1e-9 or e > iend + 1e-9 then outside = outside + 1 end
      end
    end
  end
  return out, outside
end

-- edit_midi の対象。MIDI_SetNote は index で指すので index の配列を返す。
local function select_notes(take, sel)
  local out = {}
  if sel.kind == "selected" then
    -- REAPER 上の選択。LLM から見えない状態に見えるが、read_midi が sel を返すので見える。
    local idx = -1
    while true do
      idx = _R.MIDI_EnumSelNotes(take, idx)
      if idx == nil or idx < 0 then break end
      out[#out + 1] = idx
    end
    return out
  end
  local from_t = sel.from_spec ~= nil and to_time(sel.from_spec) or nil
  local to_t = sel.to_spec ~= nil and to_time(sel.to_spec) or nil
  for i = 0, note_count(take) - 1 do
    local ok, _, _, sp, ep, chan, pitch = _R.MIDI_GetNote(take, i)
    if ok then
      local keep = true
      if sel.pitch_lo ~= nil and pitch < sel.pitch_lo then keep = false end
      if sel.pitch_hi ~= nil and pitch > sel.pitch_hi then keep = false end
      if sel.chan ~= nil and (chan + 1) ~= sel.chan then keep = false end
      if keep and (from_t ~= nil or to_t ~= nil) then
        local s = _R.MIDI_GetProjTimeFromPPQPos(take, sp)
        local e = _R.MIDI_GetProjTimeFromPPQPos(take, ep)
        if from_t ~= nil and e <= from_t + 1e-9 then keep = false end
        if to_t ~= nil and s >= to_t - 1e-9 then keep = false end
      end
      if keep then out[#out + 1] = i end
    end
  end
  return out
end

-- 移調で 0〜127 を外れる音があれば、**1 音も動かさずに**失敗する。
-- クランプは和音の形が変わる形で静かに間違える。
local function assert_transposable(take, idxs, semitones)
  local bad, worst, worst_pitch = 0, 0, nil
  for _, i in ipairs(idxs) do
    local ok, _, _, _, _, _, pitch = _R.MIDI_GetNote(take, i)
    if ok then
      local p = pitch + semitones
      local over = 0
      if p > 127 then over = p - 127 elseif p < 0 then over = -p end
      if over > 0 then
        bad = bad + 1
        if over > worst then worst, worst_pitch = over, pitch end
      end
    end
  end
  if bad > 0 then
    local room = (semitones > 0) and (semitones - worst) or (semitones + worst)
    error(string.format(
      "移調すると %d 音が範囲外になります（%s を %+d すると 0〜127 を外れます）。"
      .. "%+d までなら通ります",
      bad, note_name(worst_pitch), semitones, room), 0)
  end
end

-- クオンタイズは QN グリッドで解く（音価は拍子に左右されない）。
-- **開始位置だけ**動かし、長さは保つ。長さを変えたいなら length_scale を使う。
local function quantize_time(t, grid_qn, strength, swing)
  local qn = _R.TimeMap2_timeToQN(0, t)
  local slot = math.floor(qn / grid_qn + 0.5)
  local target = slot * grid_qn
  if swing ~= 0 and (slot % 2) ~= 0 then target = target + swing * grid_qn / 3.0 end
  return _R.TimeMap2_QNToTime(0, qn + (target - qn) * strength)
end

-- min_time はアイテムの先頭。**そこより前には動かさない。**
-- グリッドがアイテムの外に来ることは普通にある（アイテムの頭に置いた音を
-- クオンタイズすると 1 つ前のスロットに寄りうる）。外に出た音は鳴らないし見えない。
-- スケール外の音を近いスケール音へ寄せる。等距離なら下。
-- 0〜127 の外へは寄せない（127 の上へ寄るなら下を選ぶ）。
local function snap_to_scale(pitch, pcs)
  local in_scale = {}
  for _, pc in ipairs(pcs) do in_scale[pc] = true end
  if in_scale[pitch % 12] then return pitch end
  for d = 1, 6 do
    local lo, hi = pitch - d, pitch + d
    if lo >= 0 and in_scale[lo % 12] then return lo end
    if hi <= 127 and in_scale[hi % 12] then return hi end
  end
  return pitch
end

-- 再現できる乱数（Park–Miller）。Lua の math.random は版で列が変わるので使わない。
-- 掛け算は 16807 × 2^31 < 2^53 なので浮動小数でも正確。
local function seeded_rng(seed)
  local x = (math.floor(seed) % 2147483646) + 1
  return function()
    x = (x * 16807) % 2147483647
    return x / 2147483647
  end
end

-- 正規分布（σ = 範囲の半分）を ±範囲で切る。外れたら引き直す
local function bounded_gauss(rnd, range)
  for _ = 1, 16 do
    local z = math.sqrt(-2.0 * math.log(rnd())) * math.cos(2.0 * math.pi * rnd())
    local v = z * range / 2.0
    if v >= -range and v <= range then return v end
  end
  return 0.0
end

-- 秒か QN のずれ（Python の _small_time）を、時刻 t からの秒に直す
local function shift_time(t, d, k)
  if d.sec ~= nil then return t + d.sec * k end
  local qn = _R.TimeMap2_timeToQN(0, t)
  return _R.TimeMap2_QNToTime(0, qn + d.qn * k)
end

-- 適用の順番は固定:
-- 移調 → スケール → クオンタイズ（スウィング） → ヒューマナイズ → ストラム → 長さの倍率 → ベロシティ
-- min_time はアイテムの先頭。**そこより前には動かさない。**
local function edit_notes(take, idxs, ops, min_time)
  local notes = {}
  for _, i in ipairs(idxs) do
    local ok, _, _, sp, ep, _, pitch, vel = _R.MIDI_GetNote(take, i)
    if ok then
      local s = _R.MIDI_GetProjTimeFromPPQPos(take, sp)
      notes[#notes + 1] = { i = i, sp = sp, ep = ep, s = s,
        len = _R.MIDI_GetProjTimeFromPPQPos(take, ep) - s, pitch = pitch, vel = vel }
    end
  end
  -- 時間順（同時なら低い音から）。乱数を引く順番と傾斜の向きをこれで決める
  table.sort(notes, function(a, b)
    if a.s ~= b.s then return a.s < b.s end
    if a.pitch ~= b.pitch then return a.pitch < b.pitch end
    return a.i < b.i
  end)

  local moved = {}
  local timing = ops.quantize ~= nil or ops.length_scale ~= nil
  local function clamp_start(n)
    if min_time ~= nil and n.s < min_time then n.s = min_time end
  end

  for _, n in ipairs(notes) do
    if ops.transpose ~= nil then n.pitch = n.pitch + ops.transpose end
    if ops.scale ~= nil then
      local p = snap_to_scale(n.pitch, ops.scale)
      if p ~= n.pitch then moved.scale = (moved.scale or 0) + 1 end
      n.pitch = p
    end
    if ops.quantize ~= nil then
      n.s = quantize_time(n.s, ops.quantize, ops.strength or 1.0, ops.swing or 0.0)
      clamp_start(n)
    end
  end

  -- 和音（発音位置の差が 1/128 拍以内）はヒューマナイズの前の位置で決める。
  -- 揺らしたあとでは同時でなくなる
  local chords = {}
  if ops.strum ~= nil then
    local cur, cur_qn = nil, nil
    for _, n in ipairs(notes) do
      local qn = _R.TimeMap2_timeToQN(0, n.s)
      if cur ~= nil and math.abs(qn - cur_qn) <= 1.0 / 128.0 then
        cur[#cur + 1] = n
      else
        cur = { n }
        cur_qn = qn
        chords[#chords + 1] = cur
      end
    end
  end

  if ops.humanize ~= nil then
    local h = ops.humanize
    local rnd = seeded_rng(h.seed or 1)
    local count = 0
    for _, n in ipairs(notes) do
      local hit = false
      if h.timing ~= nil then
        local r = bounded_gauss(rnd, 1.0)
        local s = shift_time(n.s, h.timing, r)
        n.s = s
        clamp_start(n)
        timing = true
        hit = hit or r ~= 0
      end
      if h.velocity ~= nil then
        local v = math.floor(n.vel + bounded_gauss(rnd, h.velocity) + 0.5)
        if v < 1 then v = 1 elseif v > 127 then v = 127 end
        hit = hit or v ~= n.vel
        n.vel = v
      end
      if hit then count = count + 1 end
    end
    moved.humanize = count
  end

  if ops.strum ~= nil then
    local count = 0
    for k, chord in ipairs(chords) do
      if #chord > 1 then
        local dir = ops.strum.direction
        if dir == "alternate" then dir = (k % 2 == 1) and "down" or "up" end
        table.sort(chord, function(a, b)
          if a.pitch ~= b.pitch then
            if dir == "up" then return a.pitch > b.pitch end
            return a.pitch < b.pitch
          end
          return a.i < b.i
        end)
        for step, n in ipairs(chord) do
          if step > 1 then
            -- 終わりの位置を保つ（長さが縮む）。和音の終わりは揃えたまま
            local e = n.s + n.len
            n.s = shift_time(n.s, ops.strum, step - 1)
            n.len = e - n.s
            count = count + 1
          end
        end
        timing = true
      end
    end
    moved.strum = count
  end

  if ops.length_scale ~= nil then
    for _, n in ipairs(notes) do n.len = n.len * ops.length_scale end
  end

  if ops.velocity ~= nil then
    for _, n in ipairs(notes) do
      local v = ops.relative and (n.vel + ops.velocity) or ops.velocity
      if v < 1 then v = 1 elseif v > 127 then v = 127 end
      n.vel = v
    end
  elseif ops.velocity_ramp ~= nil and #notes > 0 then
    -- 時間順に始め → 終わり。位置（秒）に比例させる（音の数ではなく）
    local a, b = ops.velocity_ramp[1], ops.velocity_ramp[2]
    local t0, t1 = notes[1].s, notes[1].s
    for _, n in ipairs(notes) do
      if n.s < t0 then t0 = n.s end
      if n.s > t1 then t1 = n.s end
    end
    for _, n in ipairs(notes) do
      local f = (t1 > t0) and ((n.s - t0) / (t1 - t0)) or 0.0
      n.vel = math.floor(a + (b - a) * f + 0.5)
    end
  end

  for _, n in ipairs(notes) do
    local new_sp, new_ep = n.sp, n.ep
    if timing then
      new_sp = _R.MIDI_GetPPQPosFromProjTime(take, n.s)
      new_ep = _R.MIDI_GetPPQPosFromProjTime(take, n.s + n.len)
      if new_ep <= new_sp then new_ep = new_sp + 1 end
    end
    _R.MIDI_SetNote(take, n.i, nil, nil, new_sp, new_ep, nil, n.pitch, n.vel, true)
  end
  _R.MIDI_Sort(take)
  return #notes, moved
end

-- ------------------------------------------------------------------ アイテム
--
-- REAPER 7.62 実機で測った前提。推測ではない:
--   * PCM_Source_CreateFromFile は**存在しないファイルでも非 nil を返す**（長さ 0）。
--     .txt でもフォルダでも同じなので、成否はソースの有無では判定できない。
--     file_exists と「長さ > 0」の両方で見る。
--   * AddMediaItemToTrack の既定は **D_LENGTH 0 / B_LOOPSRC 1**。
--     長さを書かないと画面に出ず、LOOP を落とさないと中身が黙って繰り返す。
--   * Set*Info_Value は範囲外の値を**黙って受ける**（フェード 100 秒も playrate 0 も
--     そのまま保存された）。検査は Python 側で済ませてある。
--     ここでやるのは「フェードがアイテムより長い」ときのクランプだけ。
--   * SplitMediaItem はアイテムの外で **nil**。左は GUID を保ち、右に新しい GUID が付く。
--     分割点には 10ms のフェードが自動で付く。
--   * MoveMediaItemToTrack は GUID を変えない。
--   * SECTION ソースでも GetMediaSourceFileName は**元ファイルのパス**を返す。

local function item_kind(item, take)
  if take == nil then return "empty" end
  -- TakeIsMIDI(nil) は Lua エラーになるので、nil を先に見ること
  if _R.TakeIsMIDI(take) then return "midi" end
  return "audio"
end

local function take_source_info(take)
  if take == nil then return nil end
  local src = _R.GetMediaItemTake_Source(take)
  if src == nil then return nil end
  local len, is_qn = _R.GetMediaSourceLength(src)
  local typ = _R.GetMediaSourceType(src, "") or ""
  local path = _R.GetMediaSourceFileName(src, "") or ""
  return {
    typ = typ, path = path, length = len or 0.0, is_qn = is_qn == true,
    section = (typ == "SECTION"),
    -- 画面では赤くなるが、API では普通のアイテムと区別が付かない
    missing = (path ~= "" and not _R.file_exists(path)),
  }
end

-- オフラインの素材も長さ 0 に見える（背面の REAPER では普通）。
-- ファイルを開き直せば本当の長さが読める。同じファイルは 1 回だけ開く（54 個で 28ms。実測）。
local reopened_lengths = {}
local function reopened_length(path)
  if reopened_lengths[path] == nil then
    local src = _R.PCM_Source_CreateFromFile(path)
    reopened_lengths[path] = src ~= nil and _R.GetMediaSourceLength(src) or 0
    if src ~= nil then _R.PCM_Source_Destroy(src) end
  end
  return reopened_lengths[path]
end

local function path_name(p)
  return tostring(p):match("[^/\\]+$") or tostring(p)
end

local function path_dir(p)
  return tostring(p):match("^(.*)[/\\][^/\\]*$") or ""
end

-- take 名。空なら REAPER の画面表示と同じくファイル名を出す。
local function item_display_name(take, info)
  if take == nil then return "" end
  local _, nm = _R.GetSetMediaItemTakeInfo_String(take, "P_NAME", "", false)
  if nm ~= nil and nm ~= "" then return nm end
  if info ~= nil and info.path ~= "" then return path_name(info.path) end
  return ""
end

-- 返り値の 1 行。**常に出すのは「位置と正体」、あとは既定と違うときだけ**。
-- 20 個のキーを 200 アイテムに載せると JSON が破裂し、隠すと取っ手が見えなくなる。
local function item_row(tr, item, idx)
  local take = _R.GetActiveTake(item)
  local kind = item_kind(item, take)
  local info = (kind == "audio") and take_source_info(take) or nil
  local pos = item_pos(item)
  local len = _R.GetMediaItemInfo_Value(item, "D_LENGTH")
  local fade_in = _R.GetMediaItemInfo_Value(item, "D_FADEINLEN")
  local fade_out = _R.GetMediaItemInfo_Value(item, "D_FADEOUTLEN")

  local row = {
    guid = item_guid(item),
    track = track_name(tr),
    index = idx or track_item_index(tr, item),
    position = pos,
    position_mbt = time_to_mbt(pos),
    length = len,
    end_mbt = time_to_mbt(pos + len),
    kind = kind,
    name = item_display_name(take, info),
    volume_db = vol2db(_R.GetMediaItemInfo_Value(item, "D_VOL")),
    fade_in = fade_in,
    fade_out = fade_out,
  }

  if _R.GetMediaItemInfo_Value(item, "B_MUTE") > 0.5 then row.mute = true end
  if _R.GetMediaItemInfo_Value(item, "B_UISEL") > 0.5 then row.selected = true end
  local _, notes = _R.GetSetMediaItemInfo_String(item, "P_NOTES", "", false)
  if notes ~= nil and notes ~= "" then row.notes = notes end
  if _R.GetMediaItemInfo_Value(item, "B_LOOPSRC") > 0.5 then row.loop = true end
  local snap = _R.GetMediaItemInfo_Value(item, "D_SNAPOFFSET")
  if snap ~= 0 then row.snap_offset = snap end
  -- 形はフェードがあるときだけ意味を持つ（無いときに出しても読む側が困る）
  if fade_in > 0 then
    row.fade_in_shape = math.floor(_R.GetMediaItemInfo_Value(item, "C_FADEINSHAPE"))
  end
  if fade_out > 0 then
    row.fade_out_shape = math.floor(_R.GetMediaItemInfo_Value(item, "C_FADEOUTSHAPE"))
  end

  if take ~= nil then
    local offs = _R.GetMediaItemTakeInfo_Value(take, "D_STARTOFFS")
    if offs ~= 0 then row.offset = offs end
    local rate = _R.GetMediaItemTakeInfo_Value(take, "D_PLAYRATE")
    if rate ~= 1 then row.playrate = rate end
    local pitch = _R.GetMediaItemTakeInfo_Value(take, "D_PITCH")
    if pitch ~= 0 then row.pitch = pitch end
    if _R.GetMediaItemTakeInfo_Value(take, "B_PPITCH") < 0.5 then row.preserve_pitch = false end
    local fx_total = _R.TakeFX_GetCount(take)
    if fx_total > 0 then
      -- guid は set_fx(item=, fx=) にそのまま渡せる
      row.fx = arr({})
      for j = 0, fx_total - 1 do
        local _, nm = _R.TakeFX_GetFXName(take, j, "")
        local one = { index = j, name = nm, guid = _R.TakeFX_GetFXGUID(take, j) }
        if not _R.TakeFX_GetEnabled(take, j) then one.enabled = false end
        row.fx[#row.fx + 1] = one
      end
    end
    local takes = _R.GetMediaItemNumTakes(item)
    if takes > 1 then
      row.take_count = takes
      -- index は 0 始まりで edit_item(active_take=) にそのまま渡せる
      row.takes = arr({})
      for i = 0, takes - 1 do
        local tk = _R.GetMediaItemTake(item, i)
        local one = { index = i, name = item_display_name(tk, take_source_info(tk)) }
        if tk == nil then one.empty = true end
        if tk == take then one.active = true end
        row.takes[#row.takes + 1] = one
      end
    end
  end

  if kind == "midi" then
    row.note_count = note_count(take)
  elseif info ~= nil then
    row.source = info.path
    row.source_length = info.length
    if info.section then row.section = true end
    if info.missing then
      row.missing = true
    elseif info.length <= 0 then
      local real = info.path ~= "" and reopened_length(info.path) or 0
      if real <= 0 then row.missing = true
      -- 切り出し（section）の長さは、元のファイルからは分からない
      elseif info.section then row.source_length = nil
      else row.source_length = real end
    end
  end
  return row
end

local function track_items(tr)
  local out = {}
  for i = 0, _R.CountTrackMediaItems(tr) - 1 do
    out[#out + 1] = { tr = tr, item = _R.GetTrackMediaItem(tr, i), idx = i }
  end
  return out
end

-- プロジェクト全体。CountMediaItems から引くと index を取り直すのに
-- O(n^2) かかるので、トラックから辿る（103 個の走査で 0.15ms）。
local function all_items()
  local out = {}
  for i = 0, _R.CountTracks(0) - 1 do
    local tr = _R.GetTrack(0, i)
    for j = 0, _R.CountTrackMediaItems(tr) - 1 do
      out[#out + 1] = { tr = tr, item = _R.GetTrackMediaItem(tr, j), idx = j }
    end
  end
  return out
end

local function find_item_by_guid(guid)
  local want = tostring(guid):match("^%s*(.-)%s*$"):lower()
  for _, row in ipairs(all_items()) do
    if item_guid(row.item):lower() == want then return row end
  end
  return nil
end

local function selected_item_rows()
  local out = {}
  for i = 0, _R.CountSelectedMediaItems(0) - 1 do
    local item = _R.GetSelectedMediaItem(0, i)
    local tr = _R.GetMediaItemTrack(item)
    out[#out + 1] = { tr = tr, item = item, idx = track_item_index(tr, item) }
  end
  return out
end

local function item_index_error(tr, i)
  local n = _R.CountTrackMediaItems(tr)
  if n == 0 then
    error(string.format(
      "トラック '%s' にアイテムがありません（list_items で確認してください）",
      track_name(tr)), 0)
  end
  local labels = {}
  for k = 0, math.min(n, 8) - 1 do
    local it = _R.GetTrackMediaItem(tr, k)
    labels[#labels + 1] = string.format("%d:%s (%s〜%s)", k, item_guid(it),
      time_to_mbt(item_pos(it)), time_to_mbt(item_end(it)))
  end
  error(string.format("トラック '%s' のアイテム index %d は範囲外です (0..%d)。%s",
    track_name(tr), i, n - 1, table.concat(labels, " / ")), 0)
end

-- 対象の解決。guid はプロジェクト全体から、
-- index はトラックの中から、"selected" は REAPER の選択から引く。
-- **同じアイテムを 2 回拾わない**（relative の増減が二重に効いてしまう）。
local function resolve_items(track_spec, item_spec)
  local out, seen = {}, {}
  local function push(tr, item, idx)
    if item == nil or seen[item] then return end
    seen[item] = true
    out[#out + 1] = { tr = tr, item = item, idx = idx or track_item_index(tr, item) }
  end

  local tracks = nil
  if track_spec ~= nil then tracks = resolve_tracks(track_spec) end

  if item_spec == nil then
    if tracks == nil then
      error("track か item のどちらかを指定してください"
        .. '（トラック名 / guid("{...}") / index / "selected"）', 0)
    end
    for _, t in ipairs(tracks) do
      for _, row in ipairs(track_items(t.tr)) do push(row.tr, row.item, row.idx) end
    end
    return out
  end

  local specs = item_spec
  if type(item_spec) ~= "table" then specs = { item_spec } end

  for _, spec in ipairs(specs) do
    if spec == "selected" then
      local rows = selected_item_rows()
      if #rows == 0 then
        error("選択されているアイテムがありません。REAPER で選ぶか、"
          .. "item に guid を渡してください（list_items の guid がそのまま使えます）", 0)
      end
      for _, row in ipairs(rows) do
        local ok = (tracks == nil)
        if not ok then
          for _, t in ipairs(tracks) do if t.tr == row.tr then ok = true end end
        end
        if ok then push(row.tr, row.item, row.idx) end
      end
    elseif type(spec) == "number" then
      if tracks == nil then
        error(string.format(
          "アイテムを index（%d）で指すときは track も指定してください。"
          .. 'guid("{...}") ならトラック無しで指せます', spec), 0)
      end
      local i = math.floor(spec)
      for _, t in ipairs(tracks) do
        if i < 0 or i >= _R.CountTrackMediaItems(t.tr) then item_index_error(t.tr, i) end
        push(t.tr, _R.GetTrackMediaItem(t.tr, i), i)
      end
    elseif looks_like_guid(spec) then
      local row = find_item_by_guid(spec)
      if row == nil then
        error(string.format(
          "GUID %s のアイテムはプロジェクトにありません（消されたか、古い GUID です）。"
          .. "list_items で今あるアイテムを確認してください", tostring(spec)), 0)
      end
      push(row.tr, row.item, row.idx)
    else
      error(string.format(
        'アイテムは guid("{...}") / 0 始まりの index / "selected" で指定してください: %s',
        tostring(spec)), 0)
    end
  end
  return out
end

-- 絞り込み。範囲は read_midi と同じ「重なり」判定。
local function item_matches(row, opts)
  if opts.kind ~= nil and row.kind ~= opts.kind then return false end
  if opts.selected and row.selected ~= true then return false end
  if opts.from_t ~= nil then
    if row.position >= opts.to_t - 1e-9 then return false end
    if row.position + row.length <= opts.from_t + 1e-9 then return false end
  end
  if opts.name ~= nil then
    local q = tostring(opts.name):lower()
    local nm = tostring(row.name or ""):lower()
    local src = tostring(row.source or ""):lower()
    local notes = tostring(row.notes or ""):lower()
    if not (nm:find(q, 1, true) or src:find(q, 1, true) or notes:find(q, 1, true)) then
      return false
    end
  end
  return true
end

-- ------------------------------------------------------------ ファイルの解決

local function is_absolute_path(p)
  return p:match("^%a:[/\\]") ~= nil or p:match("^[/\\]") ~= nil
end

local function join_path(dir, name)
  local sep = dir:find("\\", 1, true) and "\\" or "/"
  local tail = dir:sub(-1)
  if tail == "/" or tail == "\\" then sep = "" end
  return dir .. sep .. name
end

-- 相対パスの基準。GetProjectPathEx は Media フォルダを返すので、その親も見る。
-- **これがファイルの解決を Lua 側でやる理由**（Python からは分からない）。
local function project_dirs()
  local out = {}
  local media = _R.GetProjectPathEx(0, "")
  if media ~= nil and media ~= "" then
    out[#out + 1] = media
    local parent = path_dir(media)
    if parent ~= "" and parent ~= media then out[#out + 1] = parent end
  end
  return out
end

-- **成功パスでは走査しない。** 外したときだけフォルダを舐める
-- （EnumerateFiles は 1 回 0.00006ms）。
local function folder_candidates(dir, want, limit)
  local names = {}
  local i = 0
  while i < 5000 do
    local f = _R.EnumerateFiles(dir, i)
    if f == nil then break end
    names[#names + 1] = f
    i = i + 1
  end
  local stem = path_name(want):lower():gsub("%.[^.]*$", "")
  local hits = {}
  if stem ~= "" then
    for _, f in ipairs(names) do
      if f:lower():find(stem, 1, true) then hits[#hits + 1] = f end
    end
  end
  if #hits == 0 then hits = names end
  local shown = {}
  for k = 1, math.min(#hits, limit) do shown[k] = hits[k] end
  return shown
end

local function media_not_found(path, tried)
  -- 候補は**最初に探した場所**（絶対パスならそのフォルダ、相対ならプロジェクトの Media）
  -- から出す。最後の要素は裸のファイル名でフォルダが空になり、候補が消える。
  local hits = folder_candidates(path_dir(tried[1]), path, 5)
  local where = table.concat(tried, " / ")
  if #hits == 0 then
    error(string.format("'%s' が見つかりません。探した場所: %s", tostring(path), where), 0)
  end
  error(string.format(
    "'%s' が見つかりません。探した場所: %s。そのフォルダには %s があります",
    tostring(path), where, table.concat(hits, " / ")), 0)
end

local function resolve_media_file(path)
  local p = tostring(path)
  if is_absolute_path(p) then
    if _R.file_exists(p) then return p end
    media_not_found(p, { p })
  end
  local tried = {}
  for _, dir in ipairs(project_dirs()) do
    local full = join_path(dir, p)
    tried[#tried + 1] = full
    if _R.file_exists(full) then return full end
  end
  if _R.file_exists(p) then return p end
  tried[#tried + 1] = p
  media_not_found(p, tried)
end

-- 長さ 0 は不在・非対応形式・空ファイル・フォルダ指定を**まとめて**塞ぐ。
local function open_source(path)
  local src = _R.PCM_Source_CreateFromFile(path)
  if src == nil then
    error(string.format("'%s' を読み込めませんでした", tostring(path)), 0)
  end
  local len, is_qn = _R.GetMediaSourceLength(src)
  if len == nil or len <= 0 then
    _R.PCM_Source_Destroy(src)
    error(string.format(
      "'%s' は REAPER が音として読めません（長さ 0）。"
      .. "wav / aiff / mp3 / flac / ogg / mid などの音声ファイルを指定してください",
      tostring(path)), 0)
  end
  return src, len, is_qn == true
end

-- .mid のソース長は **QN で返る**。秒に直すには置く位置のテンポが要る。
local function source_seconds(length, is_qn, pos)
  if not is_qn then return length end
  return _R.TimeMap2_QNToTime(0, _R.TimeMap2_timeToQN(0, pos) + length) - pos
end

local function new_audio_item(tr, src, pos, len)
  local item = _R.AddMediaItemToTrack(tr)
  local take = _R.AddTakeToMediaItem(item)
  _R.SetMediaItemTake_Source(take, src)
  _R.SetMediaItemInfo_Value(item, "D_POSITION", pos)
  -- **長さと LOOP は必ず自分で書く**（既定は 0 と 1）。
  -- 書かないと「見えないアイテム」か「返り値に出ない繰り返し」になる
  _R.SetMediaItemInfo_Value(item, "D_LENGTH", len)
  _R.SetMediaItemInfo_Value(item, "B_LOOPSRC", 0)
  return item, take
end

-- テイクの無いアイテム（メモやコード名を書いておく札）。LOOP の既定 1 は意味が無いが揃えて落とす
local function new_empty_item(tr, pos, len)
  local item = _R.AddMediaItemToTrack(tr)
  _R.SetMediaItemInfo_Value(item, "D_POSITION", pos)
  _R.SetMediaItemInfo_Value(item, "D_LENGTH", len)
  _R.SetMediaItemInfo_Value(item, "B_LOOPSRC", 0)
  return item
end

-- 「同じトラック・同じ位置・同じソース」は LLM が 2 回投げた事故しかありえない。
-- 完全に同じ音が重なって音量が 2 倍になるだけなので、耳でも気づきにくい。
local function same_source_at(tr, pos, path)
  local want = tostring(path):lower()
  for i = 0, _R.CountTrackMediaItems(tr) - 1 do
    local item = _R.GetTrackMediaItem(tr, i)
    if math.abs(item_pos(item) - pos) < 1e-6 then
      local take = _R.GetActiveTake(item)
      local info = (take ~= nil) and take_source_info(take) or nil
      if info ~= nil and info.path:lower() == want then return item end
    end
  end
  return nil
end

-- オーディオの重なりは正当（クロスフェード・レイヤー）なので止めない。
-- 黙ってもいないので、重なった相手を返り値に出す。
local function overlapping_guids(tr, s, e, skip)
  local out = {}
  for i = 0, _R.CountTrackMediaItems(tr) - 1 do
    local item = _R.GetTrackMediaItem(tr, i)
    if item ~= skip and item_pos(item) < e - 1e-9 and item_end(item) > s + 1e-9 then
      out[#out + 1] = item_guid(item)
    end
  end
  return out
end

-- ------------------------------------------------------------ 属性の適用

-- 適用順は固定する。**長さを決めてからフェードをクランプする**ため
-- （逆順だと「縮めたのにフェードだけ長い」が残る）。
local ITEM_ATTR_ORDER = {
  "name", "notes", "position", "length", "offset", "loop", "playrate", "pitch",
  "preserve_pitch", "gain", "mute", "selected", "snap_offset",
  "fade_in", "fade_out", "fade_in_shape", "fade_out_shape",
}

-- 後ろへ動かす長さは**移動先で測り直す**。テンポ変化があると
-- 「at から前に 1 小節」と「at から後ろに 1 小節」は同じ秒数にならない。
local function to_delta(spec, at)
  local amount = to_len(spec, at)
  if type(spec) == "table" and spec.neg then
    local from = at - amount
    if from < 0 then from = 0 end
    return -to_len(spec, from)
  end
  return amount
end

local function take_for(item, field)
  local take = _R.GetActiveTake(item)
  if take == nil then
    error(string.format(
      "アイテム %s にはテイクが無いので %s は設定できません（空アイテムです）",
      item_guid(item), field), 0)
  end
  return take
end

local function apply_item_attrs(item, attrs, relative)
  local changed, clamped = {}, {}
  for _, key in ipairs(ITEM_ATTR_ORDER) do
    local v = attrs[key]
    if v ~= nil then
      if key == "name" then
        _R.GetSetMediaItemTakeInfo_String(take_for(item, "name"), "P_NAME", v, true)

      elseif key == "notes" then
        -- アイテムのメモ。テイクではなくアイテムに付くので空アイテムにも書ける
        _R.GetSetMediaItemInfo_String(item, "P_NOTES", v, true)

      elseif key == "position" then
        local pos
        if relative then pos = item_pos(item) + to_delta(v, item_pos(item))
        else pos = to_time(v) end
        if pos < 0 then pos = 0 end
        _R.SetMediaItemInfo_Value(item, "D_POSITION", pos)

      elseif key == "length" then
        local pos = item_pos(item)
        local len
        if relative then len = _R.GetMediaItemInfo_Value(item, "D_LENGTH") + to_delta(v, pos)
        else len = to_len(v, pos) end
        if len <= 0 then
          error(string.format(
            "長さが %.3f 秒になってしまいます（0 より大きくしてください）。"
            .. "消したいなら delete=true を使ってください", len), 0)
        end
        _R.SetMediaItemInfo_Value(item, "D_LENGTH", len)

      elseif key == "offset" then
        _R.SetMediaItemTakeInfo_Value(take_for(item, "offset"), "D_STARTOFFS",
          to_len(v, item_pos(item)))

      elseif key == "loop" then
        _R.SetMediaItemInfo_Value(item, "B_LOOPSRC", v and 1 or 0)

      elseif key == "playrate" then
        _R.SetMediaItemTakeInfo_Value(take_for(item, "playrate"), "D_PLAYRATE", v)

      elseif key == "pitch" then
        _R.SetMediaItemTakeInfo_Value(take_for(item, "pitch"), "D_PITCH", v)

      elseif key == "preserve_pitch" then
        _R.SetMediaItemTakeInfo_Value(take_for(item, "preserve_pitch"), "B_PPITCH",
          v and 1 or 0)

      elseif key == "gain" then
        local db = v
        if relative then db = vol2db(_R.GetMediaItemInfo_Value(item, "D_VOL")) + v end
        _R.SetMediaItemInfo_Value(item, "D_VOL", db2vol(db))

      elseif key == "mute" then
        _R.SetMediaItemInfo_Value(item, "B_MUTE", v and 1 or 0)

      elseif key == "selected" then
        _R.SetMediaItemSelected(item, v)

      elseif key == "snap_offset" then
        _R.SetMediaItemInfo_Value(item, "D_SNAPOFFSET", to_len(v, item_pos(item)))

      elseif key == "fade_in" or key == "fade_out" then
        local want = to_len(v, item_pos(item))
        local len = _R.GetMediaItemInfo_Value(item, "D_LENGTH")
        local applied = want
        -- アイテムより長いフェードは**拒否せず丸める**。
        -- 「2 秒のアイテムに 3 秒のフェード」は誤りではなく「全部フェードに」なので、
        -- 丸めた事実だけ返り値で見せる。
        if applied > len then applied = len end
        _R.SetMediaItemInfo_Value(item,
          key == "fade_in" and "D_FADEINLEN" or "D_FADEOUTLEN", applied)
        if applied < want - 1e-9 then
          clamped[#clamped + 1] = { field = key, requested = want, value = applied }
        end

      elseif key == "fade_in_shape" then
        _R.SetMediaItemInfo_Value(item, "C_FADEINSHAPE", v)

      elseif key == "fade_out_shape" then
        _R.SetMediaItemInfo_Value(item, "C_FADEOUTSHAPE", v)
      end
      changed[#changed + 1] = key
    end
  end
  return changed, clamped
end

-- 分割。外を指すと SplitMediaItem は nil を返す（= 失敗が値で分かる）。
-- **1 つ外れても全体は失敗にしない**（「割れるものだけ割る」が DAW の普通）。
local function split_item(item, t)
  local pos, e = item_pos(item), item_end(item)
  if t <= pos + 1e-9 or t >= e - 1e-9 then
    return nil, string.format("%s はこのアイテム（%s〜%s）の中にありません",
      time_to_mbt(t), time_to_mbt(pos), time_to_mbt(e))
  end
  local right = _R.SplitMediaItem(item, t)
  if right == nil then
    return nil, string.format("%s では分割できませんでした（%s〜%s）",
      time_to_mbt(t), time_to_mbt(pos), time_to_mbt(e))
  end
  return right
end

-- -------------------------------------------------------------------- FX
--
-- REAPER 7.62 実機で測った前提。推測ではない:
--   * TrackFX_GetParam の「値」は**プラグインごと・パラメータごとに単位が違う**。
--     ReaEQ の周波数は 0〜1、ReaComp の Threshold は 0〜2 の**振幅**。
--     範囲外は黙ってクランプされる（80 を渡すと 24000Hz になる）。
--     **だから生の値を LLM に見せない・受け取らない。** 扱うのは表示値だけ。
--     内部の目盛りとしては使う（GetParam が返す [min, max] の中だけを動く）。
--   * **FormatParamValueNormalized は SetParamNormalized と目盛りが合わないことがある。**
--     ReaEQ の Gain / Global Gain と ReaXcomp は正規化値 ↔ 生値が非線形なのに、
--     FormatParamValueNormalized(x) は x を「生値の範囲内の線形位置」として表示する。
--     挿したての ReaEQ は正規化値 0.5（= 0 dB）を "6.0 dB" と表示し、
--     "+5dB" を探すと正規化値 0.4453 を選んで実際には -1.0 dB になる（実測）。
--     FormatParamValue(生値) と SetParam(生値) の組は ReaEQ / ReaXcomp / ReaComp /
--     ReaDelay / Pro-Q 3 / Waves C1 / JSFX で表示と実際が一致した。**だから生値の目盛りで
--     表示・探索・書き込みを揃える。** 単位も付く（"80.0 Hz"）。
--   * TrackFX_FormatParamValue は値の表示を**設定せずに**引ける（副作用なし）。
--     GetFormattedParamValue は単位を落とす（"100.0"）ので使わない。
--     単位が無いと LLM には意味が無い。
--   * 表示値は数値とは限らず（"-inf dB" / "normal" / ""）、単調とも限らない
--     （Waves C1 の Ratio は 0.50 → 4.58 → -5.00 で折り返す）。
--     読めない・単調でないものは**探索せずに止まる**。当てずっぽうで動かして
--     「成功したのに音が変わらない」を返すほうが害が大きい。
--   * ReaEQ のハイパス帯域は既定で無効。周波数を正しく設定しても**音は変わらない**。
--     SetNamedConfigParm("BANDENABLED4","1") は **false を返すのに効く**（嘘をつく）。
--     返り値が信用できる SetEQBandEnabled を使う。
--   * TrackFX_GetEQ(tr, true) は **ReaEQ を作ってしまう**。読み取りでは使わない。
--   * ident の記号名は Cockos 製と、REAPER が付け足す bypass / wet / delta だけ。
--     サードパーティは数字だけ（Waves "139:5327" / Ozone "686:686"）。

local FX_SEARCH_ITER = 30        -- 二分探索の反復回数。Ozone でも ~0.7ms
local FX_CANDIDATES = 20         -- エラーに載せる候補の最大数
local FX_PARAM_LIST_LIMIT = 64   -- これを超えたら一覧を返さない（候補検索に誘導する）
local FX_TIME_BUDGET = 3.0       -- 挿入の累計上限（秒）。Ozone は 1 個 1.3 秒かかる

local function fx_name(tr, j)
  local _, nm = _R.TrackFX_GetFXName(tr, j, "")
  return nm or ""
end

-- トラック・アイテムと同じ 38 文字の GUID。並べ替えでも改名でも変わらない。
local function fx_guid(tr, j)
  return _R.TrackFX_GetFXGUID(tr, j) or ""
end

-- サイドチェインを「聞いている」FX を探す。
--
-- REAPER 7.80 実機で、音を書き出して測った前提:
--   * ReaComp / ReaGate の入力ピンは 4 本で、既定でピン 3/4 がトラックの 3/4ch に割り当たる。
--     ReaXcomp は 2 本しか無い（サイドチェインを受けない）。
--   * 検出入力は "SignIn" という名前のパラメータ。表示値は 0〜1084 の数字だけで、
--     **プラグインの入力ピン**を指す: 0 = ピン 1/2（メイン）、2 = ピン 3/4（補助 L+R）、
--     1024 + n = ピン n+1 単独。メインだけを読むのは 0 / 1024 / 1025。
--   * 送り先の 5/6ch に送っても、ピンが 3/4 のままなら検出には届かない。
--     届くかどうかは**ピンの割り当て**で決まる。
--   * VST3 の Pro-Q 3 は入力ピン 8 本で、ピン 3/4 が既定で 3/4ch に割り当たる。
--     プラグインの中のスイッチ（帯域ごとの External Side Chain）は見えない。
local SIDECHAIN_MAIN_ONLY = { [0] = true, [1024] = true, [1025] = true }

local function pin_hits(tr, f, pin, chans)
  local lo, hi = _R.TrackFX_GetPinMappings(tr, f, 0, pin)
  for _, c in ipairs(chans) do
    local mask = (c < 32) and (lo or 0) or (hi or 0)
    if math.floor(mask / 2 ^ (c % 32)) % 2 == 1 then return true end
  end
  return false
end

local function sidechain_listeners(tr, chans)
  local out = arr({})
  for f = 0, _R.TrackFX_GetCount(tr) - 1 do
    local _, ins = _R.TrackFX_GetIOSize(tr, f)
    local hit = false
    -- ピン 1/2 はメインの入力。そこに届いても「サイドチェイン」ではなく普通の音
    for pin = 2, (ins or 0) - 1 do
      if pin_hits(tr, f, pin, chans) then hit = true break end
    end
    if hit then
      local detector = "pins"
      for p = 0, _R.TrackFX_GetNumParams(tr, f) - 1 do
        local _, pn = _R.TrackFX_GetParamName(tr, f, p, "")
        if pn == "SignIn" then
          local _, v = _R.TrackFX_GetFormattedParamValue(tr, f, p, "")
          detector = SIDECHAIN_MAIN_ONLY[tonumber(v) or 0] and "main" or "aux"
          break
        end
      end
      out[#out + 1] = { fx = fx_name(tr, f), index = f, detector = detector }
    end
  end
  return out
end

local function fx_chain_label(tr)
  local n = _R.TrackFX_GetCount(tr)
  if n == 0 then return "(なし)" end
  local parts = {}
  for j = 0, n - 1 do parts[#parts + 1] = string.format("%d:%s", j, fx_name(tr, j)) end
  return table.concat(parts, " / ")
end

local function fx_index_of_guid(tr, guid)
  local want = tostring(guid):match("^%s*(.-)%s*$"):lower()
  for j = 0, _R.TrackFX_GetCount(tr) - 1 do
    if fx_guid(tr, j):lower() == want then return j end
  end
  return -1
end

-- トラックと同じ作法。guid / index / 名前の完全一致 > 部分一致。
-- 同じ FX が 2 つあると名前では選べないので、逃げ道に guid を出す。
local function resolve_fx(tr, spec)
  local n = _R.TrackFX_GetCount(tr)
  if n == 0 then
    error(string.format("トラック '%s' に FX がありません。挿すなら add_fx を使ってください",
      track_name(tr)), 0)
  end

  if type(spec) == "number" then
    local i = math.floor(spec)
    if i < 0 or i >= n then
      error(string.format("トラック '%s' の FX index %d は範囲外です (0..%d)。現在の FX: %s",
        track_name(tr), i, n - 1, fx_chain_label(tr)), 0)
    end
    return { idx = i, guid = fx_guid(tr, i), name = fx_name(tr, i) }
  end

  if looks_like_guid(spec) then
    local j = fx_index_of_guid(tr, spec)
    if j < 0 then
      error(string.format(
        "GUID %s の FX はトラック '%s' にありません（消されたか、別のトラックのものです）。現在の FX: %s",
        tostring(spec), track_name(tr), fx_chain_label(tr)), 0)
    end
    return { idx = j, guid = fx_guid(tr, j), name = fx_name(tr, j) }
  end

  local q = tostring(spec):lower()
  local exact, partial = {}, {}
  for j = 0, n - 1 do
    local nm = fx_name(tr, j):lower()
    if nm == q then exact[#exact + 1] = j
    elseif nm ~= "" and nm:find(q, 1, true) then partial[#partial + 1] = j end
  end
  local hits = (#exact > 0) and exact or partial
  if #hits == 0 then
    error(string.format(
      "トラック '%s' に '%s' はありません。現在の FX: %s。挿すなら add_fx を使ってください",
      track_name(tr), tostring(spec), fx_chain_label(tr)), 0)
  end
  if #hits > 1 then
    local labels = {}
    for _, j in ipairs(hits) do
      labels[#labels + 1] = string.format("%d:%s %s", j, fx_name(tr, j), fx_guid(tr, j))
    end
    error(string.format(
      "'%s' がトラック '%s' の FX %d 個に一致します -> %s。"
      .. "同名なので名前では選べません。guid で指定してください",
      tostring(spec), track_name(tr), #hits, table.concat(labels, " / ")), 0)
  end
  local j = hits[1]
  return { idx = j, guid = fx_guid(tr, j), name = fx_name(tr, j) }
end

local function resolve_fxs(tr, spec)
  local list = (type(spec) == "table") and spec or { spec }
  if #list == 0 then error("fx が空です", 0) end
  local out, seen = {}, {}
  for _, one in ipairs(list) do
    local hit = resolve_fx(tr, one)
    if not seen[hit.guid] then
      seen[hit.guid] = true
      out[#out + 1] = hit
    end
  end
  return out
end

-- ------------------------------------------------------------ パラメータ

local function param_name(tr, j, p)
  local _, nm = _R.TrackFX_GetParamName(tr, j, p, "")
  return nm or ""
end

local function param_ident(tr, j, p)
  local ok, id = _R.TrackFX_GetParamIdent(tr, j, p, "")
  if not ok then return nil end
  return id
end

-- ident は "0:_Freq_Low_Shelf" のような "index:記号" 形式。
-- **記号部が数字だけならキーを作らない**（サードパーティはほぼこれ）。
-- 数字接頭辞は使わない。帯域が増えるだけでずれる。
local function param_key(ident)
  if type(ident) ~= "string" then return nil end
  local sym = ident:match("^%d+:(.*)$") or ident
  if sym == "" or sym:match("^%d+$") then return nil end
  sym = sym:lower():gsub("[^%w]+", "_")
  sym = sym:match("^_*(.-)_*$")
  if sym == "" then return nil end
  return sym
end

-- 生値の範囲。壊れている（min >= max）ときだけ nil を返し、正規化値の目盛りに落とす。
local function param_range(tr, j, p)
  local _, lo, hi = _R.TrackFX_GetParam(tr, j, p)
  if type(lo) == "number" and type(hi) == "number" and hi > lo then return lo, hi end
  return nil
end

-- t は 0.0〜1.0 の「生値の範囲内の位置」。現在値は t を省略して呼ぶ。
-- t を渡しても**現在値は動かない**。lo / hi は param_range の結果（省略すると引き直す）。
-- **FormatParamValueNormalized は使わない**（目盛りが SetParamNormalized とずれる。冒頭参照）。
local function param_display(tr, j, p, t, lo, hi)
  if lo == nil then lo, hi = param_range(tr, j, p) end
  local ok, s
  if lo == nil then
    local x = t
    if x == nil then x = _R.TrackFX_GetParamNormalized(tr, j, p) end
    ok, s = _R.TrackFX_FormatParamValueNormalized(tr, j, p, x, "")
  else
    local v
    if t == nil then v = _R.TrackFX_GetParam(tr, j, p) else v = lo + (hi - lo) * t end
    ok, s = _R.TrackFX_FormatParamValue(tr, j, p, v, "")
  end
  if ok and s ~= nil and s ~= "" then return s end
  -- Video Processor のつまみは表示値を返さない（REAPER 7.80 実測）。画面に出るのは生値なので、それを使う
  if lo ~= nil then
    local is, id = _R.TrackFX_GetNamedConfigParm(tr, j, "fx_ident")
    if is and id == "__builtin_video_processor" then
      return string.format("%.6g", t and (lo + (hi - lo) * t) or (_R.TrackFX_GetParam(tr, j, p)))
    end
  end
  return ""
end

-- param_display と**同じ目盛り**で書く。表示で探した位置をそのまま音にする。
local function param_write(tr, j, p, t, lo, hi)
  if lo == nil then
    _R.TrackFX_SetParamNormalized(tr, j, p, t)
  else
    _R.TrackFX_SetParam(tr, j, p, lo + (hi - lo) * t)
  end
end

-- 表示値の先頭にある数だけを読む。**単位は見ない**。
-- "-inf dB" / "inf :1" は無限大として読む（端の指定に使える）。
local function display_number(s)
  if type(s) ~= "string" then return nil end
  local t = s:match("^%s*(.-)%s*$")
  if t == "" then return nil end
  local sign, rest = t:match("^([+-]?)%s*(.*)$")
  if rest:lower():sub(1, 3) == "inf" then
    return (sign == "-") and -math.huge or math.huge
  end
  local num = t:match("^[+-]?%d+%.?%d*") or t:match("^[+-]?%.%d+")
  if num == nil then return nil end
  return tonumber(num)
end

local function shown(s)
  if s == nil or s == "" then return "(空)" end
  return s
end

-- 両端と中点の 3 点で「数として読めるか・単調か」を見る。
-- **全パラメータを事前に分類はしない。** Ozone の 690 個は 327ms かかる。
local function param_shape(tr, j, p)
  local rlo, rhi = param_range(tr, j, p)
  local d0 = param_display(tr, j, p, 0.0, rlo, rhi)
  local dm = param_display(tr, j, p, 0.5, rlo, rhi)
  local d1 = param_display(tr, j, p, 1.0, rlo, rhi)
  local v0, vm, v1 = display_number(d0), display_number(dm), display_number(d1)
  local shape = { d0 = d0, dm = dm, d1 = d1, lo = v0, hi = v1, rlo = rlo, rhi = rhi,
                  numeric = false, monotonic = false, inc = true }
  if v0 == nil or vm == nil or v1 == nil then return shape end
  shape.numeric = true
  if v0 <= vm and vm <= v1 and v0 < v1 then
    shape.monotonic, shape.inc = true, true
  elseif v0 >= vm and vm >= v1 and v0 > v1 then
    shape.monotonic, shape.inc = true, false
  end
  return shape
end

local function param_refuse(tr, j, p, shape, why)
  error(string.format(
    "'%s' は%sので値では指定できません（%s → %s → %s）。"
    .. "normalized=true で 0.0〜1.0 を渡してください",
    param_name(tr, j, p), why, shown(shape.d0), shown(shape.dm), shown(shape.d1)), 0)
end

-- 表示値を目標にした二分探索。目標が範囲の外なら nil を返す（呼び出し側で案内する）。
-- 許容誤差は持たない。表示桁数はプラグインごとに違い、調整点を増やすだけ無駄。
-- 返すのは param_display / param_write と同じ「生値の範囲内の位置」（0.0〜1.0）。
local function search_normalized(tr, j, p, shape, target)
  local lo, hi = shape.lo, shape.hi
  local vmin = (lo < hi) and lo or hi
  local vmax = (lo < hi) and hi or lo
  if target < vmin or target > vmax then return nil end
  if target == math.huge or target == -math.huge then
    if lo == target then return 0.0 end
    if hi == target then return 1.0 end
    return nil
  end

  local best_x, best_d = nil, nil
  local function consider(x, v)
    local d
    if v == target then d = 0.0
    elseif v == math.huge or v == -math.huge then d = math.huge
    else d = math.abs(v - target) end
    if best_d == nil or d < best_d then best_x, best_d = x, d end
  end
  consider(0.0, lo)
  consider(1.0, hi)

  local a, b = 0.0, 1.0
  for _ = 1, FX_SEARCH_ITER do
    local m = (a + b) * 0.5
    local v = display_number(param_display(tr, j, p, m, shape.rlo, shape.rhi))
    if v == nil then break end
    consider(m, v)
    if v == target then return m end
    if (v < target) == shape.inc then a = m else b = m end
  end
  return best_x
end

-- ------------------------------------------------------- ReaEQ の帯域
--
-- ReaEQ の帯域の有効/無効は**パラメータではない**（REAPER 専用 API 経由でしか触れない）。
-- Pro-Q 3 の "Band 1 Enabled" や Ozone の "EQ: ... Enable 1" は普通のパラメータなので、
-- ReaEQ でだけ「疑似パラメータ」を 1 つ生やして書き味を揃える。
--
-- TrackFX_GetEQParam は **パラメータ index → (bandtype, bandidx, paramtype)** を返し、
-- ReaEQ でなければ false を返す。帯域の識別はこれ 1 本でやる
-- （BANDTYPE の内部コードと SetEQBandEnabled の bandtype は別の番号体系なので、
--  自前で対応表を持つと必ずどこかで外す）。

local function fx_is_eq(tr, j)
  local ok = _R.TrackFX_GetEQParam(tr, j, 0)
  return ok and true or false
end

local function eq_pseudo_params(tr, j)
  local out = {}
  if not fx_is_eq(tr, j) then return out end
  for p = 0, _R.TrackFX_GetNumParams(tr, j) - 1 do
    local ok, bandtype, bandidx, paramtype = _R.TrackFX_GetEQParam(tr, j, p)
    -- paramtype 0 = 周波数。帯域ごとに 1 つだけ拾う。bandtype < 0 は Global Gain
    if ok and bandtype ~= nil and bandtype >= 0 and paramtype == 0 then
      local nm = param_name(tr, j, p)
      local base = param_key(param_ident(tr, j, p)) or string.format("band_%d", #out + 1)
      base = base:gsub("^freq_", "")
      out[#out + 1] = {
        pseudo = true,
        key = base .. "_enabled",
        name = (nm:match("^[Ff]req%s*[-:]%s*(.+)$") or nm) .. " Enabled",
        bandtype = bandtype,
        bandidx = bandidx,
      }
    end
  end
  return out
end

local function pseudo_display(tr, j, band)
  if _R.TrackFX_GetEQBandEnabled(tr, j, band.bandtype, band.bandidx) then return "Enabled" end
  return "Disabled"
end

-- ------------------------------------------------------ 発見と名前解決

local function param_row(tr, j, p)
  local row = { index = p, name = param_name(tr, j, p), value = param_display(tr, j, p) }
  local k = param_key(param_ident(tr, j, p))
  if k ~= nil then row.key = k end
  return row
end

local function param_label(tr, j, hit)
  if hit.pseudo then
    return string.format("%s (%s)", hit.key, pseudo_display(tr, j, hit))
  end
  return string.format("%d:%s (%s)", hit.index, hit.name,
    shown(param_display(tr, j, hit.index)))
end

-- 名前の部分一致検索は Ozone の 690 個でも 0.23ms。
-- 一覧を返せないプラグインでも、これがあれば LLM は自力でたどり着ける。
local function search_params(tr, j, q, limit)
  local out = {}
  local ql = tostring(q):lower()
  if ql == "" then return out end
  for p = 0, _R.TrackFX_GetNumParams(tr, j) - 1 do
    if #out >= limit then break end
    local nm = param_name(tr, j, p)
    local k = param_key(param_ident(tr, j, p))
    if nm:lower():find(ql, 1, true) or (k ~= nil and k:find(ql, 1, true)) then
      out[#out + 1] = { index = p, name = nm }
    end
  end
  return out
end

-- 外れたときに「次に何を送れば通るか」を返す。
-- 丸ごとでは当たらなくても語単位なら当たることが多いので、分解して探し直す。
-- MCP の params は JSON なので**キーは必ず文字列**。index は "9" で届き、ops/fx.py が数に直す。
-- エラーで index を案内するときは、その書き方をそのまま見せる。
local function index_hint(p)
  return string.format('index で指すならキーを数字の文字列にしてください（例 {"%d": 値}）', p)
end

local function param_not_found(tr, j, spec)
  local total = _R.TrackFX_GetNumParams(tr, j)
  local parts, seen, first = {}, {}, 0
  for word in tostring(spec):lower():gmatch("%w+") do
    if #word >= 2 and #parts < FX_CANDIDATES then
      for _, row in ipairs(search_params(tr, j, word, FX_CANDIDATES)) do
        if not seen[row.index] and #parts < FX_CANDIDATES then
          seen[row.index] = true
          if #parts == 0 then first = row.index end
          parts[#parts + 1] = string.format("%d:%s (%s)", row.index, row.name,
            shown(param_display(tr, j, row.index)))
        end
      end
    end
  end
  if #parts > 0 then
    error(string.format("'%s' は '%s' にありません（全 %d 個）。候補: %s。%s",
      tostring(spec), fx_name(tr, j), total, table.concat(parts, " / "), index_hint(first)), 0)
  end
  local n = (total < FX_CANDIDATES) and total or FX_CANDIDATES
  for p = 0, n - 1 do parts[#parts + 1] = string.format("%d:%s", p, param_name(tr, j, p)) end
  error(string.format(
    "'%s' は '%s' にありません（全 %d 個）。名前の一部で指定し直してください（%s）。先頭の %d 個: %s",
    tostring(spec), fx_name(tr, j), total, index_hint(0), n, table.concat(parts, " / ")), 0)
end

-- REAPER が全プラグインの末尾に付け足す 3 つ。
local APPENDED_KEYS = { bypass = true, wet = true, delta = true }

local function is_appended(total, p, key)
  return p >= total - 3 and key ~= nil and APPENDED_KEYS[key] == true
end

-- **主鍵は表示名。** ident 由来の key は記号名を持つプラグイン（Cockos 製と、
-- 全プラグイン共通の bypass / wet / delta）でだけ効く補助。
-- 表示名は日本語化されるので、key が無いと日本語環境で bypass を指せない。
--
-- プラグイン自身のパラメータが末尾 3 つと同名なら（ReaVerbate の 0:Wet と 9:Wet）、
-- **プラグイン側に当てる。** 名前で書いた人が指したいのはまずプラグインの Wet で、
-- REAPER 側は index で指せる。当てた行には REAPER 側の指し方を添える（annotate_shadowed）。
local function resolve_param(tr, j, spec)
  local total = _R.TrackFX_GetNumParams(tr, j)
  if type(spec) == "number" then
    local p = math.floor(spec)
    if p < 0 or p >= total then
      error(string.format("'%s' のパラメータ index %d は範囲外です (0..%d)",
        fx_name(tr, j), p, total - 1), 0)
    end
    return { index = p, name = param_name(tr, j, p), key = param_key(param_ident(tr, j, p)) }
  end

  local q = tostring(spec):lower()
  local function tiers() return { key_exact = {}, name_exact = {}, key_part = {}, name_part = {} } end
  local own, appended = tiers(), tiers()
  local function consider(entry, key, name)
    local t = entry.appended and appended or own
    local nl = name:lower()
    if key ~= nil and key == q then t.key_exact[#t.key_exact + 1] = entry
    elseif nl == q then t.name_exact[#t.name_exact + 1] = entry
    elseif key ~= nil and key:find(q, 1, true) then t.key_part[#t.key_part + 1] = entry
    elseif nl ~= "" and nl:find(q, 1, true) then t.name_part[#t.name_part + 1] = entry end
  end

  for _, band in ipairs(eq_pseudo_params(tr, j)) do consider(band, band.key, band.name) end
  for p = 0, total - 1 do
    local nm = param_name(tr, j, p)
    local k = param_key(param_ident(tr, j, p))
    consider({ index = p, name = nm, key = k, appended = is_appended(total, p, k) }, k, nm)
  end

  -- 完全一致 → 部分一致。同じ段の中ではプラグイン側 → REAPER 側、それぞれ key → 表示名。
  -- **key 一致だけで決めない。** サードパーティの Wet は key を持たないので、
  -- key を先に見ると REAPER 側の wet に落ちる。
  local hits, shadowed = {}, {}
  for _, level in ipairs({ { "key_exact", "name_exact" }, { "key_part", "name_part" } }) do
    for _, tier in ipairs(level) do
      if #hits == 0 then hits = own[tier] end
    end
    if #hits > 0 then
      for _, tier in ipairs(level) do
        for _, e in ipairs(appended[tier]) do shadowed[#shadowed + 1] = e end
      end
      break
    end
    for _, tier in ipairs(level) do
      if #hits == 0 then hits = appended[tier] end
    end
    if #hits > 0 then break end
  end
  if #hits == 0 then param_not_found(tr, j, spec) end
  if #hits > 1 then
    -- パラメータに GUID は無いので、逃げ道は index しかない（Pro-Q 3 に同名 130 組）
    local labels, example = {}, nil
    for i = 1, #hits do
      if example == nil and not hits[i].pseudo then example = hits[i].index end
      if i <= FX_CANDIDATES then labels[#labels + 1] = param_label(tr, j, hits[i]) end
    end
    error(string.format(
      "'%s' が %d 個のパラメータに一致します。index で指定してください%s: %s",
      tostring(spec), #hits,
      example and string.format('（キーは数字の文字列。例 {"%d": 値}）', example) or "",
      table.concat(labels, " / ")), 0)
  end
  local hit = hits[1]
  if #shadowed > 0 then hit.shadowed = shadowed end
  return hit
end

-- ------------------------------------------------------------ 値の設定

local function apply_pseudo(tr, j, band, spec)
  local want
  if spec.kind == "bool" then
    want = spec.value
  elseif spec.kind == "normalized" or spec.kind == "display" then
    want = spec.value >= 0.5
  elseif spec.kind == "text" then
    local q = spec.value:lower()
    if q == "enabled" or q == "on" or q == "true" then want = true
    elseif q == "disabled" or q == "off" or q == "false" then want = false end
  end
  if want == nil then
    error(string.format("'%s' には true / false（Enabled / Disabled）を指定してください: %s",
      band.key, tostring(spec.text)), 0)
  end
  _R.TrackFX_SetEQBandEnabled(tr, j, band.bandtype, band.bandidx, want)
  return { key = band.key, name = band.name, requested = spec.text,
           value = pseudo_display(tr, j, band) }
end

-- 値を「生値の範囲内の位置」にする。返り値は x, shape。
-- normalized のときだけ shape が nil で、x は正規化値そのもの。
-- shape を渡すと引き直さない（オートメーションは同じパラメータに何点も書く）。
local function param_position(tr, j, hit, spec, shape)
  local p = hit.index
  local x
  if spec.kind == "normalized" then
    return spec.value, nil
  else
    shape = shape or param_shape(tr, j, p)
    if spec.kind == "bool" then
      x = spec.value and 1.0 or 0.0
    elseif spec.kind == "text" then
      local q = spec.value:lower()
      if shape.d0:lower() == q then x = 0.0
      elseif shape.d1:lower() == q then x = 1.0
      else
        error(string.format(
          "'%s' に '%s' は設定できません。両端は %s / %s です。"
          .. "normalized=true で 0.0〜1.0 を渡すこともできます",
          hit.name, spec.value, shown(shape.d0), shown(shape.d1)), 0)
      end
    else
      if not shape.numeric then param_refuse(tr, j, p, shape, "表示値が数値として読めない") end
      if not shape.monotonic then param_refuse(tr, j, p, shape, "表示値が単調でない") end
      x = search_normalized(tr, j, p, shape, spec.value)
      if x == nil then
        error(string.format("'%s' に %s は設定できません。範囲は %s 〜 %s です",
          hit.name, tostring(spec.text), shown(shape.d0), shown(shape.d1)), 0)
      end
    end
  end
  return x, shape
end

local function apply_param(tr, j, hit, spec)
  if hit.pseudo then return apply_pseudo(tr, j, hit, spec) end

  local p = hit.index
  local x, shape = param_position(tr, j, hit, spec)

  -- normalized=true は正規化値そのもの。それ以外の x は表示と同じ生値の目盛りの位置
  if shape == nil then
    _R.TrackFX_SetParamNormalized(tr, j, p, x)
  else
    param_write(tr, j, p, x, shape.rlo, shape.rhi)
  end
  -- **書いた後に読み直す。** 段が 10 段しかないパラメータに 80 を要求すれば 75 になる。
  -- これはエラーにしない（プラグインが表現できないだけ）。要求と結果の両方を返す。
  local row = { index = p, name = hit.name, requested = spec.text,
                normalized = _R.TrackFX_GetParamNormalized(tr, j, p),
                value = param_display(tr, j, p) }
  if hit.key ~= nil then row.key = hit.key end
  return row
end

-- **勝手に有効化はしない。黙ってもいない**。
-- read_midi の outside_item と同じ作法で、見えていない事実だけを告げる。
local function annotate_effective(tr, j, row, hit)
  if hit.pseudo or row.index == nil then return row end
  if not fx_is_eq(tr, j) then return row end
  local ok, bandtype, bandidx = _R.TrackFX_GetEQParam(tr, j, row.index)
  if not ok or bandtype == nil or bandtype < 0 then return row end
  if _R.TrackFX_GetEQBandEnabled(tr, j, bandtype, bandidx) then return row end
  row.effective = false
  row.note = "この帯域は無効なので音に影響しません"
  for _, band in ipairs(eq_pseudo_params(tr, j)) do
    if band.bandtype == bandtype and band.bandidx == bandidx then
      row.note = string.format("%s が Disabled なので音に影響しません", band.key)
      break
    end
  end
  return row
end

-- 名前がプラグイン側に寄せられたとき、同名の REAPER 側の指し方を添える（resolve_param）。
-- 黙って片方に寄せると、REAPER 側を動かしたかった人が気づけない。
local function annotate_shadowed(tr, j, row, hit)
  if hit.shadowed == nil then return row end
  local parts = {}
  for _, e in ipairs(hit.shadowed) do
    parts[#parts + 1] = string.format('%s は {"%d": 値}', param_label(tr, j, e), e.index)
  end
  local text = "同名の REAPER 共通パラメータ " .. table.concat(parts, " / ") .. " で指せます"
  row.note = row.note and (row.note .. "。" .. text) or text
  return row
end

-- params は **配列**。dict にすると Lua で順序が失われ、
-- 「帯域を有効にしてから周波数を設定する」が逆になりうる。
local function set_params(tr, j, params)
  local rows = arr({})
  for _, entry in ipairs(params) do
    local hit = resolve_param(tr, j, entry.param)
    local row = annotate_effective(tr, j, apply_param(tr, j, hit, entry.value), hit)
    rows[#rows + 1] = annotate_shadowed(tr, j, row, hit)
  end
  return rows
end

-- 一覧は 64 個以下のときだけ返す。Pro-Q 3（520）や Ozone（690）を返しても
-- LLM は読めないし JSON も破裂する。
local function list_params(tr, j, limit)
  local total = _R.TrackFX_GetNumParams(tr, j)
  local pseudo = eq_pseudo_params(tr, j)
  if total + #pseudo > limit then return nil, total end
  local out = arr({})
  for p = 0, total - 1 do out[#out + 1] = param_row(tr, j, p) end
  -- 疑似パラメータも一覧に載せる。**載せないと発見できない。**
  for _, band in ipairs(pseudo) do
    out[#out + 1] = { key = band.key, name = band.name, value = pseudo_display(tr, j, band) }
  end
  return out, total
end

-- ------------------------------------------------------------ チェーン操作

local function fx_summary(tr, j)
  return {
    track   = track_name(tr),
    index   = j,
    name    = fx_name(tr, j),
    guid    = fx_guid(tr, j),
    enabled = _R.TrackFX_GetEnabled(tr, j),
    offline = _R.TrackFX_GetOffline(tr, j),
    is_instrument = _R.TrackFX_GetInstrument(tr) == j,
    param_count = _R.TrackFX_GetNumParams(tr, j),
  }
end

-- 同じ FX を 2 つ挿すのは止めない（2 段 EQ や直列コンプは正当）。
-- ただし 2 つ以上になったら名前では指せなくなるので、返り値でそう伝える。
local function duplicate_indexes(tr, j)
  local want = fx_name(tr, j):lower()
  local out = {}
  for k = 0, _R.TrackFX_GetCount(tr) - 1 do
    if k ~= j and fx_name(tr, k):lower() == want then out[#out + 1] = k end
  end
  return out
end

-- **成功パスでは一切走査しない。** EnumInstalledFX の初回は ~275ms かかるので、
-- このコストは失敗時にしか払わない。
local function installed_matching(q, limit)
  local out = {}
  local ql = tostring(q):lower()
  if ql == "" then return out end
  local i = 0
  while i < 20000 do
    local ok, nm = _R.EnumInstalledFX(i)
    if not ok then break end
    if nm ~= nil and nm:lower():find(ql, 1, true) then
      out[#out + 1] = nm
      if #out >= limit then break end
    end
    i = i + 1
  end
  return out
end

local function plugin_not_found(name)
  local q = tostring(name)
  local hits = installed_matching(q, 8)
  -- 綴り違い（"ReaEQQ"）は後ろを削りながら探すと当たる。走査は 798 件で 0.85ms
  while #hits == 0 and #q > 3 do
    q = q:sub(1, #q - 1)
    hits = installed_matching(q, 8)
  end
  if #hits == 0 then
    error(string.format("'%s' というプラグインは見つかりません", tostring(name)), 0)
  end
  error(string.format("'%s' というプラグインは見つかりません。候補: %s",
    tostring(name), table.concat(hits, " / ")), 0)
end

-- instantiate は -1 で「常に新規挿入（末尾）」、-1000-i で「index i に挿入」。
-- 0 や 1 を渡すと**探すだけで挿さらない**ので、読み取り経路でも使わない。
-- 未知の名前は例外ではなく -1 で、そのとき**何も挿さっていない**（実測）。
local function insert_fx(tr, name, at)
  local pos = -1
  if at ~= nil then pos = -1000 - at end
  -- これだけは大文字小文字を区別される（REAPER 7.80 実測）
  if name:lower() == "video processor" then name = "Video processor" end
  local t0 = _R.time_precise()
  local j = _R.TrackFX_AddByName(tr, name, false, pos)
  local ms = (_R.time_precise() - t0) * 1000.0
  if j == nil or j < 0 then plugin_not_found(name) end
  return j, ms
end

-- 楽器（VSTi）は末尾に入る。その並びでは前段の FX に信号が来ず、
-- **エフェクトが何もしていないのに誰も気づかない**。
local function move_instrument_to_top(tr, j)
  if j == 0 or _R.TrackFX_GetInstrument(tr) ~= j then return j, false end
  _R.TrackFX_CopyToTrack(tr, j, tr, 0, true)
  return 0, true
end

local function move_fx(tr, from, to)
  local n = _R.TrackFX_GetCount(tr)
  if to < 0 or to >= n then
    error(string.format("移動先 %d は範囲外です (0..%d)", to, n - 1), 0)
  end
  if to ~= from then _R.TrackFX_CopyToTrack(tr, from, tr, to, true) end
  return to
end

-- Pro-Q 3 と Ozone は REAPER から見えるプリセットが 0 件（自前の機構を持つ）。
-- 存在しないプリセットは false が返る。ここは素直なのでエラーにできる。
local function apply_preset(tr, j, preset)
  if _R.TrackFX_SetPreset(tr, j, preset) then return true end
  local _, count = _R.TrackFX_GetPresetIndex(tr, j)
  error(string.format(
    "'%s' にプリセット '%s' はありません（REAPER から見えるプリセットは %d 件）。"
    .. "プラグイン自身のプリセット機構しか持たない製品もあります",
    fx_name(tr, j), tostring(preset), count or 0), 0)
end

-- 挿した後の設定（preset / params）で失敗したら、挿した FX を消してから止める。
-- **エラー = 何も起きていない**を守る。guid は並べ替えでも変わらないので確実に消せる。
local function remove_inserted(refs)
  for i = #refs, 1, -1 do
    local j = fx_index_of_guid(refs[i].tr, refs[i].guid)
    if j >= 0 then _R.TrackFX_Delete(refs[i].tr, j) end
  end
end

-- ------------------------------------------------------------------ エンベロープ
--
-- 実測が前提:
--   * **生の値を入れてはいけない。** 音量は ScaleToEnvelopeMode(1, ...) が要る。
--     db2vol(-6) をそのまま入れると読み戻しは -150dB = 無音（音でしか気づけない）
--   * 名前は英語で引く。GetEnvelopeName はローカライズされた名前を返すのでキーにしない
--   * 無いエンベロープはアクションで作る。**選択トラックに効く**ので選択を退避する
--   * ステートチャンク経由の作成は採らない。GetTrackStateChunk は
--     ポイント 0 個のエンベロープを含めず、書き戻すと既存のものが消える

local ENV_KINDS = {
  volume = { name = "Volume", action = 40406 },
  pan    = { name = "Pan",    action = 40407 },
  mute   = { name = "Mute",   action = 40867 },
}

-- ACT（効いているか）/ VIS（見えているか）/ DEFSHAPE（既定の形）
local function env_flags(env)
  local _, chunk = _R.GetEnvelopeStateChunk(env, "", false)
  chunk = chunk or ""
  return tonumber(chunk:match("ACT (%d)")) or 1,
         tonumber(chunk:match("VIS (%d)")) or 1,
         tonumber(chunk:match("DEFSHAPE (%-?%d+)")) or 0
end

-- アクションは選択トラックに効く。呼ぶ前に選択を控え、必ず戻す。
local function with_only_selected(tr, cmd)
  local n = _R.CountTracks(0)
  local saved = {}
  for i = 0, n - 1 do
    local t = _R.GetTrack(0, i)
    saved[i] = _R.IsTrackSelected(t)
    _R.SetTrackSelected(t, false)
  end
  _R.SetTrackSelected(tr, true)
  local ok, err = pcall(function() _R.Main_OnCommand(cmd, 0) end)
  for i = 0, n - 1 do _R.SetTrackSelected(_R.GetTrack(0, i), saved[i]) end
  if not ok then error(err, 0) end
end

-- 無ければ作り、隠れていれば出す。返り値は env, created, shown。
local function resolve_envelope(tr, kind)
  local spec = ENV_KINDS[kind]
  if spec == nil then error("未知のエンベロープです: " .. tostring(kind), 0) end

  local env = _R.GetTrackEnvelopeByName(tr, spec.name)
  if env == nil then
    with_only_selected(tr, spec.action)
    env = _R.GetTrackEnvelopeByName(tr, spec.name)
    if env == nil then
      error(string.format("track '%s' に %s エンベロープを作れませんでした",
        track_name(tr), spec.name), 0)
    end
    return env, true, true
  end

  local _, vis = env_flags(env)
  if vis ~= 1 then
    -- 見えないまま書くと「画面に出ていないのに音が変わる」状態になる
    with_only_selected(tr, spec.action)
    return env, false, true
  end
  return env, false, false
end

-- 表示の単位（dB / -1..1 / true=ミュート）→ エンベロープの内部値。
local function env_value(env, kind, v)
  local raw
  if kind == "raw" then raw = v
  elseif kind == "volume" then raw = db2vol(v)
  -- **パンのエンベロープは D_PAN と符号が逆**（+1 = 左）。書き出して左右を測った
  -- （REAPER 7.80。トラックもセンドも同じ）。画面の表示（50%L）もこの向き。
  elseif kind == "pan" then raw = (v == 0) and 0.0 or -v
  elseif kind == "mute" then raw = (v == true) and 0.0 or 1.0
  else error("未知のエンベロープです: " .. tostring(kind), 0) end
  return _R.ScaleToEnvelopeMode(_R.GetEnvelopeScalingMode(env), raw)
end

-- 画面に出る文字列（"-6.0 dB" / "UNMUTE"）。**1 番目**の返り値が文字列（実測）。
local function env_display(env, value)
  local s = _R.Envelope_FormatValue(env, value)
  if type(s) ~= "string" then s = tostring(value) end
  return s
end

-- plan = { {time=秒, value=表示単位の値, shape=番号 or nil}, ... }
local function write_env_points(env, kind, plan, mode, from_t, to_t)
  if mode == "replace" then
    -- 端を含める。DeleteEnvelopePointRange は [from, to) を消す
    _R.DeleteEnvelopePointRange(env, from_t - 1e-9, to_t + 1e-9)
  end
  local _, _, defshape = env_flags(env)
  for _, p in ipairs(plan) do
    -- noSort = true。ソートはループの外で 1 回だけ
    _R.InsertEnvelopePoint(env, p.time, env_value(env, kind, p.value),
      p.shape or defshape, 0.0, false, true)
  end
  _R.Envelope_SortPoints(env)
end

-- ------------------------------------------------------------------ レンダリング
--
-- 実測が前提:
--   * RENDER_FILE は**ディレクトリ**。フルパスを入れると `.wav` という名前の
--     フォルダが作られ、中にプロジェクト名のファイルが書かれる（エラーは出ない）
--   * RENDER_TARGETS が展開後の絶対パスを**レンダせずに**返す。区切りは ';'
--   * 既存ファイルがあると**モーダルダイアログで REAPER ごと止まる**。
--     消すのは Python 側の仕事（Lua からは手遅れ）

-- 書き出す前に、オフラインの素材を戻す。返すのは、それでも鳴らない素材の名前。
--
-- REAPER の設定「非アクティブのときメディアをオフラインにする」（offlineinact）がオンだと、
-- ほかのアプリが前面にある間、素材は長さ 0・サンプルレート 0 になる。**そのまま書き出すと、
-- エラーも出ずに無音のファイルができる**（REAPER 7.80 実測）。MCP から使うときは普通この状態。
-- 40101 は利用者が自分でオフラインにした素材も戻し、API からは見分けられない。
-- 設定がオフなら自分でオフラインにしたものなので、触らずに名前だけ返す。
local function media_online()
  local function silent()
    local names, seen = arr({}), {}
    for i = 0, _R.CountMediaItems(0) - 1 do
      local item = _R.GetMediaItem(0, i)
      local take = _R.GetActiveTake(item)
      if take ~= nil and not _R.TakeIsMIDI(take)
        and _R.GetMediaItemInfo_Value(item, "B_MUTE") < 0.5
        and _R.GetMediaTrackInfo_Value(_R.GetMediaItemTrack(item), "B_MUTE") < 0.5 then
        local src = _R.GetMediaItemTake_Source(take)
        src = src ~= nil and (_R.GetMediaSourceParent(src) or src) or nil
        local path = src ~= nil and _R.GetMediaSourceFileName(src, "") or ""
        if path ~= "" and not seen[path] and (_R.GetMediaSourceLength(src) or 0) <= 0
          and _R.GetMediaSourceSampleRate(src) <= 0 then
          seen[path] = true
          names[#names + 1] = path_name(path)
        end
      end
    end
    return names
  end
  local names = silent()
  if #names == 0 then return names end
  local known, pref = false, nil
  if _R.get_config_var_string then known, pref = _R.get_config_var_string("offlineinact") end
  if known and pref == "0" then return names end
  _R.Main_OnCommand(40101, 0)  -- Item: Set all media online
  return silent()
end

local RENDER_STR_KEYS = { "RENDER_FILE", "RENDER_PATTERN" }
local RENDER_NUM_KEYS = { "RENDER_BOUNDSFLAG", "RENDER_STARTPOS", "RENDER_ENDPOS",
                          "RENDER_ADDTOPROJ", "RENDER_SETTINGS" }

-- レンダ設定はプロジェクトの状態で **undo では戻らない**。借りたら返す。
local function render_snapshot()
  local s, n = {}, {}
  for _, k in ipairs(RENDER_STR_KEYS) do
    s[k] = select(2, _R.GetSetProjectInfo_String(0, k, "", false)) or ""
  end
  for _, k in ipairs(RENDER_NUM_KEYS) do n[k] = _R.GetSetProjectInfo(0, k, 0, false) end
  return { s = s, n = n }
end

local function render_restore(snap)
  for _, k in ipairs(RENDER_STR_KEYS) do
    _R.GetSetProjectInfo_String(0, k, snap.s[k], true)
  end
  for _, k in ipairs(RENDER_NUM_KEYS) do _R.GetSetProjectInfo(0, k, snap.n[k], true) end
end

-- 相対パスの基準はプロジェクトのフォルダ（Media の親）。
local function render_dir(dir)
  if dir ~= "" and is_absolute_path(dir) then return dir end
  local dirs = project_dirs()
  local base = dirs[2] or dirs[1]
  if base == nil or base == "" then
    error("プロジェクトが保存されていないので相対パスを解決できません。"
      .. "output は絶対パスで指定してください", 0)
  end
  if dir == "" then return base end
  return join_path(base, dir)
end

-- spec.kind = "project" | "time_selection" | "span"
local function render_bounds(spec)
  local k = spec.kind
  if k == "project" then return { flag = 1 } end
  if k == "time_selection" then
    local s, e = _R.GetSet_LoopTimeRange(false, false, 0, 0, false)
    if (e - s) < 1e-9 then
      error("時間選択が空です（bounds=\"time_selection\"）。"
        .. "REAPER で範囲を選ぶか、bounds に [開始, 終了] を渡してください", 0)
    end
    return { flag = 2, start = s, stop = e }
  end
  if k == "span" then
    local s, e = to_span(spec.at, spec.to, nil)
    if (e - s) < 1e-9 then error("書き出す範囲の長さが 0 です", 0) end
    return { flag = 0, start = s, stop = e }
  end
  error("未知の bounds です: " .. tostring(k), 0)
end

local function render_apply(dir, name, bounds)
  _R.GetSetProjectInfo_String(0, "RENDER_FILE", dir, true)
  _R.GetSetProjectInfo_String(0, "RENDER_PATTERN", name, true)
  _R.GetSetProjectInfo(0, "RENDER_BOUNDSFLAG", bounds.flag, true)
  if bounds.flag == 0 then
    _R.GetSetProjectInfo(0, "RENDER_STARTPOS", bounds.start, true)
    _R.GetSetProjectInfo(0, "RENDER_ENDPOS", bounds.stop, true)
  end
  -- 1 のままだと書き出したファイルがプロジェクトに挿さる。「ファイルを書くだけ」に閉じる
  _R.GetSetProjectInfo(0, "RENDER_ADDTOPROJ", 0, true)
end

-- REAPER が「これから書く」と言っているパス。**これで照合しないと黙って別の場所に書かれる**。
local function render_targets()
  local ok, v = _R.GetSetProjectInfo_String(0, "RENDER_TARGETS", "", false)
  local out = {}
  if ok and v ~= nil and v ~= "" then
    for one in tostring(v):gmatch("[^;]+") do out[#out + 1] = one end
  end
  return arr(out)
end

-- ステム・リージョンごとの書き出し。REAPER 7.80 実測:
--   * RENDER_SETTINGS の &3 が書き出す元: 0 = マスター / 1 = マスター + 選択トラック /
--     **3 = 選択トラック（ステム）** / 2 = 何も書かない。&128 = 選択トラックをマスター経由で。
--     &8 = レンダマトリクス。3 と 128 を同時に立てると何も書かない
--   * ミュートしたトラックもステムの対象に入る
--   * 名前が重なると "Bass-001" "Bass-002" と番号が付く（$track を使わない固定名でも同じ）
--   * RENDER_BOUNDSFLAG = 3 で全リージョン。"$region" がリージョン名に展開される
--   * 一部のリージョンだけはレンダマトリクス（SetRegionRenderMatrix）。番号は
--     **表示上のリージョン番号**（EnumProjectMarkers3 の 6 番目）。マスターを入れれば
--     マスターのミックス、トラックを入れればそのトラック
--   * トラックの選択もマトリクスも undo に乗らない。**借りたら必ず返す**

-- 書き出す元を表すビット。ここ以外（マルチチャンネル・メタデータなど）は利用者の設定を残す
local RENDER_SOURCE_BITS = { 1, 2, 8, 32, 64, 128 }

local function render_settings_with(source)
  local v = math.floor(_R.GetSetProjectInfo(0, "RENDER_SETTINGS", 0, false))
  for _, b in ipairs(RENDER_SOURCE_BITS) do
    if math.floor(v / b) % 2 == 1 then v = v - b end
  end
  return v + source
end

local function project_regions()
  local out = arr({})
  local i = 0
  while true do
    local ok, isrgn, pos, rend, name, num = _R.EnumProjectMarkers3(0, i)
    if ok == nil or ok == 0 then break end
    if isrgn then
      out[#out + 1] = { number = num, name = name or "", start = pos, stop = rend }
    end
    i = i + 1
  end
  return out
end

local function region_matrix_snapshot(regions)
  local snap = {}
  for _, r in ipairs(regions) do
    local k = 0
    while true do
      local t = _R.EnumRegionRenderMatrix(0, r.number, k)
      if t == nil then break end
      snap[#snap + 1] = { number = r.number, track = t }
      k = k + 1
    end
  end
  return snap
end

local function region_matrix_set(entries, flag)
  for _, e in ipairs(entries) do _R.SetRegionRenderMatrix(0, e.number, e.track, flag) end
end

local function track_selection_snapshot()
  local s = {}
  for i = 0, _R.CountTracks(0) - 1 do
    local t = _R.GetTrack(0, i)
    s[#s + 1] = { t, _R.IsTrackSelected(t) and true or false }
  end
  return s
end

local function track_selection_restore(s)
  for _, e in ipairs(s) do _R.SetTrackSelected(e[1], e[2]) end
end

-- plan = { dir, pattern, bounds（render_bounds の形）, source（RENDER_SETTINGS の元のビット）,
--          guids = { ステムのトラック }, regions = { リージョン番号 }（matrix のとき）, matrix }
-- 返り値は render_multi_restore に渡す
local function render_multi_apply(plan)
  local snap = { render = render_snapshot(), sel = track_selection_snapshot() }
  local tracks = {}
  for _, g in ipairs(plan.guids or {}) do tracks[#tracks + 1] = resolve_track(g) end
  if plan.matrix then
    -- 利用者の割り当てを一旦外す（残っていると余計なファイルまで書かれる）
    snap.matrix = region_matrix_snapshot(project_regions())
    region_matrix_set(snap.matrix, -1)
    for _, num in ipairs(plan.regions or {}) do
      if #tracks > 0 then
        for _, t in ipairs(tracks) do _R.SetRegionRenderMatrix(0, num, t, 1) end
      else
        _R.SetRegionRenderMatrix(0, num, _R.GetMasterTrack(0), 1)
      end
    end
  end
  render_apply(plan.dir, plan.pattern, plan.bounds)
  _R.GetSetProjectInfo(0, "RENDER_SETTINGS", render_settings_with(plan.source), true)
  if #tracks > 0 and not plan.matrix then
    for i = 0, _R.CountTracks(0) - 1 do _R.SetTrackSelected(_R.GetTrack(0, i), false) end
    for _, t in ipairs(tracks) do _R.SetTrackSelected(t, true) end
  end
  return snap
end

local function render_multi_restore(snap)
  render_restore(snap.render)
  track_selection_restore(snap.sel)
  if snap.matrix then
    region_matrix_set(region_matrix_snapshot(project_regions()), -1)
    region_matrix_set(snap.matrix, 1)
  end
end

-- 書けたファイルを実際に開いて長さを見る（サイズからは分からない）。
local function rendered_info(path)
  local src = _R.PCM_Source_CreateFromFile(path)
  if src == nil then return nil end
  local len, is_qn = _R.GetMediaSourceLength(src)
  local info = { seconds = is_qn and 0.0 or len,
                 channels = _R.GetMediaSourceNumChannels(src),
                 samplerate = _R.GetMediaSourceSampleRate(src) }
  _R.PCM_Source_Destroy(src)
  return info
end

-- FX パラメータとセンドのエンベロープ。
--
-- REAPER 7.80 実機で測った前提:
--   * FX のエンベロープの値は **TrackFX_GetParam と同じ生値**（min〜max）。正規化値ではない。
--     ReaComp の Threshold は 0〜2、ReaEQ の Gain は 0〜1 だが正規化値とは目盛りがずれる
--     （正規化 0.5 = 生値 0.25）。正規化値を入れても**エラーにならず別の値になる**
--   * センドのエンベロープは P_ENV:<VOLENV などで取れ、**無くても空の実体が返る**
--     （ACT 0 / VIS 0 / ポイント 0 個）。ACTIVE を 1 にすると、今の値のポイントが 1 個できる
local ENVX = { SEND = { volume = "<VOLENV", pan = "<PANENV", mute = "<MUTEENV" } }

-- 正規化値 → 生値。目盛りの関係はプラグイン任せで式が無いので、入れて読んで戻す。
function ENVX.normalized_to_raw(tr, j, p, x)
  local before = _R.TrackFX_GetParamNormalized(tr, j, p)
  _R.TrackFX_SetParamNormalized(tr, j, p, x)
  local raw = _R.TrackFX_GetParam(tr, j, p)
  _R.TrackFX_SetParamNormalized(tr, j, p, before)
  return raw
end

-- **何も作らずに**対象と値を全部解く。複数トラックの途中で失敗して半端に書かないため。
function ENVX.plan_fx(tr, spec, points)
  local fx = resolve_fx(tr, spec.fx)
  local j = fx.idx
  local hit = resolve_param(tr, j, spec.param)
  if hit.pseudo then
    error(string.format("'%s' はオートメーションできません（REAPER のパラメータではありません）。"
      .. "この帯域の Gain などを書いてください", hit.key), 0)
  end
  local p = hit.index
  local shape, seen, out = nil, {}, {}
  for i, pt in ipairs(points) do
    local v = pt.value
    local key = v.kind .. ":" .. tostring(v.text)
    local raw = seen[key]
    if raw == nil then
      if v.kind == "normalized" then
        raw = ENVX.normalized_to_raw(tr, j, p, v.value)
      else
        shape = shape or param_shape(tr, j, p)
        local x = param_position(tr, j, hit, v, shape)
        if shape.rlo == nil then raw = ENVX.normalized_to_raw(tr, j, p, x)
        else raw = shape.rlo + (shape.rhi - shape.rlo) * x end
      end
      seen[key] = raw
    end
    -- on/off は途中の値が無いので、形の指定が無ければ段にする
    out[i] = { time = pt.time, value = raw,
               shape = pt.shape or (v.kind == "bool" and 1 or nil) }
  end
  local row = annotate_effective(tr, j, { index = p, name = hit.name }, hit)
  annotate_shadowed(tr, j, row, hit)
  return { points = out, kind = "raw", label = fx.name .. " / " .. hit.name,
           extra = { fx = fx.name, fx_guid = fx.guid, param = hit.name, param_index = p,
                     effective = row.effective, note = row.note },
           open = function()
             local env = _R.GetFXEnvelope(tr, j, p, false)
             if env ~= nil then return env, false end
             env = _R.GetFXEnvelope(tr, j, p, true)
             if env == nil then
               error(string.format("'%s' の '%s' のエンベロープを作れませんでした",
                 fx.name, hit.name), 0)
             end
             return env, true
           end }
end

function ENVX.plan_send(tr, spec, points)
  local dst = resolve_track(spec.send)
  local i = find_send(tr, dst)
  if i == nil then
    error(string.format("トラック '%s' から '%s' へのセンドがありません。route で張ってください",
      track_name(tr), track_name(dst)), 0)
  end
  return { points = points, kind = spec.param,
           label = "Send " .. track_name(dst) .. " / " .. spec.param,
           extra = { send = track_name(dst), param = spec.param },
           open = function()
             local env = _R.GetTrackSendInfo_Value(tr, 0, i, "P_ENV:" .. ENVX.SEND[spec.param])
             if type(env) ~= "userdata" and type(env) ~= "table" then
               error("センドのエンベロープを取れませんでした", 0)
             end
             if _R.CountEnvelopePoints(env) == 0 then
               _R.GetSetEnvelopeInfo_String(env, "ACTIVE", "1", true)
               return env, true
             end
             return env, false
           end }
end

-- 隠れたまま書くと「画面に出ていないのに音が変わる」ので、必ず出す（トラックと同じ）
function ENVX.show(env)
  local _, vis = env_flags(env)
  if vis == 1 then return false end
  _R.GetSetEnvelopeInfo_String(env, "VISIBLE", "1", true)
  return true
end

-- 書いた範囲のポイントを表示値で返す。**入れた値ではなく、入った値**。
local function env_point_rows(env, from_t, to_t, limit)
  local rows = {}
  for i = 0, _R.CountEnvelopePoints(env) - 1 do
    local ok, tm, val, shape = _R.GetEnvelopePoint(env, i)
    if ok and tm >= from_t - 1e-9 and tm <= to_t + 1e-9 then
      rows[#rows + 1] = { at = time_to_mbt(tm), time = tm,
                          value = env_display(env, val), shape = shape }
      if #rows >= limit then break end
    end
  end
  return arr(rows)
end
"""


BODY_MARKER = "-- ---- body ----"
BODY_END = "-- ---- end ----"


def build_chunk(body: str) -> str:
    """prelude + 本体を 1 つの Lua チャンクにまとめる。

    本体は関数で包む。Lua の local は **1 関数 200 個まで**で、prelude だけで 170 個を超える。
    同じ関数に並べると、prelude にヘルパを足したときに、変数の多いツールだけが
    コンパイルエラーになる（足した場所と壊れる場所が違うので気づきにくい）。
    """
    return (
        f"{PRELUDE}\nreturn (function()\n{BODY_MARKER}\n{body.strip()}\n"
        f"{BODY_END}\nend)()\n"
    )
