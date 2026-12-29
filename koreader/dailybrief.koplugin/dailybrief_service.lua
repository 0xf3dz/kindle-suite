local Service = {
    MAX_EPUB_BYTES = 25 * 1024 * 1024,
    MAX_META_BYTES = 4096,
    DEFAULT_DIR = "/mnt/us/news",
    DEFAULT_KEEP = 7,
}

-- The bundled LuaSec verifies the certificate chain but not the hostname.
-- Require a matching SAN before LuaSocket sends even the HTTP headers.
function Service.matchesHost(host, san)
    if not san then return false end
    host = host:lower()
    local ip = host:find(":", 1, true) or host:match("^[%d.]+$")
    local suffix = not ip and host:match("^[^.]+%.(.+%..+)$")
    for _, name in ipairs(san[ip and "iPAddress" or "dNSName"] or {}) do
        name = name:lower()
        if name == host or (suffix and name == "*." .. suffix) then return true end
    end
    return false
end

function Service.isValidFilename(name)
    return type(name) == "string"
        and name:match("^Daily%-Brief%-%d%d%d%d%-%d%d%-%d%d%.epub$") ~= nil
end

function Service.isValidSHA256(hash)
    return type(hash) == "string" and #hash == 64 and hash:match("^[0-9a-f]+$") ~= nil
end

function Service.validateConfig(config, allowedPrefix)
    if type(config) ~= "table" then
        return nil, "Missing daily_brief.json config"
    end
    if type(config.url) ~= "string" then
        return nil, "Missing HTTPS URL"
    end
    local url = config.url:gsub("/+$", "")
    local authority = url:match("^https://([^%s%c/?#]+)")
    if not authority or authority:find("@", 1, true) or not url:match("^https://[^%s%c/?#]+[^%s%c?#]*$") then
        return nil, "Invalid HTTPS URL"
    end
    if type(config.token) ~= "string" or not config.token:match("^[^%s%c]+$") then
        return nil, "Missing bearer token"
    end
    local prefix = allowedPrefix or "/mnt/us/"
    local dir = type(config.dir) == "string" and config.dir ~= "" and config.dir or Service.DEFAULT_DIR
    dir = dir:gsub("/+$", "")
    if dir:sub(1, #prefix) ~= prefix or #dir <= #prefix or dir:find("%c") then
        return nil, "Target directory must live under " .. prefix
    end
    local sub = dir:sub(#prefix + 1)
    for seg in (sub .. "/"):gmatch("([^/]*)/") do
        if seg == "" or seg == "." or seg == ".." or not seg:match("^[a-zA-Z0-9._-]+$") then
            return nil, "Unsafe target directory"
        end
    end
    local keep = config.keep
    if keep == nil then
        keep = Service.DEFAULT_KEEP
    elseif type(keep) ~= "number" or keep < 0 or keep ~= math.floor(keep) then
        return nil, "Invalid keep count"
    end
    return {
        url = url,
        token = config.token,
        dir = dir,
        keep = keep,
    }
end

function Service.fileSHA256(path)
    if type(path) ~= "string" or path == "" then return nil end
    local lfs = require("libs/libkoreader-lfs")
    if lfs.symlinkattributes(path, "mode") ~= "file" then return nil end
    -- Hash stdin so filenames cannot be interpreted as options or affect the output.
    local quoted = "'" .. path:gsub("'", "'\\''") .. "'"
    local pipe = io.popen("sha256sum < " .. quoted .. " && echo OK", "r")
    if not pipe then return nil end
    local line, status = pipe:read("*l", "*l")
    pipe:close()
    if status ~= "OK" or type(line) ~= "string" then return nil end
    return line:match("^([0-9a-f]+)%s")
end

local function ensureDir(path, lfs)
    local cur = path:sub(1, 1) == "/" and "/" or ""
    for part in path:gmatch("[^/]+") do
        cur = (cur == "" or cur == "/") and (cur .. part) or (cur .. "/" .. part)
        local mode = lfs.attributes(cur, "mode")
        if mode == nil then
            local ok, err = lfs.mkdir(cur)
            if not ok and lfs.attributes(cur, "mode") ~= "directory" then
                return nil, err or "mkdir failed"
            end
        elseif mode ~= "directory" then
            return nil, "Path component is not a directory"
        end
    end
    return true
end

function Service.pruneOld(dir, keep, preserveName, lfsOverride)
    if type(keep) ~= "number" or keep <= 0 then return end
    local lfs = lfsOverride or require("libs/libkoreader-lfs")
    local names = {}
    for name in lfs.dir(dir) do
        if Service.isValidFilename(name) then
            local full = dir .. "/" .. name
            if lfs.symlinkattributes(full, "mode") == "file" then
                names[#names + 1] = name
            end
        end
    end
    table.sort(names, function(a, b) return a > b end)
    for i = keep + 1, #names do
        if names[i] ~= preserveName then
            os.remove(dir .. "/" .. names[i])
        end
    end
end

local function defaultRequest(url, token, sink, timeout)
    local http = require("socket.http")
    local https = require("ssl.https")
    if http.PROXY then return nil, "Proxy disabled" end
    local limit = timeout or 45
    http.TIMEOUT = limit -- private to this child process
    https.TIMEOUT = limit
    local tls = https.tcp{
        verify = "peer", cafile = "./data/ca-bundle.crt",
        options = {"all", "no_sslv2", "no_sslv3", "no_tlsv1", "no_tlsv1_1"},
    }
    local ok, status = http.request{
        url = url, method = "GET", redirect = false,
        create = function()
            local conn = tls()
            local connect = conn.connect
            function conn:connect(host, port)
                local cok, cerr = connect(self, host, port)
                if not cok then return nil, cerr end
                local cert = self:getpeercertificate()
                if not cert then return nil, "Missing peer certificate" end
                local san = cert:extensions()["2.5.29.17"]
                if Service.matchesHost(host, san) then return 1 end
                return nil, "Certificate name mismatch"
            end
            return conn
        end,
        headers = {
            ["Authorization"] = "Bearer " .. token,
        },
        sink = sink,
    }
    if not ok then
        return nil, tostring(status or "Request failed")
    end
    return tonumber(status)
end

function Service.syncOnce(config, opts)
    opts = opts or {}
    local cfg, err = Service.validateConfig(config, opts.allowedPrefix)
    if not cfg then
        return {status = "error", error = err}
    end
    local req = opts.request or defaultRequest
    local lfs = opts.lfs or require("libs/libkoreader-lfs")
    local JSON = opts.json or require("json")
    local hashFile = opts.fileSHA256 or Service.fileSHA256

    local metaChunks, metaSize = {}, 0
    local metaStatus, metaErr = req(cfg.url .. "/latest.json", cfg.token, function(chunk)
        if chunk then
            metaSize = metaSize + #chunk
            if metaSize > Service.MAX_META_BYTES then
                return nil, "Oversized metadata response"
            end
            metaChunks[#metaChunks + 1] = chunk
        end
        return 1
    end, 25)
    if metaStatus == 404 then
        return {status = "up_to_date"}
    end
    if metaStatus ~= 200 then
        return {status = "error", error = metaErr or ("HTTP " .. tostring(metaStatus or "error"))}
    end

    local okDec, meta = pcall(JSON.decode, table.concat(metaChunks))
    if not okDec or type(meta) ~= "table"
        or not Service.isValidFilename(meta.filename)
        or not Service.isValidSHA256(meta.sha256)
        or type(meta.size) ~= "number"
        or meta.size < 1
        or meta.size > Service.MAX_EPUB_BYTES
        or meta.size ~= math.floor(meta.size) then
        return {status = "error", error = "Invalid issue metadata"}
    end

    local dirOk, dirErr = ensureDir(cfg.dir, lfs)
    if not dirOk then
        return {status = "error", error = tostring(dirErr)}
    end

    local finalPath = cfg.dir .. "/" .. meta.filename
    local existingMode = lfs.symlinkattributes(finalPath, "mode")
    if existingMode == "file" and hashFile(finalPath) == meta.sha256 then
        Service.pruneOld(cfg.dir, cfg.keep, meta.filename, lfs)
        return {status = "up_to_date", filename = meta.filename}
    elseif existingMode ~= nil and existingMode ~= "file" then
        return {status = "error", error = "Target path is not a regular file"}
    end

    math.randomseed(os.time() + math.floor((os.clock() or 0) * 100000))
    local tmpPath = string.format("%s/.dailybrief-%d-%06d.tmp", cfg.dir, os.time(), math.random(0, 999999))
    local handle, openErr = io.open(tmpPath, "wb")
    if not handle then
        return {status = "error", error = "Cannot open temp file: " .. tostring(openErr)}
    end

    local written = 0
    local writeErr = nil
    local dlStatus, dlErr = req(cfg.url .. "/issues/" .. meta.filename, cfg.token, function(chunk)
        if chunk then
            written = written + #chunk
            if written > meta.size or written > Service.MAX_EPUB_BYTES then
                writeErr = "Oversized EPUB response"
                return nil, writeErr
            end
            local wok, werr = handle:write(chunk)
            if not wok then
                writeErr = tostring(werr or "Disk write failed")
                return nil, writeErr
            end
        end
        return 1
    end, 50)
    handle:close()

    if dlStatus ~= 200 or writeErr or written ~= meta.size then
        os.remove(tmpPath)
        return {status = "error", error = writeErr or dlErr or ("Download failed (" .. tostring(dlStatus or "io") .. ")")}
    end

    if hashFile(tmpPath) ~= meta.sha256 then
        os.remove(tmpPath)
        return {status = "error", error = "Checksum mismatch"}
    end

    local renOk = os.rename(tmpPath, finalPath)
    if not renOk then
        os.remove(tmpPath)
        return {status = "error", error = "Failed to install EPUB"}
    end

    Service.pruneOld(cfg.dir, cfg.keep, meta.filename, lfs)
    return {status = "synced", filename = meta.filename}
end

function Service.start(config, callback)
    local ffiUtil = require("ffi/util")
    local JSON = require("json")
    local time = require("ui/time")
    local UIManager = require("ui/uimanager")
    -- DNS, TLS, download, and hashing all run off the reader thread. Keep the
    -- JSON status reply well below Linux PIPE_BUF so the child exits cleanly.
    local pid, fd = ffiUtil.runInSubProcess(function(_, writer)
        local ok, res = pcall(Service.syncOnce, config)
        local payload = ok and type(res) == "table" and res or {status = "error", error = "Sync crashed"}
        if type(payload.error) == "string" and #payload.error > 200 then
            payload.error = payload.error:sub(1, 200)
        end
        local okEnc, encoded = pcall(JSON.encode, payload)
        if okEnc and type(encoded) == "string" and #encoded <= 2048 then
            ffiUtil.writeToFD(writer, encoded, true)
        end
    end, true)
    if not pid then return end
    local deadline = time.now() + time.s(65)
    local function poll()
        if ffiUtil.isSubProcessDone(pid) then
            local reply = ffiUtil.readAllFromFD(fd)
            local okDec, res = pcall(JSON.decode, reply or "")
            callback(okDec and type(res) == "table" and res or {status = "error", error = "Sync failed"})
            return
        end
        if time.now() > deadline then ffiUtil.terminateSubProcess(pid) end
        UIManager:scheduleIn(0.2, poll)
    end
    UIManager:scheduleIn(0.2, poll)
    return pid
end

return Service
