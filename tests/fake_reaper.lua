--[[
  テスト用の REAPER API モック。

  bridge.lua と、Python が生成する Lua チャンクを REAPER なしで実行するための最小実装。
  完璧な再現は狙わず、「Lua の構文エラーとロジックのバグを捕まえる」ことだけを目的とする。

  Python 側から次の 2 つを事前に注入しておくこと:
    __FAKE_RESOURCE_PATH  文字列。GetResourcePath() の戻り値（実在する一時ディレクトリ）
    __FAKE_ENUMERATE      function(dir, index) -> filename | nil
]]

local M = {}

-- ------------------------------------------------------------------ 状態

M.state = {
  tracks = {},
  -- テンポ／拍子の区間。measure は 0 始まり。bpm は QN 基準（実機もそう）。
  tempo_map = { { measure = 0, bpm = 120.0, num = 4, den = 4 } },
  markers = {},
  cursor = 0.0,
  play_state = 0,
  play_position = 0.0,
  time_selection = { 0.0, 0.0 },
  repeat_on = false,
  project_name = "Test Project.RPP",
  project_path = "C:/projects/Test Project.RPP",
  -- add_item が解決する「メディアファイル」。実在しないものを渡したときの
  -- **不親切さ**（非 nil のソースが長さ 0 で返る）を再現するために仮想化する。
  project_media = "C:/projects/Test Project/Media",
  files = {},
  -- CalculateNormalization の呼び出し履歴（mode・範囲の検証に使う）
  normalizations = {},
  dirty = false,
  undo_blocks = {}, -- { desc = ... } の履歴。undo が正しく閉じられたかの検証に使う
  items_dirtied = 0, -- 今の undo ブロック内で MarkTrackItemsDirty が呼ばれた回数
  open_undo = 0,
  ext_state = {},
  console = {},
  -- FX の挿入は実機で 2ms〜1.3 秒かかる。time_precise に足して擬似的に再現する
  -- （add_fx の「累計 3 秒で打ち切る」は、時計が進まないとテストできない）。
  clock_offset = 0.0,
}

-- 本物の GUID は {8-4-4-4-12} の大文字 16 進。桁も括弧も本物に合わせる
-- （形で判別して名前と区別するコードがあるので、雑な形にすると素通りする）。
local guid_seq = 0
local function next_guid()
  guid_seq = guid_seq + 1
  return string.format("{%08X-%04X-4%03X-A%03X-%012X}",
    guid_seq * 2654435761 % 0x100000000, guid_seq, guid_seq, guid_seq, guid_seq)
end

function M.add_track(name, opts)
  opts = opts or {}
  local t = {
    name = name,
    guid = next_guid(),
    D_VOL = opts.vol or 1.0,
    D_PAN = opts.pan or 0.0,
    B_MUTE = opts.mute and 1 or 0,
    I_SOLO = opts.solo or 0,
    I_RECARM = opts.armed or 0,
    I_FOLDERDEPTH = opts.depth or 0,
    I_NCHAN = opts.nchan or 2,
    I_CUSTOMCOLOR = opts.color or 0,
    selected = opts.selected or false,
    items = {},
    fx = opts.fx or {},
    sends = {},
  }
  M.state.tracks[#M.state.tracks + 1] = t
  return t
end

function M.reset()
  M.state.tracks = {}
  M.state.markers = {}
  M.state.undo_blocks = {}
  M.state.open_undo = 0
  M.state.console = {}
  M.state.tempo_map = { { measure = 0, bpm = 120.0, num = 4, den = 4 } }
  M.state.time_selection = { 0.0, 0.0 }
  M.state.repeat_on = false
  M.state.play_state = 0
  M.state.cursor = 0.0
  M.state.clock_offset = 0.0
  M.state.files = {}
  M.state.normalizations = {}
end

-- 可変テンポ／変拍子のプロジェクトを作る。
-- 固定テンポだけで検証すると「1 小節 = 2 秒」を暗黙に仮定したコードが通ってしまう。
function M.set_tempo_map(segments)
  local out = {}
  for i = 1, #segments do
    local s = segments[i]
    out[i] = { measure = s.measure or 0, bpm = s.bpm or 120.0,
               num = s.num or 4, den = s.den or 4 }
  end
  M.state.tempo_map = out
end

-- ------------------------------------------------------------------ api

local reaper = {}
M.reaper = reaper

reaper.__mcp_test = true

function reaper.GetResourcePath() return __FAKE_RESOURCE_PATH end
function reaper.GetOS() return "Win64" end
function reaper.GetAppVersion() return "7.22/win64" end
function reaper.time_precise() return os.clock() + M.state.clock_offset end
function reaper.ShowConsoleMsg(msg)
  M.state.console[#M.state.console + 1] = msg
end

function reaper.RecursiveCreateDirectory(_, _) return 1 end

-- 本物の EnumerateFiles はディレクトリ一覧をキャッシュし、
-- fileindex = -1 を渡したときだけ再読み込みする。
-- ここを忠実に真似ないと「新しいファイルに気づけない」バグを取り逃がす。
local enum_cache = {}

function reaper.EnumerateFiles(dir, index)
  if index == -1 then
    enum_cache[dir] = nil
    return nil
  end
  if not enum_cache[dir] then
    local names, i = {}, 0
    while true do
      local f = __FAKE_ENUMERATE(dir, i)
      if not f then break end
      names[#names + 1] = f
      i = i + 1
    end
    -- 仮想メディアファイル（M.add_media_file）も同じフォルダとして見えるようにする。
    -- **エラー時の候補出しはここを舐める**ので、見えないとメッセージが空になる。
    local want = tostring(dir):gsub("\\", "/"):gsub("/+$", ""):lower()
    for _, f in pairs(M.state.files) do
      local full = f.path:gsub("\\", "/")
      local d, base = full:match("^(.*)/([^/]+)$")
      if d ~= nil and d:lower() == want then names[#names + 1] = base end
    end
    table.sort(names)
    enum_cache[dir] = names
  end
  return enum_cache[dir][index + 1]
end

function reaper.GetExtState(section, key)
  return (M.state.ext_state[section] or {})[key] or ""
end
function reaper.SetExtState(section, key, value)
  M.state.ext_state[section] = M.state.ext_state[section] or {}
  M.state.ext_state[section][key] = value
end
function reaper.DeleteExtState(section, key)
  if M.state.ext_state[section] then M.state.ext_state[section][key] = nil end
end

function reaper.get_action_context() return false, "", 0, 0 end
function reaper.SetToggleCommandState() end
function reaper.RefreshToolbar2() end
function reaper.atexit() end
function reaper.defer() end

-- undo -------------------------------------------------------------------

function reaper.Undo_BeginBlock()
  M.state.open_undo = M.state.open_undo + 1
  M.state.items_dirtied = 0
end

function reaper.Undo_EndBlock(desc, flags)
  M.state.open_undo = M.state.open_undo - 1
  M.state.undo_blocks[#M.state.undo_blocks + 1] = {
    desc = desc, flags = flags, items_dirtied = M.state.items_dirtied or 0,
  }
end

-- 実機ではこれを呼ばないと、**アイテムや MIDI の変更が undo 履歴に積まれない**。
-- flags を -1 にしても UpdateItemInProject を呼んでも駄目だった（実測）。
-- fake でここを素通りさせると「Ctrl+Z で戻せない MIDI」を取り逃がすので、
-- 呼ばれた回数を undo ブロックに記録してテストから見えるようにする。
function reaper.MarkTrackItemsDirty(_tr, _item)
  M.state.items_dirtied = (M.state.items_dirtied or 0) + 1
end

function reaper.MarkProjectDirty() M.state.dirty = true end

-- project ----------------------------------------------------------------

function reaper.CountTracks() return #M.state.tracks end
function reaper.GetTrack(_, i) return M.state.tracks[i + 1] end
function reaper.GetCursorPosition() return M.state.cursor end
function reaper.GetPlayState() return M.state.play_state end
function reaper.GetPlayPosition() return M.state.play_position end
-- タブ。state.tabs（{ name, path, dirty } の配列）を入れたときだけ複数になる。
-- 実機と同じく、-1 は前面のタブ、範囲外は nil。
local function tab_of(proj)
  return type(proj) == "table" and proj or nil
end
function reaper.GetProjectName(proj)
  local t = tab_of(proj)
  if t then return t.name end
  return M.state.project_name
end
function reaper.IsProjectDirty(proj)
  local t = tab_of(proj)
  if t then return t.dirty and 1 or 0 end
  return M.state.dirty and 1 or 0
end
function reaper.EnumProjects(idx)
  local tabs = M.state.tabs
  if tabs then
    local t = tabs[(idx == nil or idx == -1) and M.state.active_tab or idx + 1]
    if t then return t, t.path end
    return nil, ""
  end
  if idx and idx > 0 then return nil, "" end
  return 0, M.state.project_path
end
function reaper.SelectProjectInstance(proj)
  for i, t in ipairs(M.state.tabs or {}) do
    if t == proj then M.state.active_tab = i end
  end
end

-- ---------------------------------------------------- テンポマップ / 時間
--
-- 実機（REAPER 7.62）で測った挙動をそのまま真似る。
-- ここを「親切に」作ると、単位の取り違えを取り逃がす（EnumerateFiles と同じ罠）。

local DEFAULT_SEG = { measure = 0, bpm = 120.0, num = 4, den = 4 }

local function seg_at_measure(m)
  -- マーカーが 0 件でも実機は 120/4/4 で時間を解く（2026-09-15 実測）。
  local cur = { measure = 0, bpm = DEFAULT_SEG.bpm, num = DEFAULT_SEG.num, den = DEFAULT_SEG.den }
  for _, s in ipairs(M.state.tempo_map) do
    if s.measure <= m then
      cur.bpm = s.bpm
      if (s.num or 0) ~= 0 and (s.den or 0) ~= 0 then
        cur.num = s.num
        cur.den = s.den
      end
      cur.measure = s.measure
    end
  end
  return cur
end

local function measure_qn(m)
  local s = seg_at_measure(m)
  return s.num * (4.0 / s.den)
end

local function measure_start_qn(m)
  local qn = 0.0
  for i = 0, m - 1 do qn = qn + measure_qn(i) end
  return qn
end

local function qn_to_time(qn)
  local t, acc, m = 0.0, 0.0, 0
  while m < 100000 do
    local s = seg_at_measure(m)
    local len = measure_qn(m)
    if acc + len > qn then return t + (qn - acc) * (60.0 / s.bpm) end
    t = t + len * (60.0 / s.bpm)
    acc = acc + len
    m = m + 1
  end
  error("fake: qn_to_time が収束しない")
end

local function time_to_qn(t)
  local acc_t, acc_qn, m = 0.0, 0.0, 0
  while m < 100000 do
    local s = seg_at_measure(m)
    local len = measure_qn(m)
    local dur = len * (60.0 / s.bpm)
    if acc_t + dur > t then return acc_qn + (t - acc_t) / (60.0 / s.bpm) end
    acc_t = acc_t + dur
    acc_qn = acc_qn + len
    m = m + 1
  end
  error("fake: time_to_qn が収束しない")
end

local function measure_at_qn(qn)
  local acc, m = 0.0, 0
  while m < 100000 do
    local len = measure_qn(m)
    if acc + len > qn + 1e-9 then return m, acc end
    acc = acc + len
    m = m + 1
  end
  error("fake: measure_at_qn が収束しない")
end

function reaper.Master_GetTempo()
  local _, _, bpm = reaper.TimeMap_GetTimeSigAtTime(0, M.state.cursor)
  return bpm
end

function reaper.CountTempoTimeSigMarkers()
  return #M.state.tempo_map
end

function reaper.GetTempoTimeSigMarker(_, ptidx)
  local s = M.state.tempo_map[ptidx + 1]
  if not s then return false end
  local timepos = qn_to_time(measure_start_qn(s.measure))
  return true, timepos, s.measure, 0.0, s.bpm, s.num or 0, s.den or 0, s.linear and true or false
end

function reaper.FindTempoTimeSigMarker(_, t)
  local idx = -1
  for i, s in ipairs(M.state.tempo_map) do
    local tp = qn_to_time(measure_start_qn(s.measure))
    if tp <= (t or 0) + 1e-9 then idx = i - 1 end
  end
  return idx
end

function reaper.DeleteTempoTimeSigMarker(_, ptidx)
  if not M.state.tempo_map[ptidx + 1] then return false end
  table.remove(M.state.tempo_map, ptidx + 1)
  return true
end

function reaper.SetCurrentBPM(_, bpm, _)
  if #M.state.tempo_map == 0 then
    M.state.tempo_map[1] = { measure = 0, bpm = bpm, num = 4, den = 4 }
  else
    M.state.tempo_map[1].bpm = bpm
  end
end

-- ptidx=-1 で挿入。timepos>=0 なら秒、measurepos>=0 なら小節（0 始まり）。
-- timesig 0,0 は「拍子は変えない」。同じ小節に既にあれば上書き（実機の二重挿入は
-- 測りきれなかったので、ops 側は先に find して更新する）。
function reaper.SetTempoTimeSigMarker(_, ptidx, timepos, measurepos, beatpos, bpm, num, den, linear)
  local t
  if type(timepos) == "number" and timepos >= 0 then
    t = timepos
  elseif type(measurepos) == "number" and measurepos >= 0 then
    t = reaper.TimeMap2_beatsToTime(0, beatpos or 0, measurepos)
  else
    return false
  end
  local qn = time_to_qn(t)
  local m = measure_at_qn(qn)
  local rec = {
    measure = m, bpm = bpm,
    num = num or 0, den = den or 0,
    linear = linear and true or false,
  }
  local function put(idx)
    M.state.tempo_map[idx] = rec
    table.sort(M.state.tempo_map, function(a, b) return a.measure < b.measure end)
    return true
  end
  if ptidx == -1 then
    for i, s in ipairs(M.state.tempo_map) do
      if s.measure == m then return put(i) end
    end
    M.state.tempo_map[#M.state.tempo_map + 1] = rec
    table.sort(M.state.tempo_map, function(a, b) return a.measure < b.measure end)
    return true
  end
  if not M.state.tempo_map[ptidx + 1] then return false end
  return put(ptidx + 1)
end

-- **measuresIn を渡すと beats は拍子の分母の単位、渡さないと QN。**
-- 同じ引数名で単位が変わる。実機がそうなっている（6/8 で 1 拍 = 8 分音符を実測）。
function reaper.TimeMap2_beatsToTime(_, beats, measures)
  if measures == nil then return qn_to_time(beats) end
  local s = seg_at_measure(measures)
  return qn_to_time(measure_start_qn(measures) + beats * (4.0 / s.den))
end

function reaper.TimeMap2_timeToBeats(_, t)
  local qn = time_to_qn(t)
  local m, start_qn = measure_at_qn(qn)
  local s = seg_at_measure(m)
  local beats_in = (qn - start_qn) / (4.0 / s.den)
  -- 本物は小節線上でも厳密に 0 を返さない（実測 1e-11）。
  -- `== 0` で境界を判定するコードをここで落とす。
  if beats_in < 1e-9 then beats_in = 1e-11 end
  return beats_in, m, s.num, qn, s.den
end

function reaper.TimeMap2_QNToTime(_, qn) return qn_to_time(qn) end
function reaper.TimeMap2_timeToQN(_, t) return time_to_qn(t) end

function reaper.TimeMap_GetTimeSigAtTime(_, t)
  local m = measure_at_qn(time_to_qn(t or 0.0))
  local s = seg_at_measure(m)
  return s.num, s.den, s.bpm
end

-- ------------------------------------------------------------ transport

function reaper.SetEditCurPos(pos) M.state.cursor = pos end
function reaper.UpdateTimeline() end
function reaper.UpdateArrange() end

function reaper.GetSet_LoopTimeRange(is_set, _is_loop, start_pos, end_pos, _allow)
  if is_set then M.state.time_selection = { start_pos, end_pos } end
  return M.state.time_selection[1], M.state.time_selection[2]
end

-- val: <0 で問い合わせ / 0 で解除 / 1 で設定 / それ以外でトグル
function reaper.GetSetRepeat(val)
  if val == nil or val < 0 then return M.state.repeat_on and 1 or 0 end
  if val == 0 then M.state.repeat_on = false
  elseif val == 1 then M.state.repeat_on = true
  else M.state.repeat_on = not M.state.repeat_on end
  return M.state.repeat_on and 1 or 0
end

function reaper.OnPlayButton()
  M.state.play_state = 1
  M.state.play_position = M.state.cursor
end

function reaper.OnStopButton()
  M.state.play_state = 0
  M.state.play_position = M.state.cursor
end

function reaper.OnPauseButton()
  M.state.play_state = (M.state.play_state == 0) and 0 or 2
end

function reaper.CSurf_OnRecord()
  M.state.play_state = 5 -- 再生(1) + 録音(4)
  M.state.play_position = M.state.cursor
end

-- -------------------------------------------------------------- markers

-- 本物は **位置順**に列挙するが、番号(number)は作成順のまま。
-- 「3 番目のマーカー」と「番号 3 のマーカー」は一致しない。
local function markers_in_order()
  local list = {}
  for _, m in ipairs(M.state.markers) do list[#list + 1] = m end
  table.sort(list, function(a, b)
    if a.pos ~= b.pos then return a.pos < b.pos end
    if a.isrgn ~= b.isrgn then return not a.isrgn end
    return a.number < b.number
  end)
  return list
end

function reaper.AddProjectMarker2(_, isrgn, pos, rgnend, name, wantidx, color)
  isrgn = isrgn and true or false
  local number = wantidx
  if not number or number < 0 then
    -- 未使用の最小番号を割り当てる。マーカーとリージョンで番号列は別。
    local used = {}
    for _, m in ipairs(M.state.markers) do
      if m.isrgn == isrgn then used[m.number] = true end
    end
    number = 1
    while used[number] do number = number + 1 end
  end
  M.state.markers[#M.state.markers + 1] = {
    isrgn = isrgn, pos = pos, rgnend = isrgn and rgnend or pos,
    name = name or "", number = number, color = color or 0,
  }
  return number
end

function reaper.EnumProjectMarkers3(_, idx)
  local m = markers_in_order()[idx + 1]
  if not m then return 0 end
  return idx + 1, m.isrgn, m.pos, m.rgnend, m.name, m.number, m.color
end

function reaper.SetProjectMarker4(_, number, isrgn, pos, rgnend, name, color, _flags)
  for _, m in ipairs(M.state.markers) do
    if m.number == number and m.isrgn == (isrgn and true or false) then
      m.pos, m.rgnend, m.name = pos, rgnend, name
      if color ~= 0 then m.color = color end   -- 0 は「変えない」（実測）
      return true
    end
  end
  return false
end

function reaper.DeleteProjectMarker(_, number, isrgn)
  isrgn = isrgn and true or false
  for i, m in ipairs(M.state.markers) do
    if m.number == number and m.isrgn == isrgn then
      table.remove(M.state.markers, i)
      return true
    end
  end
  return false
end

function reaper.CountProjectMarkers()
  local n_mark, n_rgn = 0, 0
  for _, m in ipairs(M.state.markers) do
    if m.isrgn then n_rgn = n_rgn + 1 else n_mark = n_mark + 1 end
  end
  return n_mark + n_rgn, n_mark, n_rgn
end

-- track ------------------------------------------------------------------

function reaper.GetSetMediaTrackInfo_String(tr, param, value, set)
  -- GUID は読み取り専用。実機では P_TRACK_GUID は存在せず false が返る（実測）
  if param == "GUID" then
    if set then return false, "" end
    return true, tr.guid
  end
  if param ~= "P_NAME" then return false, "" end
  if set then
    tr.name = value
    return true, value
  end
  return true, tr.name
end

function reaper.GetMediaTrackInfo_Value(tr, param)
  if param == "I_FREEZECOUNT" then return #(tr.freezes or {}) end
  if param == "B_MAINSEND" then return tr.B_MAINSEND or 1 end
  local v = tr[param]
  if v == nil then error("fake: unknown track param " .. tostring(param)) end
  return v
end

function reaper.SetMediaTrackInfo_Value(tr, param, value)
  if tr[param] == nil then error("fake: unknown track param " .. tostring(param)) end
  tr[param] = value
  return true
end

function reaper.IsTrackSelected(tr) return tr.selected end
function reaper.SetTrackSelected(tr, sel) tr.selected = sel end
function reaper.CountTrackMediaItems(tr) return #tr.items end

-- fx ---------------------------------------------------------------------
--
-- 実機（REAPER 7.62）と**サードパーティ 3 製品**で測った挙動を真似る。
--**ここを「親切に」作ると、静かに間違える経路を取り逃がす。**
-- 特に:
--   * AddByName は未知の名前で -1（例外ではない）。**部分一致しない**。
--     instantiate >= 0 は探すだけで挿さらない
--   * SetParam は min/max に**黙ってクランプ**する。min/max はパラメータごとに違う
--   * 正規化値 → 表示値は**非線形**（線形だけだと二分探索が 1 回で当たってしまう）
--   * 表示値が**単調でない** / **空文字** / **数値でない** パラメータを持たせる
--   * ident の記号部が**数字だけ**のプラグインを持たせる（key が作れない経路）
--   * **同名パラメータ**を複数持つプラグインを持たせる（名前で指し分けられない経路）
--   * REAPER が付け足す末尾 3 つは常に `N:bypass` / `N:wet` / `N:delta` で、
--     **表示名は日本語**（バイパス / デルタ）
--   * 単位を付けるのは FormatParamValue(Normalized) だけ。GetFormattedParamValue は落とす。
--     どちらも**現在値を変えない**
--   * ReaEQ の Gain は正規化値 ↔ 生値が**非線形**で、FormatParamValueNormalized は
--     x を**生値の線形位置として**表示する（SetParamNormalized と目盛りが合わない）
--   * ReaEQ 相当は 5 帯域で、**5 番目（High Pass）が無効**
--   * SetNamedConfigParm は **false を返しつつ効く**
--   * TrackFX_GetEQ(tr, true) は **ReaEQ を作ってしまう**
--   * 挿入に**擬似的な所要時間**を持たせる（3 秒打ち切りのテスト用）

local PLUGINS = {}

local function fmt_log(lo, hi, unit)
  return function(x) return string.format("%.1f %s", lo * (hi / lo) ^ x, unit) end
end

local function fmt_db(lo, hi)
  return function(x) return string.format("%+.1f dB", lo + (hi - lo) * x) end
end

-- ReaEQ の Gain。生値は振幅 × 1/4（0.25 = 0 dB）で、正規化値とは折れ線で対応する
-- （実測: 0.1→0.05 / 0.25→0.125 / 0.5→0.25 / 0.6→0.4 / 0.75→0.625 / 1→1）。
-- 表示は "5.0 dB"（+ を付けない）、0 は "-150.0 dB"。
local function fmt_eq_gain(t)
  if t <= 0.0 then return "-150.0 dB" end
  local db = 20.0 * math.log(4.0 * t, 10)
  if db < -150.0 then db = -150.0 end
  return string.format("%.1f dB", db)
end

local function eq_gain_warp(n)
  if n <= 0.5 then return n * 0.5 end
  return 0.25 + (n - 0.5) * 1.5
end

local function eq_gain_unwarp(t)
  if t <= 0.25 then return t * 2.0 end
  return 0.5 + (t - 0.25) / 1.5
end

--- プラグインを 1 つ定義する。末尾 3 つは REAPER が全プラグインに付け足す。
local function def_plugin(def)
  def.params = def.params or {}
  local p = def.params
  p[#p + 1] = { name = "バイパス", sym = "bypass",
                fmt = function(x) return x < 0.5 and "normal" or "バイパス済" end }
  p[#p + 1] = { name = "Wet", sym = "wet",
                fmt = function(x) return string.format("%.1f %%", x * 100.0) end }
  p[#p + 1] = { name = "デルタ", sym = "delta",
                fmt = function(x) return x < 0.5 and "normal" or "delta" end }
  PLUGINS[#PLUGINS + 1] = def
  return def
end

-- ReaEQ 相当。5 帯域 × (Freq / Gain / Q) + Global Gain + 末尾 3 つ = 19 パラメータ。
-- bandtype は SetEQBandEnabled の番号体系（0=hipass / 1=loshelf / 2=band / 4=hishelf）で、
-- ReaEQ 内部の BANDTYPE コードとは**別物**。
local EQ_BANDS = {
  { label = "Low Shelf",   sym = "Low_Shelf",   bandtype = 1, bandidx = 0, freq = 0.227 },
  { label = "Band 2",      sym = "Band_2",      bandtype = 2, bandidx = 0, freq = 0.45 },
  { label = "Band 3",      sym = "Band_3",      bandtype = 2, bandidx = 1, freq = 0.62 },
  { label = "High Shelf 4", sym = "High_Shelf_4", bandtype = 4, bandidx = 0, freq = 0.85 },
  -- **5 番目だけ無効。** 周波数を正しく設定しても音は変わらない（実測）
  { label = "High Pass 5", sym = "High_Pass_5", bandtype = 0, bandidx = 0, freq = 0.05,
    enabled = false },
}

local eq_params = {}
for i, b in ipairs(EQ_BANDS) do
  eq_params[#eq_params + 1] = { name = "Freq-" .. b.label, sym = "_Freq_" .. b.sym,
    band = i, ptype = 0, default = b.freq, fmt = fmt_log(20.0, 24000.0, "Hz") }
  eq_params[#eq_params + 1] = { name = "Gain-" .. b.label, sym = "_Gain_" .. b.sym,
    band = i, ptype = 1, default = 0.5, fmt = fmt_eq_gain,
    warp = eq_gain_warp, unwarp = eq_gain_unwarp, fmt_normalized_as_raw = true }
  eq_params[#eq_params + 1] = { name = "Q-" .. b.label, sym = "_Q_" .. b.sym,
    band = i, ptype = 2, default = 0.3,
    fmt = function(x) return string.format("%.2f", 0.01 + 7.99 * x) end }
end
-- band = 0 はマスターゲイン（GetEQParam が bandtype -1 を返す）
eq_params[#eq_params + 1] = { name = "Global Gain", sym = "_Global_Gain", band = 0, ptype = 0,
  default = 0.5, vmax = 4.0, fmt = fmt_eq_gain,
  warp = eq_gain_warp, unwarp = eq_gain_unwarp, fmt_normalized_as_raw = true }

def_plugin({
  name = "VST: ReaEQ (Cockos)", short = "ReaEQ", ident = "reaeq.vst.so",
  insert_ms = 21.0, bands = EQ_BANDS, params = eq_params,
  presets = { "Classic", "Bright", "Telephone" },
})

def_plugin({
  name = "VST: ReaComp (Cockos)", short = "ReaComp", ident = "reacomp.vst.so",
  insert_ms = 2.0, presets = { "Vocal", "Drum Bus" },
  params = {
    -- 端が無限大。数として読めるが、片端は探索できない
    { name = "Threshold", sym = "_Thresh", default = 0.75, vmax = 2.0,
      fmt = function(x)
        if x <= 0.0 then return "-inf dB" end
        return string.format("%+.1f dB", -60.0 + 66.0 * x)
      end },
    { name = "Ratio", sym = "_Ratio", default = 0.75,
      fmt = function(x)
        if x >= 1.0 then return "inf :1" end
        return string.format("%.3f :1", 1.0 / (1.0 - x))
      end },
    { name = "Attack", sym = "_Attack", default = 0.2, fmt = fmt_log(0.1, 500.0, "ms") },
    -- 実質 on/off なのに数値に見える
    { name = "Auto Make Up Gain", sym = "_Auto_Make_Up", default = 0.0,
      fmt = function(x) return x < 0.5 and "0" or "1" end },
    -- 値に意味が無い（ビットフラグ）
    { name = "Multichannel Mode", sym = "_Multichannel_Mode", default = 0.0,
      fmt = function(x) return x < 0.5 and "0" or "1024" end },
    -- 検出入力。表示値は 0〜1084 の数字だけ（実測）。
    -- 0 = ピン 1/2（メイン）、2 = ピン 3/4（補助）、1024+n = ピン n+1 単独
    { name = "SignIn", sym = "_SignIn", default = 0.0,
      fmt = function(x) return string.format("%d", math.floor(x * 1084 + 0.5)) end },
  },
  -- 入力ピンは 4 本。3/4 がサイドチェイン（実測）
  inputs = 4,
})

def_plugin({
  name = "VST: ReaDelay (Cockos)", short = "ReaDelay", ident = "readelay.vst.so",
  insert_ms = 22.0,
  params = {
    { name = "Length", sym = "_Length", default = 0.25, fmt = fmt_log(1.0, 4000.0, "ms") },
  },
})

def_plugin({
  name = "VSTi: ReaSynth (Cockos)", short = "ReaSynth", ident = "reasynth.vst.so",
  insert_ms = 19.0, is_instrument = true,
  params = {
    { name = "Volume", sym = "_Volume", default = 0.5, fmt = fmt_db(-60.0, 12.0) },
  },
})

-- Waves 相当: **ident が数字だけ**、**非単調な Ratio**、**表示値が空文字**の 3 点を持つ。
-- 143 個中 130 個が空文字だったので、二分探索は原理的に使えない（normalized が主経路）。
def_plugin({
  name = "VST: C1 comp Mono (Waves)", short = "C1 comp Mono", ident = "waves-c1.vst.so",
  insert_ms = 42.0, presets = { "Bass", "Vocal" },
  params = {
    -- 0.50:1 → 4.58:1 → -5.00:1 で折り返す（エキスパンダ側に入る）
    { name = "Ratio", num = "5327", default = 0.25,
      fmt = function(x)
        local v = (x <= 0.5) and (0.5 + (4.58 - 0.5) * (x / 0.5))
                              or (4.58 + (-5.0 - 4.58) * ((x - 0.5) / 0.5))
        return string.format("%.2f:1", v)
      end },
    { name = "Threshold", num = "5328", default = 0.5,
      fmt = function(x) return string.format("%.1f dB", -60.0 + 60.0 * x) end },
    { name = "Graph 1", num = "5329", default = 0.0, fmt = function() return "" end },
    { name = "Graph 2", num = "5330", default = 0.0, fmt = function() return "" end },
  },
})

-- FabFilter 相当: **同名パラメータ**（実機は 130 組）と、
-- **通常のパラメータとしての帯域の有効/無効**を持つ。
local proq_params = {
  { name = "Band 1 Enabled", default = 1.0,
    fmt = function(x) return x < 0.5 and "Disabled" or "Enabled" end },
}
for i = 1, 3 do
  proq_params[#proq_params + 1] = { name = string.format("Band %d Frequency", i),
    default = 0.3 + 0.1 * i, fmt = fmt_log(10.0, 30000.0, "Hz") }
end
for _ = 1, 4 do
  proq_params[#proq_params + 1] = { name = "MIDI CC", default = 0.0,
    fmt = function(x) return string.format("%.0f", x * 127.0) end }
end
def_plugin({
  name = "VST3: Pro-Q 3 (FabFilter)", short = "Pro-Q 3", ident = "FabFilter Pro-Q 3.vst3",
  insert_ms = 34.0, presets = {}, params = proq_params, inputs = 8, outputs = 4,
})

-- iZotope 相当: **1 個で 1.3 秒**かかり、パラメータが 64 個を超える。
local ozone_params = {}
for i = 1, 70 do
  ozone_params[#ozone_params + 1] = { name = string.format("EQ: Band %d Gain", i),
    default = 0.5, fmt = fmt_db(-18.0, 18.0) }
end
def_plugin({
  name = "VST3: Ozone 11 (iZotope)", short = "Ozone 11", ident = "Ozone 11.vst3",
  insert_ms = 1300.0, presets = {}, params = ozone_params,
})

-- 候補出し（EnumInstalledFX の部分一致走査）が効くことを見せるためだけの 1 本
def_plugin({
  name = "VST3: kHs 3-Band EQ (Kilohearts)", short = "kHs 3-Band EQ",
  ident = "kHs 3-Band EQ.vst3", insert_ms = 8.0,
  params = { { name = "Low Gain", default = 0.5, fmt = fmt_db(-24.0, 24.0) } },
})

local function fmt_pct(x) return string.format("%.1f %%", x * 100.0) end

-- ReaVerbate 相当: **プラグイン自身の Wet** が REAPER 共通の wet（index 9）と同名。
-- 自前の Wet の ident は "_Wet" として、key まで "wet" でぶつかる最悪の場合を持たせる。
def_plugin({
  name = "VST: ReaVerbate (Cockos)", short = "ReaVerbate", ident = "reaverbate.vst.so",
  insert_ms = 3.0,
  params = {
    { name = "Wet", sym = "_Wet", default = 0.75, fmt = fmt_db(-60.0, 12.0) },
    { name = "Dry", sym = "_Dry", default = 0.75, fmt = fmt_db(-60.0, 12.0) },
    { name = "Room Size", sym = "_Room_Size", default = 0.5, fmt = fmt_pct },
    { name = "Dampening", sym = "_Dampening", default = 0.5, fmt = fmt_pct },
    { name = "Stereo Width", sym = "_Stereo_Width", default = 1.0, fmt = fmt_pct },
    { name = "Initial Delay", sym = "_Initial_Delay", default = 0.0,
      fmt = fmt_log(1.0, 500.0, "ms") },
    { name = "Lowpass", sym = "_Lowpass", default = 1.0, fmt = fmt_log(20.0, 24000.0, "Hz") },
    { name = "Highpass", sym = "_Highpass", default = 0.0, fmt = fmt_log(20.0, 24000.0, "Hz") },
  },
})

-- サードパーティのリバーブ相当（架空）: **key を持たない** Wet が REAPER 共通の wet と同名。
-- key 一致を先に見ると REAPER 側に落ちる経路。
def_plugin({
  name = "VST3: Plate Verb (Example Audio)", short = "Plate Verb",
  ident = "Plate Verb.vst3", insert_ms = 5.0,
  params = {
    { name = "Dry", default = 1.0, fmt = fmt_pct },
    { name = "Wet", default = 0.3, fmt = fmt_pct },
    { name = "Decay", default = 0.4, fmt = fmt_log(0.1, 20.0, "s") },
  },
})

--- 名前が分からない FX（既存テストが直に置くもの）に使う最低限の定義。
local GENERIC = { name = "?", insert_ms = 2.0, presets = {},
  params = { { name = "Param", default = 0.5,
               fmt = function(x) return string.format("%.2f", x) end } } }

-- 本物は短縮名・完全名・大文字小文字ゆれのいずれでも当たるが、**部分一致はしない**
-- （"EQ" は -1 になる）。ここを親切にすると候補出しの経路を通らなくなる。
-- Video Processor（REAPER 7.80 の実測）:
--   * 名前は "Video processor" で固定、**大文字小文字も区別**。挿した後の名前は翻訳される
--   * EnumInstalledFX には出ない。つまみは VIDEO_CODE の //@param で決まる
--   * コードを書くとつまみは既定値に戻る。つまみの表示値は**空**（範囲を指定して引けない）
--   * VIDEO_CODE は 4095 バイトで切れて返る
local VIDEO_PRESETS = {
  { "FX: 色を反転", "// Invert\ngfx_blit(0,1);" },
  { "組み合わせ: クロマキー（RGB）", "// Key RGB\n//@param1:a 'amount' 0.5\ngfx_blit(0,1);" },
  { "組み合わせ: クロマキー（YUV）", "// Key YUV\ngfx_blit(0,1);" },
}

local function video_def(code)
  local def = { name = "動画プロセッサ(&V)", ident = "__builtin_video_processor", video = true,
                insert_ms = 1.0, presets = {}, params = {} }
  for i, pr in ipairs(VIDEO_PRESETS) do def.presets[i] = pr[1] end
  for line in code:gmatch("[^\r\n]+") do
    local name, rest = line:match("^//@param[^']*'([^']*)'(.*)$")
    if name then
      local n = {}
      for w in rest:gmatch("%S+") do n[#n + 1] = tonumber(w) end
      local lo, hi = n[2] or 0.0, n[3] or 1.0
      def.params[#def.params + 1] = { name = name, vmin = lo, vmax = hi,
        default = ((n[1] or 0.0) - lo) / (hi - lo), fmt = function() return "" end }
    end
  end
  def_plugin(def)
  PLUGINS[#PLUGINS] = nil
  return def
end

local function video_set_code(inst, code)
  local old = inst.values
  inst.def, inst.code, inst.values = video_def(code), code, {}
  for i, p in ipairs(inst.def.params) do inst.values[i] = p.default or 0.5 end
  inst.values[#inst.values - 1] = old[#old - 1]   -- wet は残る
  local title = code:match("^//%s*([^@\r\n][^\r\n]*)")
  inst.name = title and (title .. " - 動画プロセッサ") or "動画プロセッサ(&V)"
end

local function find_plugin(name)
  if type(name) ~= "string" then return nil end
  if name == "Video processor" then return video_def("") end
  local q = name:lower()
  for _, def in ipairs(PLUGINS) do
    if def.name:lower() == q or (def.short and def.short:lower() == q) then return def end
  end
  return nil
end

local function ensure_fx(inst)
  if inst.guid == nil then inst.guid = next_guid() end
  if inst.def == nil then inst.def = find_plugin(inst.name) or GENERIC end
  if inst.enabled == nil then inst.enabled = true end
  if inst.offline == nil then inst.offline = false end
  if inst.values == nil then
    inst.values = {}
    for i, p in ipairs(inst.def.params) do inst.values[i] = p.default or 0.5 end
  end
  if inst.bands == nil then
    inst.bands = {}
    for i, b in ipairs(inst.def.bands or {}) do
      inst.bands[i] = { bandtype = b.bandtype, bandidx = b.bandidx, enabled = b.enabled ~= false }
    end
  end
  return inst
end

local function fx_at(tr, j)
  local inst = tr.fx and tr.fx[j + 1]
  if inst == nil then return nil end
  return ensure_fx(inst)
end

local function fx_param(tr, j, p)
  local inst = fx_at(tr, j)
  if inst == nil then return nil, nil end
  return inst, inst.def.params[p + 1]
end

function reaper.TrackFX_GetCount(tr) return #(tr.fx or {}) end
function reaper.TrackFX_GetRecCount() return 0 end

function reaper.TrackFX_GetFXName(tr, j)
  local inst = fx_at(tr, j)
  if inst == nil then return false, "" end
  return true, inst.name
end

function reaper.TrackFX_GetFXGUID(tr, j)
  local inst = fx_at(tr, j)
  if inst == nil then return nil end
  return inst.guid
end

function reaper.TrackFX_GetEnabled(tr, j)
  local inst = fx_at(tr, j)
  return inst ~= nil and inst.enabled ~= false
end

function reaper.TrackFX_SetEnabled(tr, j, on)
  local inst = fx_at(tr, j)
  if inst == nil then return false end
  inst.enabled = on and true or false
  return true
end

function reaper.TrackFX_GetOffline(tr, j)
  local inst = fx_at(tr, j)
  return inst ~= nil and inst.offline == true
end

function reaper.TrackFX_SetOffline(tr, j, off)
  local inst = fx_at(tr, j)
  if inst == nil then return false end
  inst.offline = off and true or false
  return true
end

function reaper.TrackFX_GetInstrument(tr)
  for j = 0, #(tr.fx or {}) - 1 do
    if fx_at(tr, j).def.is_instrument then return j end
  end
  return -1
end

-- 入力ピンの数。既定 2（ReaXcomp など）、ReaComp は 4、Pro-Q 3 は 8（実測）。
-- 返り値の 1 つ目はプラグインの種類（実機は 3 = VST）で、ここでは使わない
function reaper.TrackFX_GetIOSize(tr, j)
  local inst = fx_at(tr, j)
  if inst == nil then return -1, 0, 0 end
  return 3, inst.def.inputs or 2, inst.def.outputs or 2
end

-- ピン p は既定でトラックの p+1 ch（ビット p）に割り当たる（実測）。
-- isoutput=0 が入力。返り値は (下位 32ch のマスク, 上位 32ch のマスク)
function reaper.TrackFX_GetPinMappings(tr, j, isoutput, pin)
  local inst = fx_at(tr, j)
  if inst == nil then return 0, 0 end
  local pins = inst.pins and inst.pins[isoutput] or nil
  if pins and pins[pin] then return pins[pin][1], pins[pin][2] end
  local n = (isoutput == 0) and (inst.def.inputs or 2) or (inst.def.outputs or 2)
  if pin >= n then return 0, 0 end
  if pin < 32 then return 2 ^ pin, 0 end
  return 0, 2 ^ (pin - 32)
end

function reaper.TrackFX_SetPinMappings(tr, j, isoutput, pin, lo, hi)
  local inst = fx_at(tr, j)
  if inst == nil then return false end
  inst.pins = inst.pins or {}
  inst.pins[isoutput] = inst.pins[isoutput] or {}
  inst.pins[isoutput][pin] = { lo, hi }
  return true
end

function reaper.EnumInstalledFX(i)
  local def = PLUGINS[i + 1]
  if def == nil then return false end
  return true, def.name, def.ident or def.name
end

-- instantiate: -1 = 常に新規挿入（末尾）/ -1000-i = index i に挿入 /
-- 0 以上 = **探すだけで挿さない**。未知の名前は例外ではなく -1
function reaper.TrackFX_AddByName(tr, name, recFX, instantiate)
  if recFX then return -1 end
  local def = find_plugin(name)
  if def == nil then return -1 end
  tr.fx = tr.fx or {}
  instantiate = instantiate or -1
  if instantiate >= 0 then
    for j = 0, #tr.fx - 1 do
      if fx_at(tr, j).def == def then return j end
    end
    return -1
  end
  -- 挿入には時間がかかる。Cockos 製は ~2ms、Ozone は 1.3 秒（3 秒打ち切りのテスト用）
  M.state.clock_offset = M.state.clock_offset + (def.insert_ms or 2.0) / 1000.0
  local pos = #tr.fx
  if instantiate <= -1000 then
    pos = -1000 - instantiate
    if pos > #tr.fx then pos = #tr.fx end
    if pos < 0 then pos = 0 end
  end
  table.insert(tr.fx, pos + 1, ensure_fx({ name = def.name, def = def }))
  return pos
end

-- 範囲外は例外ではなく false（実測）
function reaper.TrackFX_Delete(tr, j)
  if tr.fx == nil or tr.fx[j + 1] == nil then return false end
  table.remove(tr.fx, j + 1)
  return true
end

function reaper.TrackFX_CopyToTrack(src, srcidx, dst, dstidx, is_move)
  local inst = src.fx and src.fx[srcidx + 1]
  if inst == nil then return end
  dst.fx = dst.fx or {}
  if is_move then table.remove(src.fx, srcidx + 1) end
  local pos = dstidx
  if pos > #dst.fx then pos = #dst.fx end
  if pos < 0 then pos = 0 end
  if is_move then
    table.insert(dst.fx, pos + 1, inst)
  else
    local copy = ensure_fx({ name = inst.name, def = inst.def })
    for i, v in ipairs(inst.values) do copy.values[i] = v end
    table.insert(dst.fx, pos + 1, copy)
  end
end

-- パラメータ ------------------------------------------------------------

function reaper.TrackFX_GetNumParams(tr, j)
  local inst = fx_at(tr, j)
  if inst == nil then return 0 end
  return #inst.def.params
end

function reaper.TrackFX_GetParamName(tr, j, p)
  local _, d = fx_param(tr, j, p)
  if d == nil then return false, "" end
  return true, d.name
end

-- 記号 ident を持つのは Cockos 製と、REAPER が付け足す末尾 3 つだけ。
-- サードパーティは "686:686" のように**数字だけ**で、key が作れない。
function reaper.TrackFX_GetParamIdent(tr, j, p)
  local _, d = fx_param(tr, j, p)
  if d == nil then return false, "" end
  return true, string.format("%d:%s", p, d.sym or d.num or tostring(p))
end

function reaper.TrackFX_GetParamNormalized(tr, j, p)
  local inst = fx_at(tr, j)
  if inst == nil then return 0.0 end
  return inst.values[p + 1] or 0.0
end

function reaper.TrackFX_SetParamNormalized(tr, j, p, x)
  local inst, d = fx_param(tr, j, p)
  if d == nil then return false end
  if x < 0.0 then x = 0.0 elseif x > 1.0 then x = 1.0 end
  inst.values[p + 1] = x
  return true
end

-- d.fmt は**生値の範囲内の位置** t（0〜1）を受け取る。warp が無ければ t = 正規化値
local function to_raw_pos(d, n)
  if d.warp then return d.warp(n) end
  return n
end

local function from_raw_pos(d, t)
  if d.unwarp then return d.unwarp(t) end
  return t
end

-- 生の値。min/max は**パラメータごとに違う**（0/1 だったり 0/2 だったり 0/4 だったり）
function reaper.TrackFX_GetParam(tr, j, p)
  local inst, d = fx_param(tr, j, p)
  if d == nil then return 0.0, 0.0, 1.0 end
  local lo, hi = d.vmin or 0.0, d.vmax or 1.0
  return lo + (hi - lo) * to_raw_pos(d, inst.values[p + 1]), lo, hi
end

-- **範囲外を黙ってクランプする。** 80 を渡しても true が返り、値は max になる
function reaper.TrackFX_SetParam(tr, j, p, v)
  local inst, d = fx_param(tr, j, p)
  if d == nil then return false end
  local lo, hi = d.vmin or 0.0, d.vmax or 1.0
  if v < lo then v = lo elseif v > hi then v = hi end
  inst.values[p + 1] = (hi > lo) and from_raw_pos(d, (v - lo) / (hi - lo)) or 0.0
  return true
end

-- **単位を付ける。** そして**現在値を変えない**（設定せずに引ける）。
-- ReaEQ の Gain では x を生値の線形位置として表示する（SetParamNormalized とずれる。実測）
function reaper.TrackFX_FormatParamValueNormalized(tr, j, p, x)
  local _, d = fx_param(tr, j, p)
  if d == nil then return false, "" end
  if d.fmt_normalized_as_raw then return true, d.fmt(x) end
  return true, d.fmt(to_raw_pos(d, x))
end

-- 生値の表示。**単位を付け、現在値を変えない。** 範囲外はクランプして表示する
function reaper.TrackFX_FormatParamValue(tr, j, p, v)
  local _, d = fx_param(tr, j, p)
  if d == nil then return false, "" end
  local lo, hi = d.vmin or 0.0, d.vmax or 1.0
  local t = (hi > lo) and ((v - lo) / (hi - lo)) or 0.0
  if t < 0.0 then t = 0.0 elseif t > 1.0 then t = 1.0 end
  return true, d.fmt(t)
end

-- **単位を落とす。** LLM に返す表示値をこちらから取ると意味が失われる
function reaper.TrackFX_GetFormattedParamValue(tr, j, p)
  local inst, d = fx_param(tr, j, p)
  if d == nil then return false, "" end
  local s = d.fmt(to_raw_pos(d, inst.values[p + 1]))
  return true, s:match("^%s*([+-]?[%d%.]+)") or s
end

-- プリセット -------------------------------------------------------------

function reaper.TrackFX_GetPreset(tr, j)
  local inst = fx_at(tr, j)
  if inst == nil then return false, "" end
  return true, inst.preset or ""
end

-- 存在しないプリセットは false（ここは素直）
function reaper.TrackFX_SetPreset(tr, j, name)
  local inst = fx_at(tr, j)
  if inst == nil then return false end
  for _, pr in ipairs(inst.def.presets or {}) do
    if pr:lower() == tostring(name):lower() then inst.preset = pr; return true end
  end
  return false
end

function reaper.TrackFX_SetPresetByIndex(tr, j, i)
  local inst = fx_at(tr, j)
  local pr = inst and (inst.def.presets or {})[i + 1]
  if pr == nil then return false end
  if inst.def.video then video_set_code(inst, VIDEO_PRESETS[i + 1][2]) end
  inst.preset = pr
  return true
end

function reaper.TrackFX_GetPresetIndex(tr, j)
  local inst = fx_at(tr, j)
  if inst == nil then return -1, 0 end
  local presets = inst.def.presets or {}
  local idx = -1
  for i, pr in ipairs(presets) do
    if pr == inst.preset then idx = i - 1 end
  end
  return idx, #presets
end

function reaper.TrackFX_GetNamedConfigParm(tr, j, name)
  local inst = fx_at(tr, j)
  if inst == nil then return false, "" end
  local b = name:match("^BANDENABLED(%d+)$")
  if b then
    local band = inst.bands[tonumber(b) + 1]
    if band == nil then return false, "" end
    return true, band.enabled and "1" or "0"
  end
  if name == "VIDEO_CODE" and inst.def.video then return true, (inst.code or ""):sub(1, 4095) end
  if name == "fx_ident" then return true, inst.def.ident or inst.def.name end
  return false, ""
end

-- **false を返すのに効く。** 返り値を信じてはいけない（実測）
function reaper.TrackFX_SetNamedConfigParm(tr, j, name, value)
  local inst = fx_at(tr, j)
  if inst ~= nil and name == "VIDEO_CODE" and inst.def.video then
    video_set_code(inst, value)
    return true
  end
  if inst ~= nil then
    local b = name:match("^BANDENABLED(%d+)$")
    if b then
      local band = inst.bands[tonumber(b) + 1]
      if band then band.enabled = (value == "1" or value == "true") end
    end
  end
  return false
end

-- ReaEQ 専用 API ---------------------------------------------------------

-- **want_create = true は ReaEQ を作ってしまう。** 読み取り経路で呼んではいけない
function reaper.TrackFX_GetEQ(tr, want_create)
  for j = 0, #(tr.fx or {}) - 1 do
    if fx_at(tr, j).def.bands then return j end
  end
  if want_create then return reaper.TrackFX_AddByName(tr, "ReaEQ", false, -1) end
  return -1
end

-- パラメータ index → (bandtype, bandidx, paramtype)。ReaEQ でなければ false
function reaper.TrackFX_GetEQParam(tr, j, p)
  local inst, d = fx_param(tr, j, p)
  if inst == nil or inst.def.bands == nil then return false end
  if d == nil or d.band == nil then return false end
  if d.band == 0 then return true, -1, 0, 0, inst.values[p + 1] end
  local band = inst.bands[d.band]
  return true, band.bandtype, band.bandidx, d.ptype or 0, inst.values[p + 1]
end

local function find_band(inst, bandtype, bandidx)
  for _, b in ipairs(inst.bands) do
    if b.bandtype == bandtype and b.bandidx == bandidx then return b end
  end
  return nil
end

function reaper.TrackFX_GetEQBandEnabled(tr, j, bandtype, bandidx)
  local inst = fx_at(tr, j)
  if inst == nil or inst.def.bands == nil then return false end
  local b = find_band(inst, bandtype, bandidx)
  return b ~= nil and b.enabled
end

function reaper.TrackFX_SetEQBandEnabled(tr, j, bandtype, bandidx, enable)
  local inst = fx_at(tr, j)
  if inst == nil or inst.def.bands == nil then return false end
  local b = find_band(inst, bandtype, bandidx)
  if b == nil then return false end
  b.enabled = enable and true or false
  return true
end

-- track の作成・削除 -------------------------------------------------------

-- 本物の InsertTrackAtIndex は **何も返さない**。
-- 戻り値を当てにしたコードを書くと実機で落ちるので、ここでも返さない。
function reaper.InsertTrackAtIndex(index, _wantDefaults)
  local t = {
    name = "",
    guid = next_guid(),
    D_VOL = 1.0, D_PAN = 0.0, B_MUTE = 0, I_SOLO = 0, I_RECARM = 0,
    I_FOLDERDEPTH = 0, I_NCHAN = 2, I_CUSTOMCOLOR = 0, selected = false, items = {}, fx = {}, sends = {},
  }
  table.insert(M.state.tracks, index + 1, t)
end

function reaper.DeleteTrack(tr)
  for i, t in ipairs(M.state.tracks) do
    if t == tr then
      table.remove(M.state.tracks, i)
      break
    end
  end
  -- 本物も、消えたトラック宛のセンドを一緒に消す
  for _, t in ipairs(M.state.tracks) do
    for j = #(t.sends or {}), 1, -1 do
      if t.sends[j].dest == tr then table.remove(t.sends, j) end
    end
  end
end

-- 0 = 色なし。色があると 0x1000000 が立つ
function reaper.GetTrackColor(tr) return tr.I_CUSTOMCOLOR or 0 end

function reaper.TrackList_AdjustWindows() end

-- send ---------------------------------------------------------------------

local function sends_of(tr)
  tr.sends = tr.sends or {}
  return tr.sends
end

-- 本物の CreateTrackSend は **同じ宛先への send を重複して作る**（実機で確認）。
-- ここで「既にあれば作らない」と親切にすると、重複チェック漏れを取り逃がす。
function reaper.CreateTrackSend(src, dst)
  if src == nil or dst == nil or src == dst then return -1 end
  local s = sends_of(src)
  s[#s + 1] = {
    dest = dst, D_VOL = 1.0, D_PAN = 0.0,
    envs = {}, B_MUTE = 0, I_SENDMODE = 0, I_SRCCHAN = 0, I_DSTCHAN = 0, I_MIDIFLAGS = 0,
  }
  return #s - 1
end

function reaper.RemoveTrackSend(tr, category, index)
  if category ~= 0 then error("fake: category " .. tostring(category) .. " は未対応") end
  table.remove(sends_of(tr), index + 1)
  return true
end

function reaper.GetTrackNumSends(tr, category)
  if category == 0 then return #sends_of(tr) end
  if category == -1 then
    local n = 0
    for _, t in ipairs(M.state.tracks) do
      for _, s in ipairs(sends_of(t)) do
        if s.dest == tr then n = n + 1 end
      end
    end
    return n
  end
  return 0
end

function reaper.GetTrackSendInfo_Value(tr, category, index, param)
  if category ~= 0 then error("fake: category " .. tostring(category) .. " は未対応") end
  local s = sends_of(tr)[index + 1]
  if not s then error("fake: send index " .. tostring(index) .. " は存在しない") end
  if param == "P_DESTTRACK" then return s.dest end
  local env_tag = param:match("^P_ENV:(<%u+)$")
  if env_tag then return M.send_env(s, env_tag) end
  local v = s[param]
  if v == nil then error("fake: unknown send param " .. tostring(param)) end
  return v
end

function reaper.SetTrackSendInfo_Value(tr, category, index, param, value)
  if category ~= 0 then error("fake: category " .. tostring(category) .. " は未対応") end
  local s = sends_of(tr)[index + 1]
  if not s then error("fake: send index " .. tostring(index) .. " は存在しない") end
  if s[param] == nil then error("fake: unknown send param " .. tostring(param)) end
  s[param] = value
  return true
end

-- ---------------------------------------------------------- items / MIDI
--
-- 実機（REAPER 7.62）で測った挙動をそのまま真似る。
-- **ここを「親切に」作ると、静かに間違える経路を取り逃がす。**
-- 特に:
--   * MIDI_InsertNote は範囲外の値を拒否せず化かし、それでも true を返す
--   * PPQ の原点は**アイテムの先頭**（プロジェクト先頭ではない）。960 tick / QN
--   * ソース末尾は挿入で伸びるが、D_LENGTH を変えても動かないし、削除でも縮まない

local PPQ_PER_QN = 960.0

local function item_qn(item) return time_to_qn(item.D_POSITION) end

-- アイテムと take の既定値（実機の実測値）。
-- **長さ 0 / LOOP 1 / フェード 10ms** で生まれる。ここを親切にすると
-- 「長さを書き忘れて見えないアイテム」「LOOP が残って中身が繰り返す」を取り逃がす。
local ITEM_DEFAULTS = {
  D_POSITION = 0.0, D_LENGTH = 0.0, B_LOOPSRC = 1,
  D_FADEINLEN = 0.01, D_FADEOUTLEN = 0.01,
  D_FADEINLEN_AUTO = 0.0, D_FADEOUTLEN_AUTO = 0.0,
  C_FADEINSHAPE = 1, C_FADEOUTSHAPE = 1,
  D_VOL = 1.0, B_MUTE = 0, B_UISEL = 0, D_SNAPOFFSET = 0.0,
}

local TAKE_DEFAULTS = {
  D_STARTOFFS = 0.0, D_VOL = 1.0, D_PAN = 0.0, D_PLAYRATE = 1.0,
  D_PITCH = 0.0, B_PPITCH = 1, I_CHANMODE = 0,
}

local function new_take(opts)
  opts = opts or {}
  local take = { midi = opts.midi or false, name = "", notes = {}, ccs = {},
                 source = opts.source, src_end = opts.src_end }
  for k, v in pairs(TAKE_DEFAULTS) do take[k] = v end
  return take
end

local function new_item(tr, pos, len, take)
  local item = { track = tr, guid = next_guid(), takes = {} }
  for k, v in pairs(ITEM_DEFAULTS) do item[k] = v end
  item.D_POSITION, item.D_LENGTH = pos, len
  if take then
    take.item = item
    item.take = take
    item.takes[1] = take
  end
  tr.items[#tr.items + 1] = item
  -- 本物はアイテムを位置順に保つ（GetTrackMediaItem の index も位置順）
  table.sort(tr.items, function(a, b) return a.D_POSITION < b.D_POSITION end)
  return item
end

M.new_item = new_item

--- テスト用: MIDI アイテムを置く。notes は {sp, ep, chan, pitch, vel} の配列（PPQ）。
function M.add_midi_item(tr, pos, len)
  local qn_len = time_to_qn(pos + len) - time_to_qn(pos)
  return new_item(tr, pos, len, new_take({ midi = true, src_end = qn_len * PPQ_PER_QN }))
end

--- テスト用: MIDI ではないアイテム（オーディオ相当）を置く。
--- path を渡すと M.add_media_file で登録済みのソースを差す。
function M.add_audio_item(tr, pos, len, path)
  local take = new_take()
  if path ~= nil then take.source = reaper.PCM_Source_CreateFromFile(path) end
  return new_item(tr, pos, len, take)
end

--- テスト用: take が無い空アイテム（TakeIsMIDI に nil を渡させる経路）。
function M.add_empty_item(tr, pos, len)
  return new_item(tr, pos, len, nil)
end

function reaper.GetTrackMediaItem(tr, i) return tr.items[i + 1] end

function reaper.DeleteTrackMediaItem(tr, item)
  for i, it in ipairs(tr.items) do
    if it == item then table.remove(tr.items, i); return true end
  end
  return false
end

function reaper.CreateNewMIDIItemInProj(tr, starttime, endtime, qn_in)
  if qn_in then
    starttime, endtime = qn_to_time(starttime), qn_to_time(endtime)
  end
  return M.add_midi_item(tr, starttime, endtime - starttime)
end

function reaper.GetActiveTake(item) return item.take end

-- 本物は take が nil だと **エラーを投げる**（"MediaItem_Take expected"）。
function reaper.TakeIsMIDI(take)
  if take == nil then error("bad argument #1 to 'TakeIsMIDI' (MediaItem_Take expected)") end
  return take.midi == true
end

function reaper.CountTakes(item) return #item.takes end

function reaper.GetSetMediaItemInfo_String(item, param, value, set)
  if param == "GUID" then
    if set then return false, "" end
    return true, item.guid
  end
  if param == "P_NOTES" then
    if set then item.notes = value; return true, value end
    return true, item.notes or ""
  end
  return false, ""
end

function reaper.GetSetMediaItemTakeInfo_String(take, param, value, set)
  if param ~= "P_NAME" then return false, "" end
  if set then take.name = value; return true, value end
  return true, take.name
end

function reaper.GetMediaItemInfo_Value(item, param)
  local v = item[param]
  if v == nil then error("fake: unknown item param " .. tostring(param)) end
  return v
end

-- **D_LENGTH を変えてもソース末尾は動かない**（実機どおり）。
-- ここを親切にすると「アイテムだけ伸びて中身が繰り返す」バグを取り逃がす。
function reaper.SetMediaItemInfo_Value(item, param, value)
  if item[param] == nil then error("fake: unknown item param " .. tostring(param)) end
  item[param] = value
  if param == "D_POSITION" then
    table.sort(item.track.items, function(a, b) return a.D_POSITION < b.D_POSITION end)
  end
  return true
end

-- 位置は変えるが、**ソース末尾は動かさない**。B_LOOPSRC は 0 になる（実測）。
function reaper.MIDI_SetItemExtents(item, startQN, endQN)
  item.D_POSITION = qn_to_time(startQN)
  item.D_LENGTH = qn_to_time(endQN) - item.D_POSITION
  item.B_LOOPSRC = 0
  table.sort(item.track.items, function(a, b) return a.D_POSITION < b.D_POSITION end)
  return true
end

function reaper.UpdateArrange() end
function reaper.UpdateItemInProject() end

-- PPQ の原点は **アイテムの先頭**。プロジェクト先頭は負値になる。
function reaper.MIDI_GetPPQPosFromProjTime(take, t)
  if take == nil or not take.midi then error("fake: MIDI take が必要") end
  return (time_to_qn(t) - item_qn(take.item)) * PPQ_PER_QN
end

function reaper.MIDI_GetProjTimeFromPPQPos(take, ppq)
  if take == nil or not take.midi then error("fake: MIDI take が必要") end
  return qn_to_time(item_qn(take.item) + ppq / PPQ_PER_QN)
end

function reaper.MIDI_GetPPQPosFromProjQN(take, qn)
  return (qn - item_qn(take.item)) * PPQ_PER_QN
end

function reaper.MIDI_GetProjQNFromPPQPos(take, ppq)
  return item_qn(take.item) + ppq / PPQ_PER_QN
end

function reaper.MIDI_CountEvts(take)
  local n, c = #take.notes, #take.ccs
  return n + c, n, c, 0
end

-- CC。REAPER 7.80 の実測どおり: 範囲外は**黙って化けて true**、挿入は位置順に入る、
-- 同じ位置の同じ CC は重複して残る、形の既定は 0 = square、ソース末尾は伸びる。
function reaper.MIDI_InsertCC(take, selected, muted, ppq, chanmsg, chan, m2, m3)
  local e = { sel = selected and true or false, mute = muted and true or false, ppq = ppq,
              msg = chanmsg, chan = math.floor(chan) % 16, m2 = math.floor(m2) % 128,
              m3 = math.floor(m3) % 128, shape = 0, tension = 0.0 }
  local at = #take.ccs + 1
  while at > 1 and take.ccs[at - 1].ppq > ppq do at = at - 1 end
  table.insert(take.ccs, at, e)
  if ppq > take.src_end then take.src_end = ppq end
  return true
end

function reaper.MIDI_GetCC(take, i)
  local e = take.ccs[i + 1]
  if not e then return false, false, false, 0.0, 0, 0, 0, 0 end
  return true, e.sel, e.mute, e.ppq, e.msg, e.chan, e.m2, e.m3
end

function reaper.MIDI_SetCC(take, i, sel, mute, ppq, msg, chan, m2, m3, _noSort)
  local e = take.ccs[i + 1]
  if not e then return false end
  if sel ~= nil then e.sel = sel end
  if mute ~= nil then e.mute = mute end
  if ppq ~= nil then e.ppq = ppq end
  if msg ~= nil then e.msg = msg end
  if chan ~= nil then e.chan = math.floor(chan) % 16 end
  if m2 ~= nil then e.m2 = math.floor(m2) % 128 end
  if m3 ~= nil then e.m3 = math.floor(m3) % 128 end
  return true
end

function reaper.MIDI_GetCCShape(take, i)
  local e = take.ccs[i + 1]
  if not e then return false, 0, 0.0 end
  return true, e.shape, e.tension
end

function reaper.MIDI_SetCCShape(take, i, shape, tension, _noSort)
  local e = take.ccs[i + 1]
  if not e then return false end
  e.shape, e.tension = shape, tension
  return true
end

function reaper.MIDI_DeleteCC(take, i)
  if not take.ccs[i + 1] then return false end
  table.remove(take.ccs, i + 1)
  return true
end

-- 本物は範囲外を拒否せず **黙って化かす**（実測）。
-- どの入力でも true を返すので、返り値からは失敗が見えない。
function reaper.MIDI_InsertNote(take, selected, muted, sp, ep, chan, pitch, vel, _noSort)
  pitch = math.floor(pitch) % 128
  chan = math.floor(chan) % 16
  vel = math.floor(vel) % 256
  if ep <= sp then ep = sp + 1 end
  if vel == 0 then return true end  -- note-off と区別できないので消える
  take.notes[#take.notes + 1] = {
    sel = selected and true or false, mute = muted and true or false,
    sp = sp, ep = ep, chan = chan, pitch = pitch, vel = vel,
  }
  -- 挿入でソース末尾は伸びる。削除では縮まない。
  if ep > take.src_end then take.src_end = ep end
  return true
end

-- 本物は範囲外で例外を投げず、false と 0 の並びを返す。
function reaper.MIDI_GetNote(take, i)
  local n = take.notes[i + 1]
  if not n then return false, false, false, 0, 0, 0, 0, 0 end
  return true, n.sel, n.mute, n.sp, n.ep, n.chan, n.pitch, n.vel
end

function reaper.MIDI_SetNote(take, i, sel, mute, sp, ep, chan, pitch, vel, _noSort)
  local n = take.notes[i + 1]
  if not n then return false end
  if sel ~= nil then n.sel = sel and true or false end
  if mute ~= nil then n.mute = mute and true or false end
  if sp ~= nil then n.sp = sp end
  if ep ~= nil then n.ep = ep end
  if chan ~= nil then n.chan = math.floor(chan) % 16 end
  if pitch ~= nil then n.pitch = math.floor(pitch) % 128 end
  if vel ~= nil then n.vel = math.floor(vel) % 256 end
  if n.ep <= n.sp then n.ep = n.sp + 1 end
  if n.ep > take.src_end then take.src_end = n.ep end
  return true
end

function reaper.MIDI_DeleteNote(take, i)
  if not take.notes[i + 1] then return false end
  table.remove(take.notes, i + 1)
  return true
end

-- 挿入順のままでは並ばない。Sort を呼んで初めて開始位置順になる。
function reaper.MIDI_Sort(take)
  local order = {}
  for i, n in ipairs(take.notes) do order[n] = i end
  table.sort(take.notes, function(a, b)
    if a.sp ~= b.sp then return a.sp < b.sp end
    return order[a] < order[b]   -- 同時刻は挿入順を保つ（本物も和音の順を保った）
  end)
end

function reaper.MIDI_SelectAll(take, want)
  for _, n in ipairs(take.notes) do n.sel = want and true or false end
end

-- 次の選択ノートの index。無ければ -1。
function reaper.MIDI_EnumSelNotes(take, from_idx)
  for i = from_idx + 1, #take.notes - 1 do
    if take.notes[i + 1].sel then return i end
  end
  return -1
end

-- ------------------------------------------------------- メディアアイテム
--
-- 実機（REAPER 7.62）で測った挙動をそのまま真似る。
-- **ここを「親切に」作ると、静かに間違える経路を取り逃がす。** 特に:
--   * PCM_Source_CreateFromFile は存在しないファイルでも**非 nil を返す**（長さ 0）
--   * AddMediaItemToTrack の既定は D_LENGTH 0 / B_LOOPSRC 1
--   * Set*Info_Value は範囲外の値を**黙って受ける**（クランプもしない）
--   * SplitMediaItem はアイテムの外で nil。左は GUID を保ち、分割点に 10ms のフェード
--   * MoveMediaItemToTrack は GUID を変えない

--- テスト用: 「読めるメディアファイル」を登録する。
--- length を省くと 2 秒。is_qn=true で .mid 相当（長さが QN で返る）。
--- samplerate / channels を省くと 44100 / 1。
--- lufs_i / lufs_s_max / lufs_m_max / true_peak_dbtp は CalculateNormalization が返す測定値（省くと -20）。
--- silent=true は無音のファイル、unmeasured="lufs_i,lufs_s_max" はゲートより小さくて測れないモード
--- （どちらも実機では gain 1 が返る）。
function M.add_media_file(path, opts)
  opts = opts or {}
  M.state.files[path:lower()] = {
    path = path,
    length = opts.length or 2.0,
    is_qn = opts.is_qn or false,
    typ = opts.typ or (opts.is_qn and "MIDI" or "WAVE"),
    parent = opts.parent,
    samplerate = opts.samplerate or 44100,
    channels = opts.channels or 1,
    lufs_i = opts.lufs_i, lufs_s_max = opts.lufs_s_max,
    lufs_m_max = opts.lufs_m_max, true_peak_dbtp = opts.true_peak_dbtp,
    silent = opts.silent or false, unmeasured = opts.unmeasured,
  }
  return path
end

--- テスト用: 「存在するが音として読めないファイル」（.txt など）。
--- 実機ではこれも非 nil のソースになり、長さだけが 0 になる。
function M.add_unreadable_file(path)
  M.state.files[path:lower()] = { path = path, length = 0.0, is_qn = false, typ = "WAVE" }
  return path
end

local function known_file(path)
  return M.state.files[tostring(path):lower()]
end

function reaper.file_exists(path)
  if known_file(path) then return true end
  if __FAKE_FILE_EXISTS then return __FAKE_FILE_EXISTS(path) and true or false end
  return false
end

function reaper.GetProjectPathEx() return M.state.project_media end

-- **存在しないファイルでも非 nil**。長さ 0 でしか見分けられない（実測）。
function reaper.PCM_Source_CreateFromFile(path)
  local known = known_file(path)
  if known then
    local src = {}
    for k, v in pairs(known) do src[k] = v end
    return src
  end
  return { path = tostring(path), length = 0.0, is_qn = false, typ = "WAVE" }
end

function reaper.PCM_Source_Destroy(src) src.destroyed = true end
-- オフラインの素材は長さ 0・サンプルレート 0（REAPER 7.80 実測）
function reaper.GetMediaSourceLength(src)
  if src.offline then return 0.0, false end
  return src.length, src.is_qn == true
end
function reaper.GetMediaSourceType(src) return src.typ end
-- 存在しないファイルのソースは長さ 0・チャンネル 1・サンプルレート 0（実測）
function reaper.GetMediaSourceNumChannels(src)
  if src.length <= 0 then return 1 end
  return src.channels or 1
end
function reaper.GetMediaSourceSampleRate(src)
  if src.length <= 0 or src.offline then return 0 end
  return src.samplerate or 44100
end

-- 返り値は target に合わせる倍率（実測）。測定値 = target − 20·log10(gain)。
-- **測れないときはエラーにならず gain 1（= target そのもの）を返す。** 存在しないファイル（長さ 0）・
-- 無音・ゲートより小さい音のすべてで、target に関係なく 1。ここを親切にしない。
local NORMALIZE_KEYS = { [0] = "lufs_i", [1] = "rms_i", [2] = "peak", [3] = "true_peak_dbtp",
                         [4] = "lufs_m_max", [5] = "lufs_s_max" }
function reaper.CalculateNormalization(src, mode, target, start_t, end_t)
  local calls = M.state.normalizations
  calls[#calls + 1] = { path = src.path, mode = mode, target = target,
                        start = start_t, stop = end_t }
  if src.length <= 0 or src.silent then return 1.0 end
  local key = NORMALIZE_KEYS[mode]
  if src.unmeasured and tostring(src.unmeasured):find(key, 1, true) then return 1.0 end
  local value = src[key] or -20.0
  return 10.0 ^ ((target - value) / 20.0)
end

-- SECTION ソースでも**元ファイルのパスを返す**（実測）。
function reaper.GetMediaSourceFileName(src) return src.path end

function reaper.GetMediaSourceParent(src)
  if src.parent == nil then return nil end
  local p = known_file(src.parent)
  if p == nil then return nil end
  return { path = p.path, length = p.length, is_qn = p.is_qn, typ = p.typ }
end

function reaper.GetMediaItemTake_Source(take) return take.source end

function reaper.SetMediaItemTake_Source(take, src)
  take.source = src
  take.midi = (src.typ == "MIDI")
  if take.midi and take.src_end == nil then take.src_end = 0.0 end
  return true
end

-- **長さ 0 / LOOP 1 / フェード 10ms** で生まれる。take はまだ無い。
function reaper.AddMediaItemToTrack(tr)
  return new_item(tr, 0.0, 0.0, nil)
end

function reaper.AddTakeToMediaItem(item)
  local take = new_take()
  take.item = item
  item.takes[#item.takes + 1] = take
  if item.take == nil then item.take = take end
  return take
end

function reaper.GetMediaItemNumTakes(item) return #item.takes end
function reaper.GetMediaItemTake(item, i) return item.takes[i + 1] end

function reaper.SetActiveTake(take)
  take.item.take = take
  return true
end

function reaper.GetMediaItemTakeInfo_Value(take, param)
  local v = take[param]
  if v == nil then error("fake: unknown take param " .. tostring(param)) end
  return v
end

-- 範囲外の値も**そのまま通す**（playrate 0 も startoffs 99 も実機は受けた）。
function reaper.SetMediaItemTakeInfo_Value(take, param, value)
  if take[param] == nil then error("fake: unknown take param " .. tostring(param)) end
  take[param] = value
  return true
end

function reaper.GetMediaItemTrack(item) return item.track end

function reaper.CountMediaItems()
  local n = 0
  for _, tr in ipairs(M.state.tracks) do n = n + #tr.items end
  return n
end

function reaper.GetMediaItem(_, index)
  local n = 0
  for _, tr in ipairs(M.state.tracks) do
    for _, it in ipairs(tr.items) do
      if n == index then return it end
      n = n + 1
    end
  end
  return nil
end

local function selected_items()
  local out = {}
  for _, tr in ipairs(M.state.tracks) do
    for _, it in ipairs(tr.items) do
      if it.B_UISEL > 0.5 then out[#out + 1] = it end
    end
  end
  return out
end

function reaper.CountSelectedMediaItems() return #selected_items() end
function reaper.GetSelectedMediaItem(_, i) return selected_items()[i + 1] end

function reaper.SetMediaItemSelected(item, sel)
  item.B_UISEL = sel and 1 or 0
  return true
end

function reaper.SelectAllMediaItems(_, sel)
  for _, tr in ipairs(M.state.tracks) do
    for _, it in ipairs(tr.items) do it.B_UISEL = sel and 1 or 0 end
  end
end

function reaper.MoveMediaItemToTrack(item, dst)
  if item.track == dst then return true end
  for i, it in ipairs(item.track.items) do
    if it == item then table.remove(item.track.items, i); break end
  end
  item.track = dst
  dst.items[#dst.items + 1] = item        -- **guid は変えない**（実測）
  table.sort(dst.items, function(a, b) return a.D_POSITION < b.D_POSITION end)
  return true
end

-- アイテムの外は **nil**（何も起きない）。左は同じアイテムのまま。
function reaper.SplitMediaItem(item, t)
  local pos, len = item.D_POSITION, item.D_LENGTH
  if t <= pos or t >= pos + len then return nil end
  local take = item.take
  local right = new_item(item.track, t, pos + len - t, nil)
  if take ~= nil then
    local rtake = reaper.AddTakeToMediaItem(right)
    for k, v in pairs(take) do
      if k ~= "item" and k ~= "notes" then rtake[k] = v end
    end
    rtake.notes = {}
    -- 切った位置のぶんだけソースの中を進む（playrate も効く）
    rtake.D_STARTOFFS = take.D_STARTOFFS + (t - pos) * take.D_PLAYRATE
  end
  item.D_LENGTH = t - pos
  -- 分割点には 10ms のフェードが自動で付く（実測）
  item.D_FADEOUTLEN = 0.01
  right.D_FADEINLEN = 0.01
  right.D_FADEOUTLEN = item.D_FADEOUTLEN
  right.D_VOL = item.D_VOL
  right.B_MUTE = item.B_MUTE
  right.B_LOOPSRC = item.B_LOOPSRC
  return right
end

-- render ---------------------------------------------------------------------
--
-- 実機で測った不便さを写す:
--   * RENDER_FILE は**ディレクトリ**。RENDER_PATTERN が空ならプロジェクト名になる
--   * RENDER_TARGETS は展開後の絶対パスを ';' 区切りで返す。拡張子は足すが二重にはしない
--   * レンダはメインスレッドを占有する（ここでは clock_offset を進めて表現する）

M.state.render = {
  RENDER_FILE = "",
  RENDER_PATTERN = "",
  RENDER_BOUNDSFLAG = 1,
  RENDER_STARTPOS = 0.0,
  RENDER_ENDPOS = 0.0,
  RENDER_ADDTOPROJ = 0,
  RENDER_SETTINGS = 0,
  RENDER_FORMAT = "ZXZhdxgAAQ==",
  RENDER_FORMAT2 = "",
  ext = "wav",          -- プロジェクトのレンダ設定。Python からは分からない
  renders = 0,          -- 実行回数
  last = nil,           -- 直近に書いたファイル
}

function reaper.GetSetProjectInfo(_proj, key, value, is_set)
  local r = M.state.render
  if is_set then r[key] = value end
  return r[key] or 0
end

-- マスタートラック。名前は "Master"（$track がこれに展開される。実測）
function reaper.GetMasterTrack()
  if M.state.master == nil then
    M.state.master = { name = "Master", guid = "{00000000-0000-0000-0000-000000000000}",
                       D_VOL = 1.0, D_PAN = 0.0, B_MUTE = 0, I_SOLO = 0, I_NCHAN = 2,
                       items = {}, fx = {}, sends = {}, selected = false }
  end
  return M.state.master
end

-- レンダマトリクス。番号は**表示上のリージョン番号**（実測）
M.state.region_matrix = {}

function reaper.EnumRegionRenderMatrix(_proj, number, k)
  local row = M.state.region_matrix[number]
  if row == nil then return nil end
  return row[k + 1]
end

function reaper.SetRegionRenderMatrix(_proj, number, tr, flag)
  M.state.region_matrix[number] = M.state.region_matrix[number] or {}
  local row = M.state.region_matrix[number]
  for i, t in ipairs(row) do
    if t == tr then
      if flag < 0 then table.remove(row, i) end
      return
    end
  end
  if flag > 0 then row[#row + 1] = tr end
end

local function bit_set(v, b) return math.floor(v / b) % 2 == 1 end

-- RENDER_SETTINGS が「何を書くか」（REAPER 7.80 実測）:
--   &3: 0 = マスター / 1 = マスター + 選択トラック / 3 = 選択トラック / 2 = 何も書かない
--   &128 = 選択トラックをマスター経由で（&3 と同時に立てると何も書かない）
--   &8 = レンダマトリクス（BOUNDSFLAG 3 のリージョンごとに、割り当てたトラック）
--   名前が重なると全部に -001, -002 … が付く
local function render_jobs()
  local r = M.state.render
  local st = math.floor(r.RENDER_SETTINGS or 0)
  local regions = { false }
  if r.RENDER_BOUNDSFLAG == 3 then
    regions = {}
    for _, m in ipairs(markers_in_order()) do
      if m.isrgn then regions[#regions + 1] = m end
    end
  end
  local selected = {}
  for _, t in ipairs(M.state.tracks) do
    if t.selected then selected[#selected + 1] = t end
  end
  local jobs = {}
  for _, rg in ipairs(regions) do
    local sources = {}
    if bit_set(st, 8) then
      sources = (rg and M.state.region_matrix[rg.number]) or {}
    elseif bit_set(st, 128) then
      if st % 4 == 0 then sources = selected end
    else
      local src = st % 4
      if src == 0 or src == 1 then sources[#sources + 1] = reaper.GetMasterTrack() end
      if src == 1 or src == 3 then
        for _, t in ipairs(selected) do sources[#sources + 1] = t end
      end
    end
    for _, t in ipairs(sources) do jobs[#jobs + 1] = { region = rg or nil, track = t } end
  end
  return jobs
end

local function render_file_list()
  local r = M.state.render
  local dir = r.RENDER_FILE
  if dir == "" then return {} end
  local pattern = r.RENDER_PATTERN
  if pattern == "" then
    -- 空パターンは**プロジェクト名**に落ちる（実測）。指定した場所には何も無い
    pattern = (M.state.project_name or "untitled"):gsub("%.[Rr][Pp][Pp]$", "")
  end
  local jobs = render_jobs()
  local names, count = {}, {}
  for i, job in ipairs(jobs) do
    local name = pattern:gsub("%$region", job.region and job.region.name or "")
    name = name:gsub("%$track", job.track.name or "")
    name = name:gsub("%$project", ((M.state.project_name or ""):gsub("%.[Rr][Pp][Pp]$", "")))
    names[i] = name
    count[name:lower()] = (count[name:lower()] or 0) + 1
  end
  local seq = {}
  local sep = dir:find("\\", 1, true) and "\\" or "/"
  if dir:sub(-1) == "/" or dir:sub(-1) == "\\" then sep = "" end
  local out = {}
  for i, name in ipairs(names) do
    local key = name:lower()
    if count[key] > 1 then
      seq[key] = (seq[key] or 0) + 1
      name = string.format("%s-%03d", name, seq[key])
    end
    if not name:lower():match("%." .. r.ext .. "$") then name = name .. "." .. r.ext end
    out[i] = { path = dir .. sep .. name, job = jobs[i] }
  end
  return out
end

local function render_target()
  local list = render_file_list()
  if #list == 0 then return nil end
  return list[1].path
end

function reaper.GetSetProjectInfo_String(_proj, key, value, is_set)
  local r = M.state.render
  if key == "RENDER_TARGETS" then
    -- 空パターンでは false を返す（レンダ自体は通ってしまうのに。実測）
    if r.RENDER_PATTERN == "" or r.RENDER_FILE == "" then return false, "" end
    local paths = {}
    for _, f in ipairs(render_file_list()) do paths[#paths + 1] = f.path end
    return true, table.concat(paths, ";")
  end
  if key == "PROJECT_NAME" then return true, M.state.project_name or "" end
  if r[key] == nil then return false, "" end
  if is_set then r[key] = value end
  -- " FIG" で始まる形式 = GIF
  if is_set and key == "RENDER_FORMAT" then r.ext = value:sub(1, 5) == "IEZJR" and "gif" or "wav" end
  return true, r[key]
end

function reaper.TimeMap_curFrameRate() return 30.0, false end

--- テスト用: レンダの出力フォーマット（拡張子）を差し替える。
function M.set_render_ext(ext) M.state.render.ext = ext end

local function render_one(path, region)
  local r = M.state.render
  local seconds
  if region then
    seconds = region.rgnend - region.pos
  elseif r.RENDER_BOUNDSFLAG == 0 then
    seconds = r.RENDER_ENDPOS - r.RENDER_STARTPOS
  elseif r.RENDER_BOUNDSFLAG == 2 then
    seconds = M.state.time_selection[2] - M.state.time_selection[1]
  else
    seconds = 0.0
    for _, tr in ipairs(M.state.tracks) do
      for _, item in ipairs(tr.items) do
        local e = item.D_POSITION + item.D_LENGTH
        if e > seconds then seconds = e end
      end
    end
  end
  M.state.files[path:lower()] = { path = path, length = seconds, is_qn = false, typ = "WAVE",
                                   channels = 2, samplerate = 44100 }
  -- 実体も書く。Python 側は「返ってきたこと」ではなく**実在**で成功を判定する
  local f = io.open(path, "wb")
  if f then
    f:write(string.rep(" ", 64))
    f:close()
  end
  r.last = path
  -- レンダ中はメインスレッドが止まる。時計だけ進めて「掛かった」ことにする
  M.state.clock_offset = M.state.clock_offset + seconds * 0.003 + 1.0
end

local function do_render()
  local r = M.state.render
  local list = render_file_list()
  if #list == 0 then return end
  if M.state.on_render then M.state.on_render() end
  for _, f in ipairs(list) do render_one(f.path, f.job.region) end
  r.renders = r.renders + 1
  r.written = (r.written or 0) + #list
end

-- envelope ------------------------------------------------------------------
--
-- 実機で測った不便さを写す:
--   * 音量はフェーダースケーリング（scaling mode 1）。生の値を入れると別物になる
--   * GetEnvelopeName が返すのは**ローカライズされた名前**。キーには使えない
--   * 無いエンベロープは nil。作れるのはアクションだけで、**選択トラックに効く**
--   * InsertEnvelopePoint は挿入順のまま。Envelope_SortPoints を呼ぶまで並ばない
--   * 非表示にしても ACT は 1 のまま（= 見えないのに音が変わる）

local ENV_DEFS = {
  [40406] = { kind = "volume", en = "Volume", localized = "音量",
              tag = "VOLENV2", scaling = 1, defshape = 0, default = 1.0 },
  [40407] = { kind = "pan", en = "Pan", localized = "パン",
              tag = "PANENV2", scaling = 0, defshape = 0, default = 0.0 },
  [40867] = { kind = "mute", en = "Mute", localized = "ミュート",
              tag = "MUTEENV", scaling = 0, defshape = 1, default = 1.0 },
}

-- 実機の 3 点（0dB → 716.21785031261 / -3dB → 652.839 / -6dB → 592.84833599455）に
-- 合わせた近似。**曲線そのものは本物ではない**。テストが依存しているのは
-- 「生の値と違う」「往復する」の 2 つだけ。
local FADER_AT_0DB = 716.21785031261
local FADER_EXP = 0.2736717850458478

function reaper.ScaleToEnvelopeMode(mode, v)
  if mode ~= 1 then return v end
  if v <= 0 then return 0.0 end
  return FADER_AT_0DB * v ^ FADER_EXP
end

function reaper.ScaleFromEnvelopeMode(mode, v)
  if mode ~= 1 then return v end
  if v <= 0 then return 0.0 end
  return (v / FADER_AT_0DB) ^ (1.0 / FADER_EXP)
end

function reaper.CountTrackEnvelopes(tr) return #(tr.envelopes or {}) end
function reaper.GetTrackEnvelope(tr, i) return (tr.envelopes or {})[i + 1] end

function reaper.GetTrackEnvelopeByName(tr, name)
  for _, env in ipairs(tr.envelopes or {}) do
    if env.en:lower() == tostring(name):lower() then return env end
  end
  return nil
end

-- 本物はローカライズされた名前を返す。英語名で引き当てたつもりのコードを炙り出す。
function reaper.GetEnvelopeName(env) return true, env.localized end

function reaper.GetEnvelopeScalingMode(env) return env.scaling end

function reaper.GetEnvelopeStateChunk(env, _str, _isundo)
  return true, string.format(
    "<%s\nEGUID %s\nACT %d -1\nVIS %d 1 1\nLANEHEIGHT 0 0\nARM 1\nDEFSHAPE %d -1 -1\n>\n",
    env.tag, env.guid, env.act, env.vis, env.defshape)
end

-- 書式は実機（REAPER 7.62 / 日本語 UI）で確認した形に揃える:
--   音量 "0.00dB" / パン "50%R" / ミュート "ミュート"（**値 1 だけ英語で "UNMUTE"**）
-- **表示値はローカライズされる。パースしてはいけない**ことを fake でも守らせる。
function reaper.Envelope_FormatValue(env, value)
  local raw = reaper.ScaleFromEnvelopeMode(env.scaling, value)
  if env.fmt then return env.fmt(raw) end
  if env.kind == "volume" then
    if raw <= 0.0000000298 then return "-inf dB" end
    return string.format("%.2fdB", 20.0 * math.log(raw, 10))
  elseif env.kind == "pan" then
    if math.abs(raw) < 1e-9 then return "center" end
    return string.format("%d%%%s", math.floor(math.abs(raw) * 100 + 0.5), raw > 0 and "L" or "R")  -- D_PAN と逆
  end
  return raw < 0.5 and "ミュート" or "UNMUTE"
end

-- 挿入順のまま。**ソートされない**（MIDI_InsertNote と同じ不便さ）
function reaper.InsertEnvelopePoint(env, time, value, shape, tension, selected, _noSort)
  env.points[#env.points + 1] = { time = time, value = value, shape = shape or 0,
                                  tension = tension or 0.0, selected = selected or false }
  return true
end

function reaper.Envelope_SortPoints(env)
  table.sort(env.points, function(a, b) return a.time < b.time end)
  return true
end

function reaper.CountEnvelopePoints(env) return #env.points end

function reaper.GetEnvelopePoint(env, i)
  local p = env.points[i + 1]
  if not p then return false, 0, 0, 0, 0, false end
  return true, p.time, p.value, p.shape, p.tension, p.selected
end

-- [from, to) を消す（実機と同じ半開区間）
function reaper.DeleteEnvelopePointRange(env, from, to)
  local kept = {}
  for _, p in ipairs(env.points) do
    if p.time < from or p.time >= to then kept[#kept + 1] = p end
  end
  env.points = kept
  return true
end

-- FX / センドのエンベロープ（REAPER 7.80 の実測どおり）。
--   * FX は create=false なら無いとき nil。作ると今の**生値**のポイントが 1 個入る
--   * 値は生値（min〜max）。表示は TrackFX_FormatParamValue と一致する
--   * センドは**無くても空の実体が返る**。ACTIVE を立てると今の値のポイントが 1 個入る
function reaper.GetFXEnvelope(tr, j, p, create)
  local inst = tr.fx and tr.fx[j + 1]
  if inst == nil or reaper.TrackFX_GetNumParams(tr, j) <= p then return nil end
  inst.envs = inst.envs or {}
  if inst.envs[p] == nil and create then
    inst.envs[p] = {
      track = tr, kind = "fx", en = "", localized = "", tag = "PARMENV", guid = next_guid(),
      scaling = 0, act = 1, vis = 1, defshape = 0,
      fmt = function(v) return select(2, reaper.TrackFX_FormatParamValue(tr, j, p, v)) end,
      points = { { time = 0.0, value = (reaper.TrackFX_GetParam(tr, j, p)), shape = 0,
                   tension = 0.0, selected = false } },
    }
  end
  return inst.envs[p]
end

local SEND_ENVS = {
  ["<VOLENV"] = { kind = "volume", scaling = 1, defshape = 0, from = "D_VOL" },
  ["<PANENV"] = { kind = "pan", scaling = 0, defshape = 0, from = "D_PAN" },
  ["<MUTEENV"] = { kind = "mute", scaling = 0, defshape = 1 },
}

function M.send_env(s, tag)
  local def = SEND_ENVS[tag]
  if def == nil then return 0 end
  s.envs[tag] = s.envs[tag] or {
    kind = def.kind, en = "", localized = "", tag = "AUX" .. tag:sub(2), guid = next_guid(),
    scaling = def.scaling, act = 0, vis = 0, defshape = def.defshape, points = {},
    initial = function()
      if def.kind == "pan" then return -s.D_PAN end
      return reaper.ScaleToEnvelopeMode(def.scaling, def.from and s[def.from] or 1.0)
    end,
  }
  return s.envs[tag]
end

function reaper.GetSetEnvelopeInfo_String(env, param, value, set)
  local field = ({ ACTIVE = "act", VISIBLE = "vis" })[param]
  if field == nil then return false, "" end
  if set then
    env[field] = tonumber(value)
    if field == "act" and env.act == 1 and #env.points == 0 and env.initial then
      env.points[1] = { time = 0.0, value = env.initial(), shape = env.defshape,
                        tension = 0.0, selected = false }
    end
  end
  return true, tostring(env[field])
end

-- アクションは**選択トラック**に効く。無ければ作り、在れば表示を切り替える。
local function toggle_envelope(def)
  for _, tr in ipairs(M.state.tracks) do
    if tr.selected then
      tr.envelopes = tr.envelopes or {}
      local found = reaper.GetTrackEnvelopeByName(tr, def.en)
      if found then
        found.vis = found.vis == 1 and 0 or 1
      else
        tr.envelopes[#tr.envelopes + 1] = {
          track = tr, kind = def.kind, en = def.en, localized = def.localized,
          tag = def.tag, guid = next_guid(), scaling = def.scaling,
          act = 1, vis = 1, defshape = def.defshape,
          -- 生えた直後は「今のフェーダー値のポイントが 1 個」入っている（実測）
          points = { { time = 0.0,
                       value = reaper.ScaleToEnvelopeMode(def.scaling,
                         def.kind == "volume" and tr.D_VOL
                         or (def.kind == "pan" and -tr.D_PAN or def.default)),
                       shape = def.defshape, tension = 0.0, selected = false } },
        }
      end
    end
  end
end

-- テイクの整理（REAPER 7.80 の実測どおり）。**選択アイテム**に効く。
-- 40131 = 今のテイクだけ残す / 40642 = 同じ位置に展開 / 40643 = 後ろへ順に展開。
-- 展開すると元のアイテムは作り直される。
function M.take_action(cmd)
  for _, tr in ipairs(M.state.tracks) do
    local targets = {}
    for _, it in ipairs(tr.items) do
      if it.B_UISEL == 1 and #it.takes > 1 then targets[#targets + 1] = it end
    end
    for _, it in ipairs(targets) do
      if cmd == 40131 then
        it.takes = { it.take }
      else
        reaper.DeleteTrackMediaItem(tr, it)
        for i, take in ipairs(it.takes) do
          local pos = it.D_POSITION + (cmd == 40643 and (i - 1) * it.D_LENGTH or 0)
          M.new_item(tr, pos, it.D_LENGTH, take)
        end
      end
    end
  end
end

-- テイクの FX。形は TrackFX_* と同じだが、別の関数で、**無いものがある**（REAPER 7.80 で実測）:
-- ReaEQ の帯域（GetEQParam など）と GetInstrument。帯域は名前付き設定で触る。
-- 取り違えを見つけるため、TrackFX_* にテイクを、TakeFX_* にトラックを渡したら落とす。
for _, name in ipairs({
  "GetCount", "GetFXName", "GetFXGUID", "GetEnabled", "SetEnabled", "GetOffline", "SetOffline",
  "Delete", "GetNumParams", "GetParamName", "GetParamIdent", "GetParamNormalized", "SetParamNormalized",
  "GetParam", "SetParam", "FormatParamValueNormalized", "FormatParamValue", "GetFormattedParamValue",
  "GetPreset", "SetPreset", "SetPresetByIndex", "GetPresetIndex", "GetNamedConfigParm", "SetNamedConfigParm",
}) do
  local shared = reaper["TrackFX_" .. name]
  reaper["TakeFX_" .. name] = function(take, ...)
    if take == nil or take.item == nil then error("fake: MediaItem_Take expected (" .. name .. ")") end
    return shared(take, ...)
  end
  reaper["TrackFX_" .. name] = function(tr, ...)
    if tr.item ~= nil then error("fake: MediaTrack expected (" .. name .. ")") end
    return shared(tr, ...)
  end
end
do
  local get, set = reaper.TakeFX_GetNamedConfigParm, reaper.TakeFX_SetNamedConfigParm
  function reaper.TakeFX_GetNamedConfigParm(take, j, name)
    local b = name:match("^BANDTYPE(%d+)$")
    if b then
      local ok = get(take, j, "BANDENABLED" .. b)
      return ok, ok and "8" or ""
    end
    return get(take, j, name)
  end
  function reaper.TakeFX_SetNamedConfigParm(take, j, name, value)
    set(take, j, name, value)
    return false   -- 効いていても false が返る（実測）
  end
  local copy = reaper.TrackFX_CopyToTrack
  function reaper.TakeFX_AddByName(take, name, instantiate)
    return reaper.TrackFX_AddByName(take, name, false, instantiate)
  end
  function reaper.TakeFX_CopyToTake(...) return copy(...) end
end

function reaper.SetOnlyTrackSelected(tr)
  for _, t in ipairs(M.state.tracks) do t.selected = (t == tr) end
end

-- フリーズ（REAPER 7.80 の実測）。**選択トラック**に効く。中身が無いとダイアログで止まるので、
-- fake ではエラーにして「実行してはいけない」ことを確かめる。FX は外れ、アイテムは 1 個になる。
function M.freeze_action(cmd)
  local list, sound = {}, false
  for i, t in ipairs(M.state.tracks) do
    if t.selected then
      list[#list + 1] = t
      if #t.items > 0 or t.I_FOLDERDEPTH == 1 then sound = true end
      for _, s in ipairs(M.state.tracks) do
        for _, one in ipairs(s.sends or {}) do if one.dest == t then sound = true end end
      end
    end
  end
  if cmd == 41644 then
    local any = false
    for _, t in ipairs(list) do
      local kept = table.remove(t.freezes or {})
      if kept then t.items, t.fx, any = kept.items, kept.fx, true end
    end
    if not any then error("fake: modal dialog (nothing to unfreeze!)") end
    return
  end
  if not sound then error("fake: modal dialog (Nothing to render!)") end
  for _, t in ipairs(list) do
    t.freezes = t.freezes or {}
    t.freezes[#t.freezes + 1] = { items = t.items, fx = t.fx, cmd = cmd }
    t.items, t.fx = {}, {}
    local path = M.add_media_file("D:/freeze/" .. t.name .. ".wav", { length = 1.0 })
    M.add_audio_item(t, 0.0, 1.0, path)
  end
end

-- トラックテンプレートを渡すと、今のプロジェクトの**選択トラックの直後**に足される（実測）。
-- 見るのは NAME / ISBUS（フォルダ）/ AUXRECV（テンプレート内の相対番号）だけ。
function reaper.Main_openProject(path)
  if not path:lower():match("%.rtracktemplate$") then error("fake: テンプレート以外は未対応") end
  local fh = io.open(path, "rb")
  if fh == nil then error("fake: modal dialog (no such file)") end
  local text = fh:read("a")
  fh:close()
  local at = #M.state.tracks
  for i, t in ipairs(M.state.tracks) do if t.selected then at = i end end
  local base, recv = at, {}
  for line in text:gmatch("[^\r\n]+") do
    if line:match("^<TRACK") then
      reaper.InsertTrackAtIndex(at, false)
      at = at + 1
    elseif line:match("^NAME ") and at > base then
      M.state.tracks[at].name = line:match('^NAME "(.*)"') or line:match("^NAME (.*)")
    elseif line:match("^ISBUS ") then
      M.state.tracks[at].I_FOLDERDEPTH = tonumber(line:match("^ISBUS %d+ (%-?%d+)"))
    elseif line:match("^AUXRECV ") then
      recv[#recv + 1] = { tonumber(line:match("^AUXRECV (%d+)")), at }
    end
  end
  for _, r in ipairs(recv) do
    reaper.CreateTrackSend(M.state.tracks[base + r[1] + 1], M.state.tracks[r[2]])
  end
  for i, t in ipairs(M.state.tracks) do t.selected = i > base and i <= at end
end

--- テスト用: 背面にある REAPER。全素材がオフラインになる。pref は設定 offlineinact の値。
function M.go_background(pref)
  M.state.offlineinact = pref or "1"
  for _, t in ipairs(M.state.tracks) do
    for _, item in ipairs(t.items) do
      local take = reaper.GetActiveTake(item)
      if take and take.source then take.source.offline = true end
    end
  end
end

function reaper.get_config_var_string(name)
  if name == "offlineinact" then return true, M.state.offlineinact or "0" end
  if name == "projvidw" or name == "projvidh" then return true, tostring(M.state[name] or 0) end
  return false, ""
end

-- 書き出しの瞬間にオフラインだった素材の数を残す（本物はここで黙って無音を書く）
local function count_offline()
  local n = 0
  for _, t in ipairs(M.state.tracks) do
    for _, item in ipairs(t.items) do
      local take = reaper.GetActiveTake(item)
      if take and take.source and take.source.offline then n = n + 1 end
    end
  end
  M.state.offline_at_render = n
end

-- 危険な API がサンドボックスから見えることの確認用（実行はしない）
function reaper.Main_OnCommand(cmd)
  M.state.console[#M.state.console + 1] = "Main_OnCommand:" .. tostring(cmd)
  if cmd == 40101 then
    for _, t in ipairs(M.state.tracks) do
      for _, item in ipairs(t.items) do
        local take = reaper.GetActiveTake(item)
        if take and take.source then take.source.offline = nil end
      end
    end
  end
  if cmd == 42230 or cmd == 41223 or cmd == 40877 then count_offline() end
  if cmd == 40131 or cmd == 40642 or cmd == 40643 then M.take_action(cmd) end
  if cmd == 41223 or cmd == 40877 or cmd == 41644 then M.freeze_action(cmd) end
  local def = ENV_DEFS[cmd]
  if def then toggle_envelope(def) end
  -- 42230 = レンダ（ウィンドウを自動で閉じる版）。41824 は閉じないので使わない
  if cmd == 42230 or cmd == 41824 then do_render() end
end

-- ------------------------------------------------------------------ FX チェーンファイル
--
-- 実測が前提:
--   * TrackFX_AddByName に FXChains/ からの**相対名**（"x.RfxChain" / "sub/x.RfxChain"）を渡すと、
--     中の FX が全部挿さる。返り値は先頭の index。絶対パスや "FXChains/..." は -1
--   * バイパス状態も戻る
--   * **入っていないプラグインは、エラーにならず空の代役が黙って入る**
--     （fx_ident が空文字、パラメータは bypass / wet / delta の 3 つだけ）
--   * GetTrackStateChunk の <FXCHAIN> の中身（SHOW / LASTSEL / DOCKED を除く）がそのままファイルの中身
-- 本物のプラグイン状態は base64 だが、ここでは "PARAMS v1 v2 ..." の 1 行で代用する。
do
  local function standard_params()
    return {
      { name = "バイパス", sym = "bypass", fmt = function(x) return x < 0.5 and "normal" or "バイパス済" end },
      { name = "Wet", sym = "wet", fmt = function(x) return string.format("%.1f %%", x * 100.0) end },
      { name = "デルタ", sym = "delta", fmt = function(x) return x < 0.5 and "normal" or "delta" end },
    }
  end

  local function quoted(s)
    return s:match('^%s*<%u+%s+"([^"]*)"') or s:match("^%s*<%u+%s+(%S+)")
  end

  local function read_chain(path)
    local fh = io.open(path, "rb")
    if fh == nil then return nil end
    local text = fh:read("a")
    fh:close()
    local out, bypass, depth, cur = {}, false, 0, nil
    for line in text:gmatch("[^\r\n]+") do
      local s = line:match("^%s*(.-)%s*$")
      if depth == 0 and s:match("^BYPASS") then
        bypass = s:match("^BYPASS%s+(%d)") == "1"
      elseif s:sub(1, 1) == "<" then
        if depth == 0 then
          cur = { name = quoted(s), bypass = bypass, values = nil }
          out[#out + 1] = cur
        end
        depth = depth + 1
      elseif s == ">" then
        depth = depth - 1
      elseif depth == 1 and cur and s:match("^PARAMS") then
        cur.values = {}
        for v in s:gmatch("%s(%S+)") do cur.values[#cur.values + 1] = tonumber(v) end
      end
    end
    return out
  end

  local add_by_name = reaper.TrackFX_AddByName
  function reaper.TrackFX_AddByName(tr, name, recFX, instantiate)
    if type(name) ~= "string" or not name:lower():match("%.rfxchain$") then
      return add_by_name(tr, name, recFX, instantiate)
    end
    if recFX then return -1 end
    local slashed = name:gsub(string.char(92), "/")
    if slashed:match("^%a:") or slashed:match("^/") or slashed:lower():match("^fxchains/") then
      return -1
    end
    local list = read_chain(__FAKE_RESOURCE_PATH .. "/FXChains/" .. name)
    if list == nil or #list == 0 then return -1 end
    tr.fx = tr.fx or {}
    instantiate = instantiate or -1
    local pos = #tr.fx
    if instantiate <= -1000 then
      pos = -1000 - instantiate
      if pos > #tr.fx then pos = #tr.fx end
    end
    for k, one in ipairs(list) do
      local def = find_plugin(one.name)
      if def == nil then
        def = { name = one.name, ident = "", presets = {}, params = standard_params() }
      end
      local inst = ensure_fx({ name = def.name, def = def, enabled = not one.bypass })
      if one.values then
        for i, v in ipairs(one.values) do inst.values[i] = v end
      end
      table.insert(tr.fx, pos + k, inst)
    end
    return pos
  end

  function reaper.GetMediaItemTake_Item(take) return take.item end

  -- Video Processor のコードを読むのに要るぶんだけ
  function reaper.GetItemStateChunk(item, _str, _isundo)
    local out = { "<ITEM", "<TAKEFX" }
    for _, take in ipairs(item.takes or {}) do
      for j = 0, #(take.fx or {}) - 1 do
        local inst = fx_at(take, j)
        out[#out + 1] = "<VIDEO_EFFECT Video \"\"\n<CODE\n|" .. (inst.code or ""):gsub("\n", "\n|") .. "\n>\n>"
        out[#out + 1] = "FXID " .. inst.guid
      end
    end
    return true, table.concat(out, "\n") .. "\n>\n>\n"
  end

  function reaper.GetTrackStateChunk(tr, _str, _isundo)
    local out = { "<TRACK " .. tr.guid, string.format('NAME "%s"', tr.name or "") }
    -- 入力 FX とアイテムの FX は**拾ってはいけない**ものとして常に置いておく
    out[#out + 1] = "<FXCHAIN_REC"
    out[#out + 1] = "BYPASS 0 0 0"
    out[#out + 1] = '<VST "VST: Input Trap (Test)" "trap.dll" 0 "" 0<>'
    out[#out + 1] = ">"
    out[#out + 1] = "FXID {00000000-0000-0000-0000-00000000REC0}"
    out[#out + 1] = ">"
    if #(tr.fx or {}) > 0 then
      out[#out + 1] = "<FXCHAIN"
      out[#out + 1] = "SHOW 0"
      out[#out + 1] = "LASTSEL 0"
      out[#out + 1] = "DOCKED 0"
      for j = 0, #tr.fx - 1 do
        local inst = fx_at(tr, j)
        out[#out + 1] = string.format("BYPASS %d 0 0", inst.enabled and 0 or 1)
        if inst.def.video then
          out[#out + 1] = "<VIDEO_EFFECT Video \"\"\n<CODE\n|" .. (inst.code or ""):gsub("\n", "\n|") .. "\n>\n>"
          out[#out + 1] = "FXID " .. inst.guid
          goto continue
        end
        out[#out + 1] = string.format('<VST "%s" "%s" 0 "" 0<>', inst.name, inst.def.ident or "")
        local vals = {}
        for i, v in ipairs(inst.values) do vals[i] = string.format("%.6f", v) end
        out[#out + 1] = "  PARAMS " .. table.concat(vals, " ")
        out[#out + 1] = ">"
        if inst.float then out[#out + 1] = "FLOAT 10 20 300 200" end
        out[#out + 1] = "FXID " .. inst.guid
        out[#out + 1] = "WAK 0 0"
        ::continue::
      end
      out[#out + 1] = ">"
    end
    out[#out + 1] = "<ITEM"
    out[#out + 1] = "<TAKEFX"
    out[#out + 1] = "BYPASS 0 0 0"
    out[#out + 1] = '<VST "VST: Take Trap (Test)" "trap.dll" 0 "" 0<>'
    out[#out + 1] = ">"
    out[#out + 1] = ">"
    out[#out + 1] = ">"
    out[#out + 1] = ">"
    return true, table.concat(out, "\n")
  end
end

return M
