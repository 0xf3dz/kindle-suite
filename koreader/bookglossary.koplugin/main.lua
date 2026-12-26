local DataStorage = require("datastorage")
local DictQuickLookup = require("ui/widget/dictquicklookup")
local InfoMessage = require("ui/widget/infomessage")
local JSON = require("json")
local NetworkMgr = require("ui/network/manager")
local Trapper = require("ui/trapper")
local UIManager = require("ui/uimanager")
local Utf8Proc = require("ffi/utf8proc")
local WidgetContainer = require("ui/widget/container/widgetcontainer")
local util = require("util")
local Service = require("bookglossary_service")
local Store = require("bookglossary_store")

local BookGlossary = WidgetContainer:extend{ name = "bookglossary", is_doc_only = true }
local settings = DataStorage:getSettingsDir() .. "/book_glossary"

local function readJSON(path)
    local data = util.readFromFile(path)
    if data then
        local ok, value = pcall(JSON.decode, data)
        if ok and type(value) == "table" then return value end
    end
end

local function matchesBook(path, expected)
    if type(expected) ~= "string" or #expected ~= 64 or not expected:match("^[0-9a-f]+$") then
        return false
    end
    -- Hash stdin so filenames cannot be interpreted as options or affect the output.
    -- Require an explicit success marker because LuaJIT may not report the exit status.
    local quoted = "'" .. path:gsub("'", "'\\''") .. "'"
    local pipe = io.popen("sha256sum < " .. quoted .. " && echo OK", "r")
    if not pipe then return false end
    local line, status = pipe:read("*l", "*l")
    pipe:close()
    return status == "OK" and line:match("^([0-9a-f]+)%s") == expected
end

function BookGlossary:verifyBook()
    if not self.store then return false end
    if matchesBook(self.document.file, self.store.book) then return true end
    -- A USB or scp replacement can happen while the reader is still open.
    self:onCloseDocument()
    return false
end

local function notify(text)
    UIManager:show(InfoMessage:new{ text = text, timeout = 2 })
end

local function result(word, definition, source)
    return {word = word, definition = definition, dict = "Book glossary · " .. source}
end

-- Even with fuzzy search off, startSdcv adds lowercase and language variants.
-- Query a single spelling instead and reject any other headwords sdcv returns.
local function exactMatches(dict, word)
    local names, matches = {}, {}
    for _, name in ipairs(dict.enabled_dict_names) do
        if not (dict.doc_disabled_dicts and dict.doc_disabled_dicts[name]) then
            names[#names + 1] = name
        end
    end
    if #names > 0 then
        local _, groups = dict:rawSdcv({word}, names, false, false)
        for _, item in ipairs(groups and groups[1] or {}) do
            if item.word == word then matches[#matches + 1] = item end
        end
    end
    return matches
end

function BookGlossary:enqueue(term, word, highlight, refresh)
    -- KOReader returns (preceding, following). Never include future text.
    local before = highlight and highlight:getSelectedWordContext(60)
    self.store:enqueue(term, Store.context(before, word), refresh)
end

local function eligibleTerm(text)
    return (#text <= 128 or Utf8Proc.count(text) <= 128) and not text:find("%c")
end

function BookGlossary:lookup(dict, word, boxes, highlight, link, on_close)
    local term, definition, source = self.store:lookup(word)
    local eligible = eligibleTerm(word) and (word == term or eligibleTerm(term))
    if eligible and not definition then self:enqueue(term, word, highlight, false) end

    -- A lookup-local receiver keeps KOReader's history, WordLookedUp event,
    -- Vocabulary Builder buttons, markup rendering and highlight cleanup intact.
    local lookup = setmetatable({highlight = highlight or false}, {__index = dict})
    function lookup:startSdcv()
        local items = definition and {result(word, definition, source)} or exactMatches(self, word)
        if #items == 0 then
            items[1] = eligible and result(word, "No exact offline match. Queued for lookup.", "Pending")
                or result(word, "No exact match.", "Offline")
        end
        if eligible then items.glossary_term = term end
        return items
    end
    Trapper:wrap(function()
        -- nil avoids KOReader's early exit when no native dictionary is enabled.
        lookup:stardictLookup(word, nil, false, boxes, link, on_close)
        if eligible and not definition then self:retry() end
    end)
    return true
end

function BookGlossary:retry(after)
    if not self:verifyBook() then return "Book glossary unavailable." end
    if self.worker then return "Glossary lookup in progress." end
    local job = self.store:pending(after)
    if not job then return "No queued glossary lookups for this book." end
    local config = readJSON(settings .. ".json")
    if not config or type(config.url) ~= "string" or not config.url:match("^https://[^%s%c]+$")
        or type(config.token) ~= "string" or not config.token:match("^[^%s%c]+$") then
        return "Queued. Configure HTTPS and a token in settings/book_glossary.json."
    end
    if not NetworkMgr:isConnected() then return "Offline. Glossary lookup queued." end
    self.worker = Service.start(config, {
        book = self.store.book, title = self.store.title, author = self.store.author,
        term = job.term, context = job.context, refresh = job.refresh,
    }, function(definition)
        self.worker = nil
        if not self.store then return end
        if definition and self.store:resolve(job.id, definition) then
            for _, popup in ipairs(DictQuickLookup.window_list) do
                if popup.ui == self.ui and popup.results.glossary_term == job.term then
                    popup.results[1] = result(popup.word, definition, "Saved definition")
                    popup:changeDictionary(1)
                end
            end
        end
        -- Skip failures for this pass; never let a failed request block the queue.
        self:retry(job.id)
    end)
    return self.worker and "Looking up queued terms…" or "Lookup unavailable. Kept in queue."
end

function BookGlossary:init()
    local path = self.document.file
    if not path:lower():match("%.epub$") then return end
    local seed = readJSON(path .. ".glossary.json")
    if not seed or not matchesBook(path, seed.book) then return end
    self.store = Store.open(settings .. ".sqlite3", seed)
    if not self.store then return end
    self.ui.menu:registerToMainMenu(self)
    local dict = self.ui.dictionary
    self.original_lookup = dict.onLookupWord
    dict.onLookupWord = function(receiver, text, sane, ...)
        local word = Store.trim(text or "")
        if word == "" or not self:verifyBook() then
            return self.original_lookup(receiver, text, sane, ...)
        end
        return self:lookup(receiver, word, ...)
    end
    dict:addToDictButtons{
        id = "bookglossary_redefine", text = "Redefine in context", conditional = true,
        show_func = function(popup) return self.store ~= nil and popup.results.glossary_term ~= nil end,
        callback = function(popup)
            if not self:verifyBook() then return end
            self:enqueue(popup.results.glossary_term, popup.word, popup.highlight, true)
            notify(self:retry())
        end,
    }
end

function BookGlossary:addToMainMenu(menu)
    menu.bookglossary = {
        text = "Book Glossary", sorting_hint = "search",
        callback = function()
            if not self:verifyBook() then return notify("Book glossary unavailable.") end
            require("bookglossary_browser").show(self.store, self.ui.vocabbuilder)
        end,
    }
    menu.bookglossary_retry = {
        text = "Retry queued glossary lookups", sorting_hint = "more_tools",
        callback = function() notify(self:retry()) end,
    }
end

function BookGlossary:onNetworkConnected()
    self:retry()
end
BookGlossary.onReaderReady = BookGlossary.onNetworkConnected

function BookGlossary:onCloseDocument()
    if not self.store then return end
    self.ui.dictionary.onLookupWord = self.original_lookup
    if self.worker then require("ffi/util").terminateSubProcess(self.worker) end
    self.store.db:close()
    self.store = nil
end

return BookGlossary
