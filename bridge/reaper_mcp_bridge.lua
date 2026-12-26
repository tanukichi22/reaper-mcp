--[[
  reaper_mcp_bridge.lua  --  Reaper MCP bridge

  REAPER 側に常駐する唯一のスクリプト。
  やることは 1 つだけ: mailbox に届いた Lua チャンクを実行して結果を JSON で返す。

  機能追加で **このファイルを更新する必要はない**。
  ツールが増えても、送られてくる Lua チャンクの中身が変わるだけ。

  使い方:
    Actions > Show action list > New action > Load ReaScript... でこのファイルを読み込み、
    実行するとブリッジが起動する（トグル動作。もう一度実行すると停止。REAPER 7.03 より前はダイアログが出る）。
]]

local BRIDGE_VERSION = "0.1.0"
local MAX_PER_TICK = 8 -- 1 tick で処理する最大リクエスト数
local HEARTBEAT_INTERVAL = 1.0 -- 秒
local RESPONSE_RETRY = 30.0 -- 書けなかった応答を書き直し続ける秒数

-------------------------------------------------------------------- paths

local MAILBOX = reaper.GetResourcePath() .. "/reaper_mcp_mailbox"
local REQ_DIR = MAILBOX .. "/req"
local RES_DIR = MAILBOX .. "/res"
local HEARTBEAT = MAILBOX .. "/heartbeat"

local function user_config_dir()
  local os_name = reaper.GetOS()
  if os_name:match("^Win") then
    local appdata = os.getenv("APPDATA")
    if appdata and appdata ~= "" then return appdata .. "/reaper-mcp" end
    return nil
  end
  local home = os.getenv("HOME")
  if not home or home == "" then return nil end
  if os_name:match("^OSX") or os_name:match("^macOS") then
    return home .. "/Library/Application Support/reaper-mcp"
  end
  local xdg = os.getenv("XDG_CONFIG_HOME")
  if xdg and xdg ~= "" then return xdg .. "/reaper-mcp" end
  return home .. "/.config/reaper-mcp"
end

--------------------------------------------------------------------- json

local ARRAY_MT = { __jsontype = "array" }

local ESCAPE = {
  ['"'] = '\\"',
  ["\\"] = "\\\\",
  ["\b"] = "\\b",
  ["\f"] = "\\f",
  ["\n"] = "\\n",
  ["\r"] = "\\r",
  ["\t"] = "\\t",
}

local function esc_char(c)
  return ESCAPE[c] or string.format("\\u%04x", string.byte(c))
end

-- **`%c` を使ってはいけない。**
-- Lua の %c は isctrl() 依存で、UTF-8 の継続バイト 0x80 にも一致してしまう。
-- 「送」(E9 80 81) のような文字が E9  81 に化けて JSON が壊れる。
-- 対象は本物の制御文字 0x00-0x1F だけなので、バイト範囲で明示する。
local function enc_string(s)
  return '"' .. tostring(s):gsub('[\0-\31"\\]', esc_char) .. '"'
end

local function enc_number(v)
  if v ~= v then return "null" end -- NaN
  if v == math.huge or v == -math.huge then return "null" end
  if math.type then
    if math.type(v) == "integer" then return tostring(v) end
  elseif v == math.floor(v) and math.abs(v) < 1e15 then
    return string.format("%d", v)
  end
  return string.format("%.14g", v)
end

local function is_array(t)
  local mt = getmetatable(t)
  if mt and mt.__jsontype == "array" then return true end
  if next(t) == nil then return false end
  local n = 0
  for k in pairs(t) do
    if type(k) ~= "number" then return false end
    n = n + 1
  end
  return n == #t
end

local function encode(v, depth)
  depth = (depth or 0) + 1
  if depth > 64 then error("json: nesting too deep", 0) end
  local t = type(v)
  if v == nil then return "null" end
  if t == "boolean" then return tostring(v) end
  if t == "number" then return enc_number(v) end
  if t == "string" then return enc_string(v) end
  if t == "table" then
    local parts = {}
    if is_array(v) then
      for i = 1, #v do parts[i] = encode(v[i], depth) end
      return "[" .. table.concat(parts, ",") .. "]"
    end
    for k, val in pairs(v) do
      local kt = type(k)
      if kt == "string" or kt == "number" then
        parts[#parts + 1] = enc_string(tostring(k)) .. ":" .. encode(val, depth)
      end
    end
    return "{" .. table.concat(parts, ",") .. "}"
  end
  return enc_string("<" .. t .. ">")
end

--------------------------------------------------------------------- file io

local function read_file(path)
  local f = io.open(path, "rb")
  if not f then return nil end
  local data = f:read("*a")
  f:close()
  return data
end

local function write_file_atomic(path, data)
  local tmp = path .. ".part"
  local f = io.open(tmp, "wb")
  if not f then return false end
  f:write(data)
  f:close()
  os.remove(path)
  return os.rename(tmp, path) and true or false
end

------------------------------------------------------------------- sandbox

-- チャンクに渡す制限環境。io / os.execute / require / package は渡さない。
local SAFE_ENV = {
  reaper = reaper,
  math = math,
  string = string,
  table = table,
  tostring = tostring,
  tonumber = tonumber,
  pairs = pairs,
  ipairs = ipairs,
  next = next,
  type = type,
  select = select,
  error = error,
  assert = assert,
  pcall = pcall,
  xpcall = xpcall,
  rawget = rawget,
  rawset = rawset,
  rawequal = rawequal,
  rawlen = rawlen,
  setmetatable = setmetatable,
  getmetatable = getmetatable,
  unpack = table.unpack or unpack,
  os = { time = os.time, clock = os.clock, date = os.date, getenv = os.getenv },
  -- JSON でオブジェクトではなく配列として出したいテーブルに付けるマーカー
  arr = function(t) return setmetatable(t or {}, ARRAY_MT) end,
}
SAFE_ENV._G = SAFE_ENV

-- チャンクごとに使い捨ての環境を作る。
-- 読み取りは SAFE_ENV に落ちるが、書き込みは使い捨て側に溜まるので、
-- あるチャンクが定義したグローバルが次のチャンクに漏れない。
-- （悪意や事故で `arr` や `reaper` を上書きされても影響が 1 回で閉じる）
local ENV_MT = { __index = SAFE_ENV }

local function execute(code, undo_desc)
  local env = setmetatable({}, ENV_MT)
  env._G = env
  local chunk, cerr = load(code, "=mcp_chunk", "t", env)
  if not chunk then return false, "lua compile error: " .. tostring(cerr) end

  local use_undo = undo_desc ~= nil and undo_desc ~= ""
  if use_undo then reaper.Undo_BeginBlock() end
  local ok, res = pcall(chunk)
  -- エラー時も必ず閉じる。開きっぱなしは undo 履歴を壊す
  if use_undo then reaper.Undo_EndBlock(undo_desc, -1) end

  if not ok then return false, tostring(res) end
  return true, res
end

---------------------------------------------------------------- request loop

-- Windows では、作られたばかりのファイルをウイルス対策やインデクサが一瞬つかむことがあり、
-- その間は読む・消す・置き換えるのどれもが失敗しうる。失敗したら次の周期でやり直す。
local handled = {}   -- 実行したのに消せなかった要求。二度実行しないための印
local unsent = {}    -- 書けなかった応答 { path, body, since }

local function send_response(path, body)
  if not write_file_atomic(path, body) then
    unsent[#unsent + 1] = { path = path, body = body, since = reaper.time_precise() }
  end
end

local function retry_responses()
  if #unsent == 0 then return end
  local rest = {}
  for _, one in ipairs(unsent) do
    if reaper.time_precise() - one.since > RESPONSE_RETRY then
      os.remove(one.path .. ".part")   -- 待っている側はもう居ない
    elseif not write_file_atomic(one.path, one.body) then
      rest[#rest + 1] = one
    end
  end
  unsent = rest
end

local function handle(fname)
  local path = REQ_DIR .. "/" .. fname
  if handled[fname] then
    if os.remove(path) then handled[fname] = nil end
    return
  end
  local data = read_file(path)
  if not data then return end   -- 消さずに残し、次の周期で読む
  if not os.remove(path) then handled[fname] = true end

  local id, undo_desc, code = data:match("^([^\n]*)\n([^\n]*)\n(.*)$")
  if not id then return end
  id = id:gsub("\r$", "")
  undo_desc = undo_desc:gsub("\r$", "")
  if id == "" then return end

  local t0 = reaper.time_precise()
  local ok, res = execute(code, undo_desc)
  local ms = (reaper.time_precise() - t0) * 1000.0

  local body
  if ok then
    local enc_ok, payload = pcall(encode, res)
    if enc_ok then
      body = string.format('{"id":%s,"ok":true,"ms":%s,"result":%s}',
        enc_string(id), enc_number(ms), payload)
    else
      body = string.format('{"id":%s,"ok":false,"ms":%s,"error":%s}',
        enc_string(id), enc_number(ms), enc_string("result not serializable: " .. tostring(payload)))
    end
  else
    body = string.format('{"id":%s,"ok":false,"ms":%s,"error":%s}',
      enc_string(id), enc_number(ms), enc_string(res))
  end

  send_response(RES_DIR .. "/" .. id .. ".res", body)
end

local function pending_requests()
  -- EnumerateFiles はディレクトリ一覧をキャッシュする。
  -- -1 を渡して明示的に破棄しないと、新しいリクエストに気づけない。
  reaper.EnumerateFiles(REQ_DIR, -1)
  local names, i, present = {}, 0, {}
  while true do
    local f = reaper.EnumerateFiles(REQ_DIR, i)
    if not f then break end
    if f:sub(-4) == ".req" then
      names[#names + 1] = f
      present[f] = true
    end
    i = i + 1
  end
  -- Python 側も待つのをやめるときに要求を消す。無くなったものの印は残さない
  for f in pairs(handled) do
    if not present[f] then handled[f] = nil end
  end
  return names
end

------------------------------------------------------------------- lifecycle

local RUN_SECTION = "reaper_mcp_bridge"
local INSTANCE = string.format("%.6f", reaper.time_precise())
local last_heartbeat = 0

local function write_heartbeat()
  write_file_atomic(HEARTBEAT, string.format(
    '{"version":%s,"instance":%s,"time":%s,"reaper":%s,"mailbox":%s}',
    enc_string(BRIDGE_VERSION), enc_string(INSTANCE), enc_number(os.time()),
    enc_string(reaper.GetAppVersion()), enc_string(MAILBOX)))
end

local function process()
  retry_responses()
  local names = pending_requests()
  local n = #names
  if n > MAX_PER_TICK then n = MAX_PER_TICK end
  for i = 1, n do handle(names[i]) end
end

local function tick()
  -- 新しいインスタンスが起動していたら、この古いインスタンスは静かに終了する
  if reaper.GetExtState(RUN_SECTION, "instance") ~= INSTANCE then return end

  process()

  local now = reaper.time_precise()
  if now - last_heartbeat >= HEARTBEAT_INTERVAL then
    write_heartbeat()
    last_heartbeat = now
  end

  reaper.defer(tick)
end

-- アクションとして動いているブリッジをもう一度実行したとき、REAPER は既定で
-- 「ReaScript タスクコントロール」のダイアログを出して止まる。
-- set_action_options(1)（REAPER 7.03+）で「再実行されたら自分を終える」にすると、
-- ダイアログを出さずにトグルとして止まる（atexit で instance と heartbeat も消える）。
-- __startup.lua から dofile したときはスクリプトの主が __startup.lua なので触らない。
local function set_relaunch_stops(script_file)
  if not reaper.set_action_options then return false end
  local name = (script_file or ""):match("[^/\\]+$") or ""
  if name:lower() ~= "reaper_mcp_bridge.lua" then return false end
  reaper.set_action_options(1)
  return true
end

local function main()
  local _, script_file = reaper.get_action_context()
  set_relaunch_stops(script_file)
  reaper.RecursiveCreateDirectory(REQ_DIR, 0)
  reaper.RecursiveCreateDirectory(RES_DIR, 0)

  -- ビーコン: Python 側が mailbox を設定なしで発見するための目印。
  -- ポータブル版 REAPER や複数インストールでも確実に当たる。
  local cfg = user_config_dir()
  if cfg then
    reaper.RecursiveCreateDirectory(cfg, 0)
    write_file_atomic(cfg .. "/mailbox.txt", MAILBOX)
  end

  -- 古い応答ファイルを掃除（前回のクラッシュ残骸）
  for _, dir in ipairs({ REQ_DIR, RES_DIR }) do
    reaper.EnumerateFiles(dir, -1)
    local i = 0
    local stale = {}
    while true do
      local f = reaper.EnumerateFiles(dir, i)
      if not f then break end
      stale[#stale + 1] = f
      i = i + 1
    end
    for _, f in ipairs(stale) do os.remove(dir .. "/" .. f) end
  end

  reaper.SetExtState(RUN_SECTION, "instance", INSTANCE, false)

  local _, _, section_id, cmd_id = reaper.get_action_context()
  if cmd_id ~= 0 then
    reaper.SetToggleCommandState(section_id, cmd_id, 1)
    reaper.RefreshToolbar2(section_id, cmd_id)
  end

  reaper.atexit(function()
    if reaper.GetExtState(RUN_SECTION, "instance") == INSTANCE then
      reaper.DeleteExtState(RUN_SECTION, "instance", false)
      os.remove(HEARTBEAT)
    end
    if cmd_id ~= 0 then
      reaper.SetToggleCommandState(section_id, cmd_id, 0)
      reaper.RefreshToolbar2(section_id, cmd_id)
    end
  end)

  write_heartbeat()
  last_heartbeat = reaper.time_precise()
  reaper.ShowConsoleMsg(string.format(
    "[reaper-mcp] bridge %s started\n  mailbox: %s\n", BRIDGE_VERSION, MAILBOX))

  tick()
end

-- テスト用の seam。
-- REAPER 上では reaper.__mcp_test は常に nil なので、必ず main() が走る。
-- テストからは fake な reaper テーブルを注入して内部関数を直接検証する。
if reaper.__mcp_test then
  return {
    version = BRIDGE_VERSION,
    encode = encode,
    execute = execute,
    handle = handle,
    process = process,
    pending_requests = pending_requests,
    mailbox = MAILBOX,
    req_dir = REQ_DIR,
    res_dir = RES_DIR,
    safe_env = SAFE_ENV,
    set_relaunch_stops = set_relaunch_stops,
  }
end

main()
