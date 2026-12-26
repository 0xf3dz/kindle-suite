local Service = {}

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

local function request(config, payload)
    local http = require("socket.http")
    local https = require("ssl.https")
    local JSON = require("json")
    local ltn12 = require("ltn12")
    if http.PROXY then return end
    https.TIMEOUT = 35 -- private to this child process
    local tls = https.tcp{
        verify = "peer", cafile = "./data/ca-bundle.crt",
        options = {"all", "no_sslv2", "no_sslv3", "no_tlsv1", "no_tlsv1_1"},
    }
    local body = JSON.encode(payload)
    local chunks, size = {}, 0
    local ok, status = http.request{
        url = config.url, method = "POST", redirect = false,
        create = function()
            local conn = tls()
            local connect = conn.connect
            function conn:connect(host, port)
                connect(self, host, port)
                local san = self:getpeercertificate():extensions()["2.5.29.17"]
                if Service.matchesHost(host, san) then return 1 end
                return nil, "Certificate name mismatch"
            end
            return conn
        end,
        headers = {
            ["Authorization"] = "Bearer " .. config.token,
            ["Content-Type"] = "application/json", ["Content-Length"] = #body,
        },
        source = ltn12.source.string(body),
        sink = function(chunk)
            if chunk then
                size = size + #chunk
                if size > 32768 then return nil, "Oversized glossary response" end
                chunks[#chunks + 1] = chunk
            end
            return 1
        end,
    }
    if ok and status == 200 then
        local response = JSON.decode(table.concat(chunks))
        return response.definition
    end
end

function Service.start(config, payload, callback)
    local ffiUtil = require("ffi/util")
    local time = require("ui/time")
    local UIManager = require("ui/uimanager")
    -- DNS, TLS and HTTP all run off the reader thread. Keep the reply within
    -- Linux PIPE_BUF so the child can always exit before the parent reads.
    local pid, fd = ffiUtil.runInSubProcess(function(_, writer)
        local ok, text = pcall(request, config, payload)
        if ok and type(text) == "string" and #text <= 4096 and text:find("%S") then
            ffiUtil.writeToFD(writer, text, true)
        end
    end, true)
    if not pid then return end
    local deadline = time.now() + time.s(45)
    local function poll()
        if ffiUtil.isSubProcessDone(pid) then
            local reply = ffiUtil.readAllFromFD(fd)
            callback(reply ~= "" and reply or nil)
            return
        end
        if time.now() > deadline then ffiUtil.terminateSubProcess(pid) end
        UIManager:scheduleIn(0.2, poll)
    end
    UIManager:scheduleIn(0.2, poll)
    return pid
end

return Service
