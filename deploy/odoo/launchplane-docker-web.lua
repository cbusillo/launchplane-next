local json = require("cjson.safe")

local exec_fields = {
    AttachStdin = true, AttachStdout = true, AttachStderr = true, Cmd = true,
    Container = true, detachKeys = true, Env = true, Privileged = true, Tty = true, User = true, WorkingDir = true,
}

local function allowed_exec(txn)
    local body = txn.sf:req_body()
    local size = tonumber(txn.sf:req_hdr("content-length"))
    if not body or #body ~= size then
        return false
    end
    local command = json.decode(body)
    if type(command) ~= "table" or command.Privileged ~= false or command.AttachStdin ~= false then
        return false
    end
    local name = txn.sf:path():match("/containers/([^/]+)/exec$")
    if command.Container ~= name then
        return false
    end
    for key in pairs(command) do
        if not exec_fields[key] then
            return false
        end
    end
    if name == "launchplane-storage-reader" then
        return type(command.Cmd) == "table" and command.Cmd[1] == "python3"
            and command.Cmd[2] == "/launchplane-zfs.py" and command.Cmd[3] == "zfs" and command.Cmd[4] == "list"
            and (command.Env == nil or command.Env == json.null or (type(command.Env) == "table" and next(command.Env) == nil))
    end
    return true
end

core.register_fetches("launchplane_web_exec", allowed_exec)
