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
local shown, closed, search_input = {}, {}, ""
package.loaded["ui/widget/infomessage"] = {new = function(_, spec)
    spec.kind = "InfoMessage"
    return spec
end}
package.loaded["ui/widget/menu"] = {new = function(_, spec)
    spec.kind = "Menu"
    function spec:onMenuSelect(item) self.selected = item end
    return spec
end}
package.loaded["ui/widget/textviewer"] = {new = function(_, spec)
    spec.kind = "TextViewer"
    return spec
end}
package.loaded["ui/widget/inputdialog"] = {new = function(_, spec)
    spec.kind = "InputDialog"
    function spec:getInputText() return search_input end
    function spec:onShowKeyboard() self.keyboard_shown = true end
    return spec
end}
package.loaded["ui/network/manager"] = {isConnected = function() return true end}
package.loaded["ui/trapper"] = {}
package.loaded["ui/uimanager"] = {
    show = function(_, widget) shown[#shown + 1] = widget end,
    close = function(_, widget) closed[#closed + 1] = widget end,
}
local ok_utf8 = pcall(require, "ffi/utf8proc")
if not ok_utf8 then
    package.loaded["ffi/utf8proc"] = {
        lowercase = string.lower,
        uppercase_dumb = string.upper,
        count = function(text)
            local _, n = text:gsub("[^\128-\191]", "")
            return n
        end,
    }
end
local openStore = Store.open
Store.open = function(_, data) return openStore(database, data) end
local requests = 0
Service.start = function(_, payload)
    requests = requests + 1
    assert(payload.book == seed.book and payload.term == "pending")
end
local Plugin = dofile("koreader/bookglossary.koplugin/main.lua")
local function native(_, word) return "native:" .. word end
local function openReader(vocabbuilder)
    local dict = {onLookupWord = native, addToDictButtons = function(self, button) self.button = button end}
    local ui = {dictionary = dict, menu = {registerToMainMenu = function() end}, vocabbuilder = vocabbuilder}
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

-- Exercise Browser.show with empty saved definitions and no Vocabulary Builder.
reader_menu.bookglossary.callback()
local menu = shown[#shown]
assert(menu.kind == "Menu" and menu.title == "Book Glossary (3)" and menu.subtitle == "Neuromancer")
assert(menu.is_borderless == true and menu.is_popout == false and type(menu.close_callback) == "function")
assert(#menu.item_table == 7)
assert(menu.item_table[1].text == "Search…")
assert(menu.item_table[2].text == "A–Z" and #menu.item_table[2].sub_item_table == 2)
assert(menu.item_table[2].sub_item_table[1].text == "C" and menu.item_table[2].sub_item_table[1].mandatory == "2")
assert(menu.item_table[2].sub_item_table[2].text == "I" and menu.item_table[2].sub_item_table[2].mandatory == "1")
assert(menu.item_table[3].text == "Categories" and #menu.item_table[3].sub_item_table == 3)
assert(menu.item_table[3].sub_item_table[1].text == "location" and menu.item_table[3].sub_item_table[1].mandatory == "1")
assert(menu.item_table[3].sub_item_table[2].text == "person" and menu.item_table[3].sub_item_table[2].mandatory == "1")
assert(menu.item_table[3].sub_item_table[3].text == "technology" and menu.item_table[3].sub_item_table[3].mandatory == "1")
local empty_saved = menu.item_table[4]
assert(empty_saved.text == "Saved definitions" and empty_saved.mandatory == "0")
assert(empty_saved.sub_item_table == nil and empty_saved.select_enabled == false and empty_saved.dim == true)
assert(empty_saved.separator == true)
assert(menu.item_table[5].text == "Case" and menu.item_table[5].mandatory == "Person")
assert(menu.item_table[6].text == "Chatsubo" and menu.item_table[6].mandatory == "Location")
assert(menu.item_table[7].text == "ICE" and menu.item_table[7].mandatory == "Technology")
local before_closed = #closed
menu.close_callback()
assert(#closed == before_closed + 1 and closed[#closed] == menu)

-- Populate saved definitions (refreshed seed, standalone, and multi-byte) and Vocabulary Builder.
plugin.store:enqueue("Chatsubo", "At the Chat", true)
assert(plugin.store:resolve(plugin.store:pending().id, "A bar in Chiba."))
plugin.store:enqueue("case", "Lowercase term", false)
assert(plugin.store:resolve(plugin.store:pending().id, "A container."))
plugin.store:enqueue("Éclair", "A pastry context", false)
assert(plugin.store:resolve(plugin.store:pending().id, "A pastry."))
plugin.store:enqueue("pending", "Original edition context", false)
plugin:onReaderReady()
assert(requests == 1)

local vocab_opened = 0
plugin.ui.vocabbuilder = {onShowVocabBuilder = function() vocab_opened = vocab_opened + 1 end}
reader_menu.bookglossary.callback()
menu = shown[#shown]
assert(menu.kind == "Menu" and menu.title == "Book Glossary (5)" and menu.subtitle == "Neuromancer")
assert(menu.is_borderless == true and menu.is_popout == false and #menu.item_table == 10)
local az = menu.item_table[2].sub_item_table
assert(#az == 3 and az[1].text == "C" and az[1].mandatory == "3")
assert(az[1].sub_item_table[1].text == "Case" and az[1].sub_item_table[2].text == "case"
    and az[1].sub_item_table[3].text == "Chatsubo")
assert(az[2].text == "I" and az[2].mandatory == "1" and az[3].text == "É" and az[3].mandatory == "1")
local cats = menu.item_table[3].sub_item_table
assert(#cats == 4 and cats[1].text == "location" and cats[2].text == "person")
assert(cats[3].text == "saved definition" and cats[3].mandatory == "2" and cats[4].text == "technology")
local saved_item = menu.item_table[4]
assert(saved_item.text == "Saved definitions" and saved_item.mandatory == "3")
assert(#saved_item.sub_item_table == 3 and saved_item.select_enabled == true and saved_item.dim == false)
assert(not saved_item.separator)
local vocab_item = menu.item_table[5]
assert(vocab_item.text == "Vocabulary Builder" and vocab_item.separator == true)
vocab_item.callback()
assert(vocab_opened == 1)
assert(menu.item_table[6].text == "Case" and menu.item_table[6].mandatory == "Person")
assert(menu.item_table[7].text == "case" and menu.item_table[7].mandatory == "Saved")
assert(menu.item_table[8].text == "Chatsubo" and menu.item_table[8].mandatory == "Saved")
assert(menu.item_table[9].text == "ICE" and menu.item_table[9].mandatory == "Technology")
assert(menu.item_table[10].text == "Éclair" and menu.item_table[10].mandatory == "Saved")

-- Entry display formatting across seed, saved-only, refreshed, and alias-free entries.
menu.item_table[6].callback()
assert(shown[#shown].kind == "TextViewer" and shown[#shown].title == "Case"
    and shown[#shown].text == "Person\nAlso: Henry\n\nA hacker.")
menu.item_table[7].callback()
assert(shown[#shown].kind == "TextViewer" and shown[#shown].title == "case"
    and shown[#shown].text == "Saved definition\n\nA container.")
menu.item_table[8].callback()
assert(shown[#shown].kind == "TextViewer" and shown[#shown].title == "Chatsubo"
    and shown[#shown].text == "Location · Saved definition\nAlso: Chat\n\nA bar in Chiba.")
menu.item_table[9].callback()
assert(shown[#shown].kind == "TextViewer" and shown[#shown].title == "ICE"
    and shown[#shown].text == "Technology\n\nSecurity software.")

-- Offline search across terms, aliases, definitions, plain punctuation, cancel, and empty queries.
local function runSearch(query, cancel)
    menu.selected = nil
    search_input = query
    menu.item_table[1].callback()
    local dialog = shown[#shown]
    assert(dialog.kind == "InputDialog" and dialog.keyboard_shown)
    assert(dialog.buttons[1][1].text == "Cancel" and dialog.buttons[1][2].text == "Search")
    local closed_count = #closed
    dialog.buttons[1][cancel and 1 or 2].callback()
    assert(#closed == closed_count + 1 and closed[#closed] == dialog)
    return menu.selected
end
assert(runSearch("ICE", true) == nil)
assert(runSearch("   ", false) == nil)
local hit = runSearch("  ICE  ", false)
assert(hit.text == "Search: ice" and #hit.sub_item_table == 1 and hit.sub_item_table[1].text == "ICE")
hit = runSearch("HENRY", false)
assert(hit.text == "Search: henry" and #hit.sub_item_table == 1 and hit.sub_item_table[1].text == "Case")
hit = runSearch("cHaT", false)
assert(hit.text == "Search: chat" and #hit.sub_item_table == 1 and hit.sub_item_table[1].text == "Chatsubo")
hit = runSearch("chiba.", false)
assert(hit.text == "Search: chiba." and #hit.sub_item_table == 1 and hit.sub_item_table[1].text == "Chatsubo")
if ok_utf8 then
    hit = runSearch("éclair", false)
    assert(hit.text == "Search: éclair" and #hit.sub_item_table == 1 and hit.sub_item_table[1].text == "Éclair")
end
hit = runSearch("bar.", false)
assert(hit.text == "Search: bar." and #hit.sub_item_table == 1)
assert(hit.sub_item_table[1].text == "No matches" and hit.sub_item_table[1].select_enabled == false
    and hit.sub_item_table[1].dim == true)
before_closed = #closed
menu.close_callback()
assert(#closed == before_closed + 1 and closed[#closed] == menu)

-- Neither a known term nor a miss may reach the glossary after replacement.
Store.lookup = function() error("Unexpected glossary lookup for replacement EPUB") end
Store.enqueue = function() error("Unexpected enqueue for replacement EPUB") end
replaceBook("xyz")
plugin:onNetworkConnected()
assert(not plugin.store and dict.onLookupWord == native and requests == 1)
assert(dict:onLookupWord("Chat") == "native:Chat")
assert(dict:onLookupWord("unknown") == "native:unknown")
local before_shown = #shown
reader_menu.bookglossary.callback()
assert(#shown == before_shown + 1 and shown[#shown].kind == "InfoMessage")
assert(shown[#shown].text == "Book glossary unavailable.")

-- Reopening the replacement must not install hooks or process the old queue.
plugin, dict = openReader()
assert(not plugin.store and dict.onLookupWord == native and not dict.button)
plugin:onReaderReady()
plugin:onNetworkConnected()
plugin:retry()
assert(dict:onLookupWord("Chat") == "native:Chat")
assert(dict:onLookupWord("unknown") == "native:unknown")
assert(requests == 1)

-- A replacement immediately before opening the browser must reject and notify.
replaceBook("abc")
plugin, dict = openReader()
assert(plugin.store and dict.onLookupWord ~= native)
local replaced_menu = {}
plugin:addToMainMenu(replaced_menu)
replaceBook("xyz")
before_shown = #shown
replaced_menu.bookglossary.callback()
assert(#shown == before_shown + 1 and shown[#shown].kind == "InfoMessage")
assert(shown[#shown].text == "Book glossary unavailable.")
assert(not plugin.store and dict.onLookupWord == native and requests == 1)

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
