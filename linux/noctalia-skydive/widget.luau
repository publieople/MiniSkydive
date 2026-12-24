--!nonstrict
-- MiniSkydive — Noctalia bar widget.
--
-- Polls the local MiniSkydive daemon for live state. Left click starts the
-- headless daemon when offline and opens the text input popup. Right click
-- stops the daemon. Voice on/off and stop-task live inside the popup.

local BASE = "http://127.0.0.1:8790"
local DAEMON_SCRIPT = "/home/po/projects/miniskydive/linux/skydive-daemon.sh"
local INPUT_SCRIPT = "/home/po/projects/miniskydive/linux/skydive_input.py"

local alive = true
local poll_inflight = false
local action_inflight = false
local current = {
  connected = false,
  live = false,
  busy = false,
  label = "Offline",
  detail = nil,
  transcript = nil,
  provider = nil,
}

local COLORS = {
  live = "#22c55e",
  busy = "#38bdf8",
  paused = "#f59e0b",
  offline = "#94a3b8",
}

local function clip(text, max_chars)
  local s = tostring(text or "")
  if s == "" then
    return ""
  end
  local n = utf8.len(s)
  if not n or n <= max_chars then
    return s
  end
  local offset = utf8.offset(s, max_chars + 1)
  if not offset then
    return s
  end
  return string.sub(s, 1, offset - 1) .. "…"
end

local function apply(data, connected)
  if not connected then
    current = {
      connected = false,
      live = false,
      busy = false,
      label = "Offline",
      detail = nil,
      transcript = nil,
      provider = nil,
    }
  else
    local transcript = data.transcript
    local text = nil
    if type(transcript) == "table" then
      text = transcript.text
    elseif type(transcript) == "string" then
      text = transcript
    end
    current = {
      connected = true,
      live = data.live == true,
      busy = data.busy == true,
      label = tostring(data.label or ""),
      detail = data.detail,
      transcript = text,
      provider = data.provider,
    }
  end

  local glyph, text, color
  if not current.connected then
    glyph = "microphone-off"
    text = "Skydive · 离线"
    color = COLORS.offline
  elseif current.busy then
    glyph = "loader-2"
    text = "Skydive · 处理中"
    color = COLORS.busy
  elseif current.live then
    glyph = "microphone"
    text = "Skydive · 在听"
    color = COLORS.live
  else
    glyph = "player-pause"
    text = "Skydive · 已暂停"
    color = COLORS.paused
  end

  barWidget.setGlyph(glyph)
  barWidget.setGlyphColor(color)
  barWidget.setText(text)
  barWidget.setColor(color)

  local status = current.label ~= "" and current.label or (current.connected and "Connected" or "Offline")
  if current.detail ~= nil and tostring(current.detail) ~= "" then
    status = status .. " · " .. tostring(current.detail)
  end
  if current.busy then
    status = status .. " · 处理中"
  end
  local tip = {
    { key = "状态", value = status },
    { key = "服务", value = current.connected and "127.0.0.1:8790 已连接" or "未运行" },
  }
  if current.provider ~= nil and tostring(current.provider) ~= "" then
    table.insert(tip, { key = "模型", value = tostring(current.provider) })
  end
  if current.transcript ~= nil and tostring(current.transcript) ~= "" then
    table.insert(tip, { key = "最近", value = clip(current.transcript, 70) })
  end
  table.insert(tip, {
    key = "操作",
    value = current.connected and "左键 输入指令 · 右键 停止" or "左键 启动助手",
  })
  barWidget.setTooltip(tip)
end

local function refresh()
  if not alive or poll_inflight then
    return
  end
  poll_inflight = true
  noctalia.http({
    url = BASE .. "/v1/widget",
    method = "GET",
  }, function(resp)
    poll_inflight = false
    if not alive then
      return
    end
    if resp and resp.ok and resp.body then
      local ok, data = pcall(noctalia.json.decode, resp.body)
      if ok and type(data) == "table" and data.ok == true then
        apply(data, data.connected == true)
        return
      end
    end
    apply({}, false)
  end)
end

local function run_daemon(action, on_done)
  if action_inflight then
    return
  end
  action_inflight = true
  noctalia.runAsync({ DAEMON_SCRIPT, action }, function(result)
    action_inflight = false
    if not alive then
      return
    end
    if on_done then
      on_done(result)
    end
    refresh()
  end, 20000)
end

local function toggle_live()
  if action_inflight then
    return
  end
  local target = not (current.connected and current.live)
  action_inflight = true
  noctalia.http({
    url = BASE .. "/v1/live",
    method = "POST",
    headers = { "Content-Type: application/json" },
    body = target and "{\"on\":true}" or "{\"on\":false}",
  }, function(resp)
    action_inflight = false
    if not alive then
      return
    end
    if resp and resp.ok and resp.body then
      local ok, data = pcall(noctalia.json.decode, resp.body)
      if ok and type(data) == "table" and data.ok == true then
        apply(data, data.connected == true)
        return
      end
    end
    refresh()
  end)
end

local function open_input()
  noctalia.runAsync({ "setsid", "-f", "/usr/bin/python3", INPUT_SCRIPT }, function(result)
    if result and result.exitCode and result.exitCode ~= 0 then
      noctalia.notifyError("MiniSkydive 输入浮窗启动失败", clip(result.stderr or "", 160))
    end
  end, 5000)
end

function update()
  noctalia.setUpdateInterval(1000)
  refresh()
end

function onEnable()
  refresh()
end

function onConfigChanged()
  refresh()
end

function onClick()
  if action_inflight then
    return
  end
  if not current.connected then
    run_daemon("start", function(result)
      if result and result.exitCode ~= 0 then
        noctalia.notifyError("MiniSkydive 启动失败", clip(result.stderr or "", 160))
      else
        open_input()
      end
    end)
  else
    open_input()
  end
end

function onRightClick()
  run_daemon("stop", function(result)
    if result and result.exitCode ~= 0 then
      noctalia.notifyError("MiniSkydive 停止失败", clip(result.stderr or "", 160))
    end
  end)
end

function onExit()
  alive = false
end

apply({}, false)
