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
store.db:close()

local other = Store.open(path, {book = string.rep("b", 64), title = seed.title, author = seed.author, entries = {}})
assert(select(2, other:lookup("case")) == nil and not other:pending())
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
print("book glossary: offline cache, queue and TLS names passed")
