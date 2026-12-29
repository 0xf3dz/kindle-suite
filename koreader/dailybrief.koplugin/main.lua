local DataStorage = require("datastorage")
local InfoMessage = require("ui/widget/infomessage")
local JSON = require("json")
local NetworkMgr = require("ui/network/manager")
local UIManager = require("ui/uimanager")
local WidgetContainer = require("ui/widget/container/widgetcontainer")
local util = require("util")
local Service = require("dailybrief_service")

local DailyBrief = WidgetContainer:extend{ name = "dailybrief", is_doc_only = false }
local settings_path = DataStorage:getSettingsDir() .. "/daily_brief.json"
local COOLDOWN_SECONDS = 300

local function readJSON(path)
    local data = util.readFromFile(path)
    if data then
        local ok, value = pcall(JSON.decode, data)
        if ok and type(value) == "table" then return value end
    end
end

local function notify(text)
    UIManager:show(InfoMessage:new{ text = text, timeout = 3 })
end

function DailyBrief:init()
    self.ui.menu:registerToMainMenu(self)
    if UIManager.nextTick then
        UIManager:nextTick(function()
            if not self.closed then self:sync(false) end
        end)
    end
end

function DailyBrief:addToMainMenu(menu)
    menu.dailybrief_sync = {
        text = "Sync Daily Brief",
        sorting_hint = "more_tools",
        callback = function() self:sync(true) end,
    }
end

function DailyBrief:sync(manual)
    if self.closed then return end
    if self.worker then
        if manual then notify("Daily Brief sync in progress.") end
        return
    end
    local config = readJSON(settings_path)
    local valid = Service.validateConfig(config)
    if not valid then
        if manual then notify("Configure HTTPS and token in settings/daily_brief.json.") end
        return
    end
    local now = os.time()
    if not manual and self.last_sync_at and (now - self.last_sync_at) < COOLDOWN_SECONDS then
        return
    end
    if not NetworkMgr:isConnected() then
        if manual then notify("Offline. Connect to Wi-Fi to sync Daily Brief.") end
        return
    end
    if manual then notify("Syncing Daily Brief…") end
    self.worker = Service.start(valid, function(res)
        self.worker = nil
        if self.closed then return end
        if res and res.status == "synced" then
            self.last_sync_at = os.time()
            if self.ui and self.ui.file_chooser and self.ui.file_chooser.refreshPath then
                pcall(function() self.ui.file_chooser:refreshPath() end)
            end
            notify("Daily Brief synced: " .. tostring(res.filename))
        elseif res and res.status == "up_to_date" then
            self.last_sync_at = os.time()
            if manual then
                local msg = res.filename
                    and ("Daily Brief is up to date (" .. res.filename .. ").")
                    or "No Daily Brief issues available yet."
                notify(msg)
            end
        elseif manual then
            notify("Daily Brief sync failed: " .. tostring(res and res.error or "unknown error"))
        end
    end)
    if not self.worker and manual then
        notify("Daily Brief sync unavailable.")
    end
end

function DailyBrief:onNetworkConnected()
    self:sync(false)
end

function DailyBrief:onReaderReady()
    self:sync(false)
end

function DailyBrief:stopWorker()
    if self.worker then
        require("ffi/util").terminateSubProcess(self.worker)
        self.worker = nil
    end
end

function DailyBrief:onCloseDocument()
    self:stopWorker()
end

function DailyBrief:onCloseWidget()
    self.closed = true
    self:stopWorker()
end

return DailyBrief
