-- From the suite root: luajit tests/test_dailybrief.lua
package.path = "koreader/dailybrief.koplugin/?.lua;" .. package.path
local Service = require("dailybrief_service")

-- TLS SAN verification.
local san = {dNSName = {"news.example.org", "*.brief.example.org"}, iPAddress = {"10.0.0.1"}}
assert(Service.matchesHost("NEWS.example.org", san))
assert(Service.matchesHost("api.brief.example.org", san))
assert(Service.matchesHost("10.0.0.1", san))
assert(not Service.matchesHost("brief.example.org", san))
assert(not Service.matchesHost("a.b.brief.example.org", san))
assert(not Service.matchesHost("news.example.org.evil", san))
assert(not Service.matchesHost("news.example.org", nil))

-- Filename & SHA-256 validators.
assert(Service.isValidFilename("Daily-Brief-2026-12-29.epub"))
assert(not Service.isValidFilename("../Daily-Brief-2026-12-29.epub"))
assert(not Service.isValidFilename("Daily-Brief-2026-12-29.txt"))
assert(Service.isValidSHA256(string.rep("a", 64)))
assert(not Service.isValidSHA256(string.rep("A", 64)))
assert(not Service.isValidSHA256("short"))

-- Config validation.
local goodCfg, err = Service.validateConfig({
    url = "https://news.example.org/brief/",
    token = "secret-token-value",
    dir = "/mnt/us/news/",
    keep = 7,
})
assert(goodCfg and not err and goodCfg.url == "https://news.example.org/brief" and goodCfg.dir == "/mnt/us/news")
assert(not Service.validateConfig({url = "http://news.example.org/brief", token = "tok"}))
assert(not Service.validateConfig({url = "https://u:p@news.example.org/brief", token = "tok"}))
assert(not Service.validateConfig({url = "https://news.example.org/brief?a=1", token = "tok"}))
assert(not Service.validateConfig({url = "https://news.example.org/brief", token = "tok", dir = "/etc/news"}))
assert(not Service.validateConfig({url = "https://news.example.org/brief", token = "tok", dir = "/mnt/us/../etc"}))
assert(not Service.validateConfig({url = "https://news.example.org/brief", token = "tok", keep = -1}))

-- Exercise syncOnce end-to-end with a real temp directory and mock HTTP/lfs/json.
local tmpBase = os.tmpname()
os.remove(tmpBase)
assert(os.execute("mkdir -p '" .. tmpBase .. "/news'"))
local newsDir = tmpBase .. "/news"

local function writeFile(path, data)
    local f = assert(io.open(path, "wb"))
    assert(f:write(data))
    assert(f:close())
end

local function readFile(path)
    local f = io.open(path, "rb")
    if not f then return nil end
    local d = f:read("*a")
    f:close()
    return d
end

local function fakeHash(path)
    local data = readFile(path)
    if not data then return nil end
    if data == "EPUB_V1" then return string.rep("1", 64) end
    if data == "EPUB_BAD" then return string.rep("9", 64) end
    return string.rep("0", 64)
end

local stubLFS = {
    attributes = function(path, field)
        local ok = os.execute("test -d '" .. path .. "'")
        if ok == 0 or ok == true then return field == "mode" and "directory" or {mode = "directory"} end
        local okf = os.execute("test -f '" .. path .. "'")
        if okf == 0 or okf == true then return field == "mode" and "file" or {mode = "file"} end
        return nil
    end,
    symlinkattributes = function(path, field)
        local okl = os.execute("test -L '" .. path .. "'")
        if okl == 0 or okl == true then return field == "mode" and "link" or {mode = "link"} end
        local okf = os.execute("test -f '" .. path .. "'")
        if okf == 0 or okf == true then return field == "mode" and "file" or {mode = "file"} end
        return nil
    end,
    mkdir = function(path)
        local ok = os.execute("mkdir -p '" .. path .. "'")
        return ok == 0 or ok == true
    end,
    dir = function(path)
        local p = assert(io.popen("ls -A '" .. path .. "'", "r"))
        local list = {}
        for line in p:lines() do list[#list + 1] = line end
        p:close()
        local i = 0
        return function()
            i = i + 1
            return list[i]
        end
    end,
}

local fakeMeta = nil
local fakeJSON = {
    decode = function(raw)
        assert(raw == "META")
        return fakeMeta
    end,
}

-- Seed 2 old issues and a non-brief file.
writeFile(newsDir .. "/Daily-Brief-2026-12-27.epub", "OLD1")
writeFile(newsDir .. "/Daily-Brief-2026-12-28.epub", "OLD2")
writeFile(newsDir .. "/Other-Book.epub", "BOOK")

local bodyToServe = "EPUB_V1"
local dlCalls = 0
local function mockRequest(url, token, sink)
    assert(token == "tok-123")
    if url:match("/latest%.json$") then
        if not fakeMeta then return 404 end
        assert(sink("META"))
        return 200
    elseif url:match("/issues/Daily%-Brief%-2026%-12%-29%.epub$") then
        dlCalls = dlCalls + 1
        assert(sink(bodyToServe))
        return 200
    end
    return 404
end

local syncCfg = {url = "https://news.example.org/brief", token = "tok-123", dir = newsDir, keep = 2}
local syncOpts = {allowedPrefix = tmpBase .. "/", request = mockRequest, lfs = stubLFS, json = fakeJSON, fileSHA256 = fakeHash}

-- 404 returns up_to_date without error.
local res = Service.syncOnce(syncCfg, syncOpts)
assert(res.status == "up_to_date" and not res.filename and dlCalls == 0)

-- Corrupt checksum must be rejected and leave no temp file or final file.
fakeMeta = {filename = "Daily-Brief-2026-12-29.epub", sha256 = string.rep("1", 64), size = #"EPUB_BAD"}
bodyToServe = "EPUB_BAD"
res = Service.syncOnce(syncCfg, syncOpts)
assert(res.status == "error" and res.error == "Checksum mismatch")
assert(readFile(newsDir .. "/Daily-Brief-2026-12-29.epub") == nil)

-- Good download writes atomically and prunes oldest issue (keep=2 -> 12-29 + 12-28 remain, 12-27 removed).
fakeMeta = {filename = "Daily-Brief-2026-12-29.epub", sha256 = string.rep("1", 64), size = #"EPUB_V1"}
bodyToServe = "EPUB_V1"
res = Service.syncOnce(syncCfg, syncOpts)
assert(res.status == "synced" and res.filename == "Daily-Brief-2026-12-29.epub")
assert(readFile(newsDir .. "/Daily-Brief-2026-12-29.epub") == "EPUB_V1")
assert(readFile(newsDir .. "/Daily-Brief-2026-12-28.epub") == "OLD2")
assert(readFile(newsDir .. "/Daily-Brief-2026-12-27.epub") == nil)
assert(readFile(newsDir .. "/Other-Book.epub") == "BOOK")

-- Second sync sees matching SHA-256 and skips download.
local beforeDl = dlCalls
res = Service.syncOnce(syncCfg, syncOpts)
assert(res.status == "up_to_date" and res.filename == "Daily-Brief-2026-12-29.epub" and dlCalls == beforeDl)

-- Exercise main.lua menu, silent auto-sync vs manual toast, cooldown, and refreshPath.
local shown, refreshed, startCalls, pendingCb = {}, 0, 0, nil
local pluginCfg = {url = "https://news.example.org/brief", token = "tok-123", dir = "/mnt/us/news", keep = 7}
package.loaded.datastorage = {getSettingsDir = function() return "/settings" end}
package.loaded.util = {readFromFile = function(p) return p == "/settings/daily_brief.json" and pluginCfg or nil end}
package.loaded.json = {decode = function(v) return v end}
package.loaded["ui/widget/container/widgetcontainer"] = {extend = function(_, cls) return cls end}
package.loaded["ui/widget/infomessage"] = {new = function(_, spec) return spec end}
package.loaded["ui/network/manager"] = {isConnected = function() return true end}
package.loaded["ui/uimanager"] = {
    show = function(_, w) shown[#shown + 1] = w end,
    nextTick = function(_, fn) fn() end,
}
local terminated = {}
package.loaded["ffi/util"] = {terminateSubProcess = function(pid) terminated[#terminated + 1] = pid end}
Service.start = function(_, cb)
    startCalls = startCalls + 1
    pendingCb = cb
    return 42 + startCalls
end

local Plugin = dofile("koreader/dailybrief.koplugin/main.lua")
local ui = {
    menu = {registerToMainMenu = function() end},
    file_chooser = {refreshPath = function() refreshed = refreshed + 1 end},
}
local plugin = setmetatable({ui = ui}, {__index = Plugin})
plugin:init()
assert(startCalls == 1 and #shown == 0)
-- Auto up_to_date stays silent and sets cooldown.
pendingCb({status = "up_to_date", filename = "Daily-Brief-2026-12-29.epub"})
assert(#shown == 0)
plugin:onNetworkConnected()
assert(startCalls == 1) -- suppressed by cooldown

-- Manual sync bypasses cooldown and refreshes file browser on new issue.
local menu = {}
plugin:addToMainMenu(menu)
assert(menu.dailybrief_sync and menu.dailybrief_sync.text == "Sync Daily Brief")
menu.dailybrief_sync.callback()
assert(startCalls == 2 and shown[#shown].text == "Syncing Daily Brief…")
pendingCb({status = "synced", filename = "Daily-Brief-2026-12-30.epub"})
assert(refreshed == 1 and shown[#shown].text == "Daily Brief synced: Daily-Brief-2026-12-30.epub")

-- Closing widget while worker is active terminates subprocess.
menu.dailybrief_sync.callback()
assert(plugin.worker ~= nil)
plugin:onCloseWidget()
assert(#terminated == 1 and plugin.worker == nil)

os.execute("rm -rf '" .. tmpBase .. "'")
print("daily brief plugin: TLS SAN, checksum, pruning, and KOReader hooks passed")
