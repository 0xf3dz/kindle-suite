local Utf8 = require("ffi/utf8proc")
local UIManager = require("ui/uimanager")
local Menu = require("ui/widget/menu")
local TextViewer = require("ui/widget/textviewer")
local InputDialog = require("ui/widget/inputdialog")

local Browser = {}

local function showEntry(entry)
    local details = entry.category
    if entry.saved and entry.category ~= "Saved definition" then
        details = details .. " · Saved definition"
    end
    if #entry.aliases > 0 then
        details = details .. "\nAlso: " .. table.concat(entry.aliases, ", ")
    end
    UIManager:show(TextViewer:new{
        title = entry.term,
        text = details .. "\n\n" .. entry.definition,
    })
end

local function groups(index)
    local items = {}
    for label, rows in pairs(index) do
        items[#items + 1] = {text = label, mandatory = tostring(#rows), sub_item_table = rows}
    end
    table.sort(items, function(a, b) return a.text < b.text end)
    return items
end

local function search(menu, rows)
    local dialog
    dialog = InputDialog:new{
        title = "Search book glossary",
        input_hint = "Term, alias or definition",
        buttons = {{
            {text = "Cancel", id = "close", callback = function() UIManager:close(dialog) end},
            {text = "Search", is_enter_default = true, callback = function()
                local query = Utf8.lowercase(dialog:getInputText():match("^%s*(.-)%s*$"))
                UIManager:close(dialog)
                if query == "" then return end
                local hits = {}
                for _, row in ipairs(rows) do
                    local entry = row.entry
                    if row.key:find(query, 1, true) or Utf8.lowercase(entry.definition):find(query, 1, true)
                        or Utf8.lowercase(table.concat(entry.aliases, "\n")):find(query, 1, true) then
                        hits[#hits + 1] = row
                    end
                end
                if #hits == 0 then
                    hits[1] = {text = "No matches", select_enabled = false, dim = true}
                end
                menu:onMenuSelect{ text = "Search: " .. query, sub_item_table = hits }
            end},
        }},
    }
    UIManager:show(dialog)
    dialog:onShowKeyboard()
end

function Browser.show(store, vocabulary)
    local rows, saved, initials, categories = {}, {}, {}, {}
    for _, entry in ipairs(store:entries()) do
        rows[#rows + 1] = {
            text = entry.term, mandatory = entry.saved and "Saved" or entry.category,
            key = Utf8.lowercase(entry.term), entry = entry,
            callback = function() showEntry(entry) end,
        }
    end
    table.sort(rows, function(a, b)
        if a.key == b.key then return a.text < b.text end
        return a.key < b.key
    end)
    for _, row in ipairs(rows) do
        local initial = Utf8.uppercase_dumb(row.key:match("^.[\128-\191]*"))
        local category = Utf8.lowercase(row.entry.category)
        initials[initial] = initials[initial] or {}
        table.insert(initials[initial], row)
        categories[category] = categories[category] or {}
        table.insert(categories[category], row)
        if row.entry.saved then saved[#saved + 1] = row end
    end
    local menu
    local items = {
        {text = "Search…", callback = function() search(menu, rows) end},
        {text = "A–Z", sub_item_table = groups(initials)},
        {text = "Categories", sub_item_table = groups(categories)},
        {text = "Saved definitions", mandatory = tostring(#saved), sub_item_table = #saved > 0 and saved or nil,
            select_enabled = #saved > 0, dim = #saved == 0},
    }
    if vocabulary then
        items[#items + 1] = {text = "Vocabulary Builder", callback = function() vocabulary:onShowVocabBuilder() end}
    end
    items[#items].separator = true
    for _, row in ipairs(rows) do items[#items + 1] = row end
    menu = Menu:new{
        title = "Book Glossary (" .. #rows .. ")", subtitle = store.title,
        item_table = items, is_borderless = true, is_popout = false,
        close_callback = function() UIManager:close(menu) end,
    }
    UIManager:show(menu)
end

return Browser
