-- From the suite root: KOREADER_BASE=/path/to/koreader/base luajit tests/test_bookglossary.lua
-- Use the pinned KOReader checkout's actual LuaJIT SQLite binding and host SQLite.
local base = assert(os.getenv("KOREADER_BASE"), "Set KOREADER_BASE to the KOReader base checkout")
package.path = "koreader/bookglossary.koplugin/?.lua;" .. base .. "/?.lua;" .. base .. "/thirdparty/?.lua;" .. package.path
require("ffi/loadlib")
local Store = require("bookglossary_store")
local Service = require("bookglossary_service")

local seed = {
    book = string.rep("a", 64), title = "Neuromancer", author = "William Gibson",
    entries = {
        {term = "Chatsubo", aliases = {"Chat"}, definition = "A bar.", category = "Location"},
        {term = "Case", aliases = {"Henry"}, definition = "A hacker.", category = "Person"},
        {term = "ICE", aliases = {}, definition = "Security software.", category = "Technology"},
    },
}
local path = os.tmpname()
assert(not Store.open(path, nil))
assert(not Store.open(path, {book = "not-a-book", entries = {}}))
local store = assert(Store.open(path, seed))
local function lookup(text) return store:lookup(Store.trim(text)) end
local term, definition = lookup(" («Chat!») ")
assert(term == "Chatsubo" and definition == "A bar.")
assert(select(2, lookup("“Case,”")) == "A hacker.")
assert(select(2, lookup("case")) == nil)
assert(select(2, lookup("ICE")) == "Security software.")
assert(select(2, lookup("ice")) == nil)
assert(select(2, lookup("Cattubo")) == nil)
assert(not store:pending())

assert(Store.context(nil, "ICE") == "ICE")
assert(Store.context("They found", "ICE") == "They found ICE")
assert(Store.context(string.rep("é", 999), "Case") == string.rep("é", 747) .. " Case")

local uncommon = Store.trim("‘O’Brien’s—deck…’")
assert(uncommon == "O’Brien’s—deck")
store:enqueue(uncommon, "First context", false)
store:enqueue(uncommon, "Later context", false)
store:enqueue("case", "Another term", false)
store.db:close()

store = Store.open(path, seed)
local first = store:pending()
assert(first.term == uncommon and first.context == "First context" and not first.refresh)
local second = store:pending(first.id)
assert(second.term == "case" and not store:pending(second.id))
assert(store:resolve(second.id, "A container."))
assert(store:pending().id == first.id)
assert(store:resolve(first.id, "A console."))
assert(not store:pending())
store.db:close()

store = Store.open(path, seed)
assert(select(2, lookup(uncommon)) == "A console.")
assert(select(2, lookup("case")) == "A container.")
assert(select(2, lookup("Case")) == "A hacker.")
store:enqueue(term, "At the Chat", true)
local earlier = store:pending()
assert(earlier.refresh and earlier.term == "Chatsubo")
assert(store:resolve(earlier.id, "A bar in Chiba."))
assert(select(2, lookup("Chat")) == "A bar in Chiba.")
store:enqueue(term, "A stale request", true)
local stale = store:pending()
store:enqueue(term, "A new context", true)
assert(not store:resolve(stale.id, "Wrong meaning."))
assert(select(2, lookup("Chatsubo")) == "A bar in Chiba.")
store:enqueue("unanswered", "Do not display me", false)
local listed = {}
for _, entry in ipairs(store:entries()) do
    assert(not listed[entry.term])
    listed[entry.term] = entry
end
assert(not listed.Chat and not listed.unanswered)
assert(listed.Chatsubo.definition == "A bar in Chiba." and listed.Chatsubo.saved)
assert(listed.Chatsubo.category == "Location" and listed.Chatsubo.aliases[1] == "Chat")
assert(listed.case.saved and listed.case.definition == "A container.")
assert(not listed.Case.saved and listed.Case.definition == "A hacker.")
local unanswered = store:pending(store:pending().id)
assert(unanswered.term == "unanswered" and store:resolve(unanswered.id, "Now resolved."))
store.db:close()

local other = Store.open(path, {book = string.rep("b", 64), title = seed.title, author = seed.author, entries = {}})
assert(select(2, other:lookup("case")) == nil and not other:pending())
assert(#other:entries() == 0)
other.db:close()
store = Store.open(path, seed)
local queued = store:pending()
assert(queued.refresh and queued.context == "A new context")
assert(store:resolve(queued.id, "A regular haunt."))
assert(select(2, lookup("Chat")) == "A regular haunt." and not store:pending())
store.db:close()
assert(os.remove(path))

local san = {dNSName = {"reader.example.org", "*.books.example.org"}}
assert(Service.matchesHost("READER.example.org", san))
assert(Service.matchesHost("api.books.example.org", san))
assert(not Service.matchesHost("books.example.org", san))
assert(not Service.matchesHost("a.b.books.example.org", san))
assert(not Service.matchesHost("reader.example.org.invalid", san))
assert(not Service.matchesHost("reader.example.org", nil))
-- Exercise main.lua with real file bytes and SQLite, substituting only the reader
-- environment, decoded JSON fixtures and network transport.
local database = os.tmpname()
local book = database .. " 'reader'.epub"
local function replaceBook(bytes)
    local file = assert(io.open(book, "wb"))
    assert(file:write(bytes))
    assert(file:close())
end
-- SHA-256 of abc. The adjacent sidecar stays unchanged throughout the test.
seed.book = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
local config = {url = "https://books.example.org/define", token = "test-token"}
package.loaded.datastorage = {getSettingsDir = function() return "/settings" end}
package.loaded.util = {readFromFile = function(name)
    if name == book .. ".glossary.json" then return seed end
    if name == "/settings/book_glossary.json" then return config end
end}
package.loaded.json = {decode = function(data) return data end}
package.loaded["ui/widget/container/widgetcontainer"] = {extend = function(_, class) return class end}
package.loaded["ui/widget/dictquicklookup"] = {window_list = {}}
package.loaded["ui/widget/infomessage"] = {}
package.loaded["ui/network/manager"] = {isConnected = function() return true end}
package.loaded["ui/trapper"] = {}
package.loaded["ui/uimanager"] = {}
package.loaded["ffi/utf8proc"] = {}
local openStore = Store.open
Store.open = function(_, data) return openStore(database, data) end
local requests = 0
Service.start = function(_, payload)
    requests = requests + 1
    assert(payload.book == seed.book and payload.term == "pending")
end
local Plugin = dofile("koreader/bookglossary.koplugin/main.lua")
local function native(_, word) return "native:" .. word end
local function openReader()
    local dict = {onLookupWord = native, addToDictButtons = function(self, button) self.button = button end}
    local ui = {dictionary = dict, menu = {registerToMainMenu = function() end}}
    local plugin = setmetatable({document = {file = book}, ui = ui}, {__index = Plugin})
    plugin:init()
    return plugin, dict
end

-- Positive control: the correct edition activates the plugin and can retry a job.
replaceBook("abc")
local plugin, dict = openReader()
assert(plugin.store and dict.onLookupWord ~= native and dict.button)
local reader_menu = {}
plugin:addToMainMenu(reader_menu)
assert(reader_menu.bookglossary.text == "Book Glossary" and reader_menu.bookglossary.sorting_hint == "search")
assert(reader_menu.bookglossary_retry.callback)
assert(select(2, plugin.store:lookup("Chat")) == "A bar.")
plugin.store:enqueue("pending", "Original edition context", false)
plugin:onReaderReady()
assert(requests == 1)

-- Neither a known term nor a miss may reach the glossary after replacement.
Store.lookup = function() error("Unexpected glossary lookup for replacement EPUB") end
Store.enqueue = function() error("Unexpected enqueue for replacement EPUB") end
replaceBook("xyz")
plugin:onNetworkConnected()
assert(not plugin.store and dict.onLookupWord == native and requests == 1)
assert(dict:onLookupWord("Chat") == "native:Chat")
assert(dict:onLookupWord("unknown") == "native:unknown")

-- Reopening the replacement must not install hooks or process the old queue.
plugin, dict = openReader()
assert(not plugin.store and dict.onLookupWord == native and not dict.button)
plugin:onReaderReady()
plugin:onNetworkConnected()
plugin:retry()
assert(dict:onLookupWord("Chat") == "native:Chat")
assert(dict:onLookupWord("unknown") == "native:unknown")
assert(requests == 1)

-- A replacement immediately before a lookup must also fall back to native.
replaceBook("abc")
plugin, dict = openReader()
assert(plugin.store and dict.onLookupWord ~= native)
replaceBook("xyz")
assert(dict:onLookupWord("unknown") == "native:unknown")
assert(not plugin.store and dict.onLookupWord == native and requests == 1)
assert(os.remove(book))
assert(os.remove(database))
print("book glossary: offline cache, queue, TLS names and EPUB identity passed")
