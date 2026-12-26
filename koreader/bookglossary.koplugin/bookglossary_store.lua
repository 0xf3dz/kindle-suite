local SQLite = require("lua-ljsqlite3/init")

local Store = {}
Store.__index = Store

-- Inspect whole UTF-8 characters; preserve case, apostrophes and internal punctuation.
local punctuation = [[.,!?:;()[]{}"'‘’“”«»…—–]] .. "\194\160" -- NBSP
function Store.trim(text)
    local first, last
    for start, char, stop in text:gmatch("()([^\128-\191][\128-\191]*)()") do
        if not char:match("%s") and not punctuation:find(char, 1, true) then
            first, last = first or start, stop - 1
        end
    end
    return first and text:sub(first, last) or ""
end

function Store.context(before, word)
    if not before or before == "" then return word end
    -- Clip from the left, never in the middle of a UTF-8 character.
    local text = before .. (before:match("%s$") and "" or " ") .. word
    return (text:sub(-1500):gsub("^[\128-\191]+", ""))
end

local function indexSeed(seed)
    if type(seed) ~= "table" or type(seed.book) ~= "string" or #seed.book ~= 64
        or not seed.book:match("^[0-9a-f]+$") or type(seed.title) ~= "string"
        or type(seed.author) ~= "string" or type(seed.entries) ~= "table" then return end
    local index = {}
    for _, entry in ipairs(seed.entries) do
        if type(entry) ~= "table" or type(entry.term) ~= "string" or entry.term == ""
            or type(entry.definition) ~= "string" or not entry.definition:find("%S")
            or type(entry.category) ~= "string" or type(entry.aliases) ~= "table" then return end
        index[entry.term] = entry
        for _, alias in ipairs(entry.aliases) do
            if type(alias) ~= "string" then return end
            -- An explicit headword always wins over an alias.
            index[alias] = index[alias] or entry
        end
    end
    return index
end

function Store.open(path, seed)
    local index = indexSeed(seed)
    if not index then return end
    local db = SQLite.open(path)
    -- A non-NULL context means pending. A refresh retains the old definition
    -- until one atomic UPDATE replaces it and removes the queued excerpt.
    db:exec([[
        CREATE TABLE IF NOT EXISTS glossary (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            book TEXT NOT NULL, term TEXT NOT NULL,
            definition TEXT, context TEXT, refresh INTEGER NOT NULL,
            UNIQUE (book, term)
        );
        CREATE INDEX IF NOT EXISTS pending ON glossary(book, id) WHERE context IS NOT NULL;
    ]])
    return setmetatable({db = db, index = index, book = seed.book,
        title = seed.title, author = seed.author}, Store)
end

local function query(db, sql, ...)
    local stmt = db:prepare(sql)
    local row = stmt:bind(...):step()
    stmt:close()
    return row
end

function Store:lookup(word)
    local entry = self.index[word]
    local term = entry and entry.term or word
    local row = query(self.db, "SELECT definition FROM glossary WHERE book = ? AND term = ?", self.book, term)
    if row and row[1] then return term, row[1], "Saved definition" end
    if entry then return term, entry.definition, entry.category end
    return term
end

-- One row per headword. A successful refresh replaces the displayed definition,
-- not the seed's category or aliases. Exclude unanswered requests.
function Store:entries()
    local stmt = self.db:prepare([[SELECT term, definition FROM glossary
        WHERE book = ? AND definition IS NOT NULL]])
    stmt:bind(self.book)
    local saved = {}
    while true do
        local row = stmt:step()
        if not row then break end
        saved[row[1]] = row[2]
    end
    stmt:close()

    local entries = {}
    for term, entry in pairs(self.index) do
        if entry.term == term then
            if saved[term] then
                entries[#entries + 1] = {term = term, aliases = entry.aliases, category = entry.category,
                    definition = saved[term], saved = true}
                saved[term] = nil
            else
                entries[#entries + 1] = entry
            end
        end
    end
    for term, definition in pairs(saved) do
        entries[#entries + 1] = {term = term, aliases = {}, category = "Saved definition",
            definition = definition, saved = true}
    end
    return entries
end

function Store:enqueue(term, context, refresh)
    if refresh then
        -- A fresh id supersedes any in-flight reply for the previous context.
        query(self.db, [[INSERT OR REPLACE INTO glossary(book, term, definition, context, refresh)
            VALUES (?1, ?2, (SELECT definition FROM glossary WHERE book = ?1 AND term = ?2), ?3, 1)]],
            self.book, term, context)
    else
        query(self.db, [[INSERT OR IGNORE INTO glossary(book, term, context, refresh) VALUES (?, ?, ?, 0)]],
            self.book, term, context)
    end
end

function Store:pending(after)
    local row = query(self.db, [[SELECT id, term, context, refresh FROM glossary
        WHERE book = ? AND context IS NOT NULL AND id > ? ORDER BY id LIMIT 1]], self.book, after or 0)
    if row then
        return {id = tonumber(row[1]), term = row[2], context = row[3], refresh = tonumber(row[4]) == 1}
    end
end

function Store:resolve(id, definition)
    query(self.db, [[UPDATE glossary SET definition = ?, context = NULL, refresh = 0
        WHERE book = ? AND id = ? AND context IS NOT NULL]], definition, self.book, id)
    return tonumber(self.db:rowexec("SELECT changes()")) == 1
end

return Store
