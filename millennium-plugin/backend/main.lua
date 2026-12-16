-- Steam Prefixes: runs steam-prefixes.py (the same script the systemd timer uses)
-- while Steam is open. The script does all moving, verifying and naming; this
-- backend only starts it in the background and reports what it printed.
local logger     = require("logger")
local millennium = require("millennium")
local json       = require("json")

-- Single-quote for /bin/sh.
local function q(s)
    return "'" .. tostring(s):gsub("'", "'\\''") .. "'"
end

-- Commands for the container itself (mkdir, kill) get the usual system folders.
local PATH_FIX = 'export PATH="${PATH:+$PATH:}/usr/local/bin:/usr/bin:/bin:/run/current-system/sw/bin"; '
local function sh_popen(cmd) return io.popen(PATH_FIX .. cmd, "r") end
local function sh_execute(cmd) return os.execute(PATH_FIX .. cmd) end

local function sh_read(cmd)
    local p = sh_popen(cmd)
    if not p then return "" end
    local out = p:read("*a") or ""
    p:close()
    return out
end

-- Steam (steamrt3) runs its client, and so this plugin, inside a pressure-vessel
-- container. The container has no python3 and its HOME is not your home, so the
-- script is run on your system instead, through the launcher Steam itself uses
-- for games: steam-runtime-launch-client --alongside-steam. Outside a container
-- (older Steam), commands just run here.
local LAUNCH = ""
do
    local found = sh_read([[
if [ -e /run/host ] || [ -n "$container" ]; then
  if command -v steam-runtime-launch-client >/dev/null 2>&1; then
    echo "steam-runtime-launch-client --alongside-steam --"
  elif [ -e /.flatpak-info ] && command -v flatpak-spawn >/dev/null 2>&1; then
    echo "flatpak-spawn --host"
  fi
fi]]):match("[^\n]+")
    if found then LAUNCH = found .. " " end
end

-- Runs first on your system for every command: your real home folder from the
-- user database (Steam sets HOME to ~/.config/steam), a PATH with the usual
-- folders, Steam's runtime variables removed, and the first Python 3.9+ found.
local HOST_PRELUDE = [[
h=$(getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6)
[ -n "$h" ] && [ -d "$h" ] && export HOME="$h"
export PATH="${PATH:+$PATH:}/usr/local/bin:/usr/bin:/bin:/run/current-system/sw/bin:$HOME/.nix-profile/bin:/etc/profiles/per-user/$(id -un)/bin"
unset LD_LIBRARY_PATH LD_PRELOAD PYTHONHOME PYTHONPATH
ok_py() { [ -n "$1" ] && [ -x "$1" ] && "$1" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; }
py=
for p in /usr/bin/python3 /usr/local/bin/python3 /run/current-system/sw/bin/python3 "$HOME/.nix-profile/bin/python3" "/etc/profiles/per-user/$(id -un)/bin/python3" "$(command -v python3 2>/dev/null)"; do
  if ok_py "$p"; then py=$p; break; fi
done
if [ -z "$py" ]; then
  p=$(getent passwd "$(id -u)" | cut -d: -f7)
  p=$("${p:-/bin/sh}" -lc 'command -v python3' </dev/null 2>/dev/null | tail -n 1)
  ok_py "$p" && py=$p
fi
]]

-- A shell command line that runs `body` on your system, with "$@" set to args
-- (already quoted).
local function host_cmd(body, args)
    return LAUNCH .. "/bin/sh -c " .. q(HOST_PRELUDE .. body) .. " prefixio " .. (args or "")
end

local NO_PYTHON = "python3 (3.9 or newer) was not found on your system "
    .. "(looked in /usr/bin, /usr/local/bin, NixOS profiles, PATH and your login shell's PATH). "
    .. "Install Python 3, then press Save or restart Steam."

-- Runs the script with the Python found on your system, or says none was found.
local RUN_PY = [[
if [ -z "$py" ]; then echo "PREFIXIO_NO_PYTHON"; exit 127; fi
exec "$py" "$@"
]]

-- Your home folder as your system sees it; the container's HOME is ~/.config/steam.
local function real_home()
    local h = sh_read("timeout 20 " .. host_cmd('printf "%s\\n" "$HOME"') .. " 2>/dev/null"):match("(/[^\n]*)")
    if h then return h end
    h = sh_read('getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6'):match("(/[^\n]*)")
    if h and not h:find("/%.config/steam$") then return h end
    return os.getenv("HOME") or ""
end

local HOME  = real_home()
local STATE = HOME .. "/.local/state"
local LOG   = STATE .. "/steam-prefixes-plugin.log"
local PID   = STATE .. "/steam-prefixes-plugin.pid"
-- the plugin's own settings (only the script location; the destination lives in the timer's unit)
local CONF  = STATE .. "/steam-prefixes-plugin.json"

local DEFAULTS = {
    dest   = HOME .. "/Games/Prefixes",
    -- where `steam-prefixes.py --install` puts it; an absolute path in the real
    -- home folder, never relative to the Steam folder
    script = HOME .. "/.local/bin/steam-prefixes.py",
}

local function read_conf()
    local f = io.open(CONF, "r")
    if not f then return {} end
    local text = f:read("*a")
    f:close()
    local ok, t = pcall(json.decode, text or "")
    if ok and type(t) == "table" then return t end
    return {}
end

local function setting(key)
    local v = read_conf()[key]
    if type(v) ~= "string" or v == "" then v = DEFAULTS[key] end
    return v
end

-- write to a temporary file, then rename, so a crash never leaves a half-written file
local function set_setting(key, value)
    local t = read_conf()
    t[key] = value
    sh_execute("mkdir -p '" .. STATE:gsub("'", "'\\''") .. "'")
    local tmp = CONF .. ".tmp"
    local f = io.open(tmp, "w")
    if not f then return false end
    f:write(json.encode(t))
    f:close()
    return os.rename(tmp, CONF)
end

local function expand(p)
    if p:sub(1, 2) == "~/" then return HOME .. p:sub(2) end
    return p
end

local function read_file(path)
    local f = io.open(path, "r")
    if not f then return nil end
    local s = f:read("*a")
    f:close()
    return s
end

local function file_exists(path)
    local f = io.open(path, "r")
    if f then f:close() return true end
    return false
end

local function is_running()
    local pid = read_file(PID)
    pid = pid and pid:match("%d+")
    if not pid then return false end
    -- a finished run writes "== exit" last; this also guards against a reused PID
    local log = read_file(LOG) or ""
    if log:find("\n== exit %d+") then return false end
    local r = sh_execute("kill -0 " .. pid .. " 2>/dev/null")
    return r == 0 or r == true
end

local SERVICE = HOME .. "/.config/systemd/user/steam-prefixes.service"

-- The timer's service file is the one place the destination is stored, so the
-- plugin and the timer can't disagree. Returns the dest from its ExecStart line.
local function timer_dest()
    local text = read_file(SERVICE)
    if not text then return nil end
    local line = text:match("\nExecStart=([^\n]*)")
    if not line then return nil end
    -- unit_quote() in the script writes "..." with \\ \" %% $$ escaped
    local args, i = {}, 1
    while true do
        local open = line:find('"', i, true)
        if not open then break end
        local buf, j = {}, open + 1
        while j <= #line do
            local c = line:sub(j, j)
            if c == "\\" then
                buf[#buf + 1] = line:sub(j + 1, j + 1); j = j + 2
            elseif c == '"' then
                break
            else
                buf[#buf + 1] = c; j = j + 1
            end
        end
        local v = table.concat(buf):gsub("%%%%", "%%"):gsub("%$%$", "$")
        args[#args + 1] = v
        i = j + 1
    end
    -- python, script, dest
    return args[3]
end

local function current_dest()
    return timer_dest() or expand(setting("dest"))
end

-- Which Python the script runs with, for the settings page. nil if none.
local python_path
local function find_python()
    if python_path then return python_path end
    local found = sh_read(host_cmd('[ -n "$py" ] && echo "$py"') .. " 2>/dev/null < /dev/null"):match("(/[^\n]*)")
    if found then
        python_path = found
        logger:info("using Python at " .. found)
    end
    return found
end

-- Run the script in the foreground (for --install).
local function run_script(args)
    local script = expand(setting("script"))
    local out = sh_read(host_cmd(RUN_PY, q(script) .. " " .. args)
        .. " 2>&1 < /dev/null; echo \"== exit $?\"")
    local code = tonumber(out:match("== exit (%d+)%s*$") or "1")
    out = out:gsub("\n?== exit %d+%s*$", "")
    if out:find("PREFIXIO_NO_PYTHON") then return false, NO_PYTHON end
    return code == 0, out
end

-- Functions called from the frontend are globals. Millennium passes the
-- frontend's named arguments in alphabetical order, hence the a_, b_ names there.

---Current settings, whether the script was found, and whether the timer is set up.
---@return string
function get_settings()
    local script = setting("script")
    local python = find_python()
    return json.encode({
        dest = current_dest(),
        script = script,
        script_found = file_exists(expand(script)),
        python = python or "",
        python_error = python and "" or NO_PYTHON,
        timer_installed = timer_dest() ~= nil,
    })
end

---Save the script location and the destination. A new destination is applied
---through `steam-prefixes.py <dest> --install`, which points the timer at it too.
---Nothing changes if the script refuses the folder.
---@param dest string
---@param script string
---@return string
function save_settings(dest, script)
    script = (script or ""):match("^%s*(.-)%s*$")
    dest = (dest or ""):match("^%s*(.-)%s*$")
    if script == "" then script = DEFAULTS.script end
    if not file_exists(expand(script)) then
        return json.encode({ ok = false, message = "steam-prefixes.py not found at " .. expand(script) })
    end
    if dest == "" or not (dest:sub(1, 1) == "/" or dest:sub(1, 2) == "~/") then
        return json.encode({ ok = false, message = "Use a full path, like ~/Games/Prefixes" })
    end
    if is_running() then
        return json.encode({ ok = false, message = "A run is in progress. Try again when it finishes." })
    end
    set_setting("script", script)

    local timer = timer_dest()
    if timer and timer == expand(dest) then
        return json.encode({ ok = true, message = "Saved." })
    end
    local ok, out = run_script(q(expand(dest)) .. " --install")
    if not ok then
        return json.encode({ ok = false, message = "Not changed. The script said:\n" .. out })
    end
    set_setting("dest", dest)
    return json.encode({ ok = true, message = out })
end

---Start one pass of steam-prefixes.py in the background.
---skip_json is a JSON list of app IDs Steam reports as running or launching.
---With apply false the script only previews.
---@param skip_json string
---@param apply boolean
---@return string
function start_pass(skip_json, apply)
    apply = apply == true or apply == "true" or apply == 1
    if is_running() then
        return json.encode({ started = false, reason = "a run is already in progress" })
    end
    local script = expand(setting("script"))
    if not file_exists(script) then
        return json.encode({ started = false, reason = "script not found at " .. script })
    end

    if not find_python() then
        logger:info(NO_PYTHON)
        return json.encode({ started = false, reason = NO_PYTHON })
    end

    local ok, skip = pcall(json.decode, skip_json or "[]")
    if not ok or type(skip) ~= "table" then skip = {} end

    local args = { q(script), q(current_dest()) }
    if apply then
        args[#args + 1] = "--apply"
        args[#args + 1] = "--steam-open"
    end
    for _, id in ipairs(skip) do
        local s = tostring(id)
        if s:match("^%d+$") then
            args[#args + 1] = "--skip"
            args[#args + 1] = s
        end
    end

    local cmd = table.concat({
        "mkdir -p", q(STATE), ";",
        "( echo \"== $(date '+%F %T') " .. (apply and "apply" or "preview") .. "\";",
        host_cmd(RUN_PY, table.concat(args, " ")), ";",
        "echo \"== exit $?\" ) >", q(LOG), "2>&1 < /dev/null &",
        "echo $! >", q(PID),
    }, " ")
    sh_execute(cmd)
    logger:info("started steam-prefixes.py (" .. (apply and "apply" or "preview") .. ")")
    return json.encode({ started = true })
end

-- What the plugin's own environment looks like: Steam can run plugins in a
-- container whose /usr is not your system's, so python3 can be missing there
-- even when your terminal has it.
local DIAG = [[
echo "user: $(id -un) ($(id -u))  HOME=$HOME"
echo "PATH=$PATH"
echo "SHELL=$SHELL"
. /etc/os-release 2>/dev/null && echo "os seen by Steam: $PRETTY_NAME"
[ -e /run/host ] && echo "/run/host exists (container)"
[ -e /.flatpak-info ] && echo "/.flatpak-info exists (Flatpak)"
env | grep -E '^(container|PRESSURE_VESSEL[A-Z_]*|STEAM_RUNTIME[A-Z_]*|SNAP|FLATPAK_ID)=' 2>/dev/null
for f in /usr/bin/python3 /usr/local/bin/python3 /run/host/usr/bin/python3 /usr/bin/env /usr/bin/systemd-run /run/host/usr/bin/systemd-run; do
  [ -e "$f" ] && echo "found $f" || echo "missing $f"
done
for c in python3 systemctl systemd-run flatpak-spawn steam-runtime-launch-client; do
  echo "command -v $c: $(command -v $c 2>/dev/null)"
done
echo "/usr/bin/python3 -> $(readlink -f /usr/bin/python3 2>&1)"
echo "/usr/bin/python3 -V: $(env -u LD_LIBRARY_PATH -u LD_PRELOAD -u PYTHONHOME -u PYTHONPATH /usr/bin/python3 -V 2>&1)"
[ -S "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/bus" ] && echo "session bus socket: yes" || echo "session bus socket: no"
]]

---Facts about the environment the plugin runs in, for debugging.
---@return string
function get_diagnostics()
    local here = sh_read("( " .. DIAG .. " ) 2>&1")
    local host = sh_read(host_cmd([[
echo "user: $(id -un)  HOME=$HOME"
. /etc/os-release 2>/dev/null && echo "os: $PRETTY_NAME"
echo "python: ${py:-none found}"
echo "systemctl: $(command -v systemctl)"
]]) .. " 2>&1 < /dev/null")
    return "== inside Steam\n" .. here
        .. "\n== on your system (via " .. (LAUNCH ~= "" and LAUNCH or "no launcher, run directly") .. ")\n" .. host
        .. "\nplugin home: " .. HOME
end

---Whether a run is in progress, and the output of the last one.
---@return string
function get_status()
    local log = (read_file(LOG) or ""):gsub("PREFIXIO_NO_PYTHON", NO_PYTHON)
    return json.encode({ running = is_running(), log = log })
end

local function on_load()
    local ok, version = pcall(millennium.version)
    logger:info("Steam Prefixes loaded, Millennium " .. (ok and tostring(version) or "(unknown version)"))
    millennium.ready()
end

local function on_unload()
    -- A run that is already going finishes on its own; the script is safe to
    -- interrupt anyway, but we never kill it from here.
end

return {
    on_load = on_load,
    on_unload = on_unload,
}
