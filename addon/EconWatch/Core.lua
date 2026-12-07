local ADDON, ns = ...

ns.VERSION       = "1.0.0"
ns.MAX_SNAPSHOTS = 1200         -- per item, oldest pruned first
ns.MAX_AGE       = 30 * 86400   -- snapshots older than this are dropped
ns.PREFIX        = "|cff66ccffEconWatch|r: "

local DAY = 86400

local GetItemInfoFn = _G.GetItemInfo or (_G.C_Item and _G.C_Item.GetItemInfo)

--------------------------------------------------------------------------------
-- output
--------------------------------------------------------------------------------

function ns.Print(msg)
    local frame = _G.DEFAULT_CHAT_FRAME
    if frame then frame:AddMessage(ns.PREFIX .. tostring(msg)) end
end

--------------------------------------------------------------------------------
-- time
--------------------------------------------------------------------------------

-- Elapsed time since a timestamp, as a short label: "just now", "14m", "3h", "2d".
function ns.AgeText(stamp)
    if not stamp then return "|cff808080never|r" end
    local age = time() - stamp
    if age < 90 then return "just now" end
    if age < 3600 then return string.format("%dm", math.floor(age / 60)) end
    if age < DAY then return string.format("%dh", math.floor(age / 3600)) end
    return string.format("%dd", math.floor(age / DAY))
end

--------------------------------------------------------------------------------
-- money
--------------------------------------------------------------------------------

-- 13345 -> "1g33s" (compact) or "1g 33s 45c" (full)
function ns.Money(copper, compact)
    copper = math.floor(tonumber(copper) or 0)
    local neg = copper < 0
    copper = math.abs(copper)

    local g = math.floor(copper / 10000)
    local s = math.floor((copper % 10000) / 100)
    local c = copper % 100

    local out
    if compact then
        if g > 0 then
            out = string.format("|cffffd700%d|rg|cffc7c7cf%02d|rs", g, s)
        elseif s > 0 then
            out = string.format("|cffc7c7cf%d|rs|cffeda55f%02d|rc", s, c)
        else
            out = string.format("|cffeda55f%d|rc", c)
        end
    else
        local parts = {}
        if g > 0 then parts[#parts + 1] = string.format("|cffffd700%d|rg", g) end
        if g > 0 or s > 0 then parts[#parts + 1] = string.format("|cffc7c7cf%d|rs", s) end
        parts[#parts + 1] = string.format("|cffeda55f%d|rc", c)
        out = table.concat(parts, " ")
    end

    if neg then out = "-" .. out end
    return out
end

-- "1g33s", "1g", "250", "33s50c" -> copper. A bare number is read as copper.
function ns.ParseMoney(str)
    if not str then return nil end
    str = tostring(str):lower():gsub("%s+", "")
    if str == "" then return nil end

    local total, matched = 0, false
    for num, unit in str:gmatch("(%d+%.?%d*)([gsc])") do
        matched = true
        local n = tonumber(num) or 0
        if unit == "g" then
            total = total + n * 10000
        elseif unit == "s" then
            total = total + n * 100
        else
            total = total + n
        end
    end

    if not matched then
        local n = tonumber(str)
        if n then return math.floor(n) end
        return nil
    end
    return math.floor(total)
end

--------------------------------------------------------------------------------
-- items
--------------------------------------------------------------------------------

-- accepts an itemID, an item link, or a plain item name already on the watchlist
function ns.ResolveItemID(input)
    if not input or input == "" then return nil end

    local asNumber = tonumber(input)
    if asNumber then return math.floor(asNumber) end

    local fromLink = tostring(input):match("item:(%d+)")
    if fromLink then return tonumber(fromLink) end

    -- last resort: match against watched items by name
    local needle = tostring(input):lower()
    local p = ns.Profile()
    if p then
        for itemID in pairs(p.watch) do
            local name = ns.ItemName(itemID)
            if name and name:lower() == needle then return itemID end
        end
        for itemID in pairs(p.watch) do
            local name = ns.ItemName(itemID)
            if name and name:lower():find(needle, 1, true) then return itemID end
        end
    end
    return nil
end

function ns.ItemName(itemID)
    if not GetItemInfoFn then return nil end
    local name = GetItemInfoFn(itemID)
    return name
end

function ns.ItemTexture(itemID)
    if not GetItemInfoFn then return nil end
    local _, _, _, _, _, _, _, _, _, texture = GetItemInfoFn(itemID)
    return texture
end

function ns.ItemLink(itemID)
    if not GetItemInfoFn then return nil end
    local _, link = GetItemInfoFn(itemID)
    return link
end

-- Label used in the UI and in chat. Falls back to the id while the client is
-- still resolving the item, which is normal on a fresh login.
function ns.ItemLabel(itemID)
    return ns.ItemName(itemID) or ("item:" .. tostring(itemID))
end

--------------------------------------------------------------------------------
-- database
--------------------------------------------------------------------------------

local function ProfileKey()
    local realm = (_G.GetRealmName and GetRealmName()) or "Unknown"
    local faction = (_G.UnitFactionGroup and UnitFactionGroup("player")) or "Neutral"
    return realm .. "-" .. tostring(faction)
end

function ns.InitDB()
    if type(_G.EconWatchDB) ~= "table" then _G.EconWatchDB = {} end
    local db = _G.EconWatchDB

    if type(db.profiles) ~= "table" then db.profiles = {} end
    if type(db.settings) ~= "table" then db.settings = {} end

    local s = db.settings
    if s.sortKey == nil then s.sortKey = "change" end
    if s.sortAsc == nil then s.sortAsc = false end
    if s.alertSound == nil then s.alertSound = true end
    if s.tooltip == nil then s.tooltip = true end
    if s.autoScan == nil then s.autoScan = false end
    if s.scanInterval == nil then s.scanInterval = 30 end
    if s.window == nil then s.window = { point = "CENTER", x = 0, y = 0 } end

    local key = ProfileKey()
    if type(db.profiles[key]) ~= "table" then
        db.profiles[key] = { watch = {}, hist = {} }
    end
    local p = db.profiles[key]
    if type(p.watch) ~= "table" then p.watch = {} end
    if type(p.hist) ~= "table" then p.hist = {} end

    ns.profileKey = key
    return p
end

function ns.Profile()
    local db = _G.EconWatchDB
    if not db or not db.profiles or not ns.profileKey then return nil end
    return db.profiles[ns.profileKey]
end

function ns.Settings()
    local db = _G.EconWatchDB
    return db and db.settings or {}
end

--------------------------------------------------------------------------------
-- watchlist
--------------------------------------------------------------------------------

function ns.IsWatched(itemID)
    local p = ns.Profile()
    return p and p.watch[itemID] ~= nil
end

function ns.AddItem(itemID)
    local p = ns.Profile()
    if not p or not itemID then return false end
    if p.watch[itemID] then return false end
    p.watch[itemID] = { added = time() }
    p.hist[itemID] = p.hist[itemID] or {}
    return true
end

function ns.RemoveItem(itemID)
    local p = ns.Profile()
    if not p or not itemID then return false end
    if not p.watch[itemID] then return false end
    p.watch[itemID] = nil
    p.hist[itemID] = nil
    return true
end

function ns.WatchedIDs()
    local p = ns.Profile()
    local out = {}
    if not p then return out end
    for itemID in pairs(p.watch) do out[#out + 1] = itemID end
    table.sort(out)
    return out
end

--------------------------------------------------------------------------------
-- history
--------------------------------------------------------------------------------

-- Records one observation. source is "scan" or "manual", kept so you can tell
-- a real scan from a number you typed in.
function ns.Record(itemID, price, quantity, source)
    local p = ns.Profile()
    if not p or not itemID then return end
    if not price or price <= 0 then return end
    if not p.watch[itemID] then return end

    local hist = p.hist[itemID]
    if type(hist) ~= "table" then
        hist = {}
        p.hist[itemID] = hist
    end

    local now = time()
    local last = hist[#hist]

    -- Collapse repeats: if the previous entry is under 10 minutes old and the
    -- price and quantity are unchanged, just move its timestamp forward rather
    -- than filling the history with identical rows.
    if last and (now - last.t) < 600 and last.p == price and last.q == quantity then
        last.t = now
        return
    end

    hist[#hist + 1] = { t = now, p = price, q = quantity or 0, s = source or "scan" }

    -- Drop anything past the retention window, then enforce the count cap.
    -- History is append-only and chronological, so the stale entries are
    -- always a prefix: count them once and remove that many from the front.
    local cutoff, stale = now - ns.MAX_AGE, 0
    for i = 1, #hist do
        if hist[i].t >= cutoff then break end
        stale = i
    end
    for _ = 1, stale do
        table.remove(hist, 1)
    end

    while #hist > ns.MAX_SNAPSHOTS do
        table.remove(hist, 1)
    end

    ns.CheckAlert(itemID, price)
end

function ns.Latest(itemID)
    local p = ns.Profile()
    if not p then return nil end
    local hist = p.hist[itemID]
    if not hist or #hist == 0 then return nil end
    return hist[#hist]
end

-- The last entry at or before `cutoff`, used as the comparison point for deltas.
local function EntryBefore(hist, cutoff)
    local found
    for i = #hist, 1, -1 do
        if hist[i].t <= cutoff then
            found = hist[i]
            break
        end
    end
    return found
end

-- Percentage change over the last `window` seconds. Returns nil when there is
-- no observation old enough to compare against.
function ns.ChangePct(itemID, window)
    local p = ns.Profile()
    if not p then return nil end
    local hist = p.hist[itemID]
    if not hist or #hist < 2 then return nil end

    local latest = hist[#hist]
    local base = EntryBefore(hist, latest.t - window)
    if not base or base.p == 0 or base == latest then return nil end

    return ((latest.p - base.p) / base.p) * 100
end

-- min, max and simple mean over the last `window` seconds
function ns.Stats(itemID, window)
    local p = ns.Profile()
    if not p then return nil end
    local hist = p.hist[itemID]
    if not hist or #hist == 0 then return nil end

    local cutoff = time() - window
    local lo, hi, sum, n
    for i = 1, #hist do
        local e = hist[i]
        if e.t >= cutoff then
            if not lo or e.p < lo then lo = e.p end
            if not hi or e.p > hi then hi = e.p end
            sum = (sum or 0) + e.p
            n = (n or 0) + 1
        end
    end
    if not n or n == 0 then return nil end
    return { low = lo, high = hi, mean = sum / n, count = n }
end

function ns.ClearHistory(itemID)
    local p = ns.Profile()
    if not p then return end
    if itemID then
        if p.hist[itemID] then p.hist[itemID] = {} end
    else
        for id in pairs(p.hist) do p.hist[id] = {} end
    end
end

--------------------------------------------------------------------------------
-- alerts
--------------------------------------------------------------------------------

function ns.SetAlert(itemID, direction, price)
    local p = ns.Profile()
    if not p or not p.watch[itemID] then return false end
    local w = p.watch[itemID]
    if direction == "below" then
        w.below = price
    elseif direction == "above" then
        w.above = price
    elseif direction == "clear" then
        w.below, w.above = nil, nil
    else
        return false
    end
    w.fired = nil
    return true
end

function ns.CheckAlert(itemID, price)
    local p = ns.Profile()
    if not p then return end
    local w = p.watch[itemID]
    if not w then return end

    local hit, text
    if w.below and price <= w.below then
        hit, text = "below", string.format("%s at %s, under your %s alert",
            ns.ItemLabel(itemID), ns.Money(price, true), ns.Money(w.below, true))
    elseif w.above and price >= w.above then
        hit, text = "above", string.format("%s at %s, over your %s alert",
            ns.ItemLabel(itemID), ns.Money(price, true), ns.Money(w.above, true))
    end

    if not hit then
        w.fired = nil
        return
    end

    -- fire once per crossing rather than on every scan
    if w.fired == hit then return end
    w.fired = hit

    ns.Print("|cffffff00" .. text .. "|r")
    if ns.Settings().alertSound and _G.PlaySound and _G.SOUNDKIT then
        PlaySound(SOUNDKIT.RAID_WARNING)
    end
end

--------------------------------------------------------------------------------
-- tooltip
--------------------------------------------------------------------------------

local function AddTooltipLines(tooltip, itemID)
    if not ns.Settings().tooltip then return end
    if not itemID or not ns.IsWatched(itemID) then return end

    local latest = ns.Latest(itemID)
    if not latest then
        tooltip:AddLine("EconWatch: watched, no price recorded yet", 0.4, 0.8, 1)
        return
    end

    local age = time() - latest.t
    local ageText
    if age < 3600 then
        ageText = string.format("%dm ago", math.max(1, math.floor(age / 60)))
    elseif age < DAY then
        ageText = string.format("%dh ago", math.floor(age / 3600))
    else
        ageText = string.format("%dd ago", math.floor(age / DAY))
    end

    tooltip:AddLine(" ")
    tooltip:AddDoubleLine("EconWatch",
        ns.Money(latest.p, true) .. " |cff808080(" .. ageText .. ")|r",
        0.4, 0.8, 1, 1, 1, 1)

    local d1 = ns.ChangePct(itemID, DAY)
    if d1 then
        local colour = d1 >= 0 and "|cff40d040" or "|cffe05050"
        tooltip:AddDoubleLine("  24h", string.format("%s%+.1f%%|r", colour, d1),
            0.6, 0.6, 0.6, 1, 1, 1)
    end

    local s7 = ns.Stats(itemID, 7 * DAY)
    if s7 and s7.count > 1 then
        tooltip:AddDoubleLine("  7d range",
            ns.Money(s7.low, true) .. " |cff808080-|r " .. ns.Money(s7.high, true),
            0.6, 0.6, 0.6, 1, 1, 1)
    end

    if latest.q and latest.q > 0 then
        tooltip:AddDoubleLine("  listed", tostring(latest.q), 0.6, 0.6, 0.6, 1, 1, 1)
    end
end

ns.AddTooltipLines = AddTooltipLines

local function HookTooltips()
    -- Modern client (10.0+) routes tooltip data through TooltipDataProcessor.
    if _G.TooltipDataProcessor and _G.Enum and Enum.TooltipDataType then
        TooltipDataProcessor.AddTooltipPostCall(Enum.TooltipDataType.Item, function(tooltip, data)
            if not data or not data.id then return end
            if tooltip ~= _G.GameTooltip and tooltip ~= _G.ItemRefTooltip then return end
            AddTooltipLines(tooltip, data.id)
        end)
        return
    end

    -- Older clients: OnTooltipSetItem plus GetItem().
    if _G.GameTooltip and GameTooltip.HookScript then
        GameTooltip:HookScript("OnTooltipSetItem", function(self)
            local _, link = self:GetItem()
            if not link then return end
            local itemID = tonumber(link:match("item:(%d+)"))
            if itemID then AddTooltipLines(self, itemID) end
        end)
    end
end

--------------------------------------------------------------------------------
-- slash commands
--------------------------------------------------------------------------------

local function Usage()
    ns.Print("commands:")
    ns.Print("  |cffffff00/ec|r  open or close the window")
    ns.Print("  |cffffff00/ec add|r <link or id>  watch an item (shift-click to link it)")
    ns.Print("  |cffffff00/ec remove|r <link or id>")
    ns.Print("  |cffffff00/ec list|r  everything you watch, with last price")
    ns.Print("  |cffffff00/ec set|r <item> <price>  record a price by hand, e.g. 1g33s")
    ns.Print("  |cffffff00/ec alert|r <item> below|above <price>")
    ns.Print("  |cffffff00/ec alert|r <item> clear")
    ns.Print("  |cffffff00/ec scan|r  capture watched items from the open auction house")
    ns.Print("  |cffffff00/ec clear|r <item>  wipe that item's history")
    ns.Print("  |cffffff00/ec autoscan|r  scan automatically while the AH is open")
    ns.Print("  |cffffff00/ec interval <min>|r  how often to repeat (0 = off)")
    ns.Print("  |cffffff00/ec tooltip|r  toggle tooltip prices")
    ns.Print("  |cffffff00/ec sound|r  toggle the alert sound")
    ns.Print("  |cffffff00/ec status|r  which capture method is active")
end

-- splits "add |cff...|Hitem:1234::...|h[Dreamfoil]|h|r" into cmd + rest
local function SplitCommand(msg)
    msg = (msg or ""):gsub("^%s+", ""):gsub("%s+$", "")
    local cmd, rest = msg:match("^(%S+)%s*(.*)$")
    return (cmd or ""):lower(), rest or ""
end

-- pulls a trailing price off a string that starts with an item link or id
local function SplitItemAndValue(rest)
    -- item link form
    local link = rest:match("^(|c.-|h|r)")
    if link then
        local tail = rest:sub(#link + 1):gsub("^%s+", "")
        return link, tail
    end
    local first, tail = rest:match("^(%S+)%s*(.*)$")
    return first, tail or ""
end

local function HandleSlash(msg)
    local cmd, rest = SplitCommand(msg)

    if cmd == "" then
        ns.ToggleWindow()

    elseif cmd == "add" then
        local itemID = ns.ResolveItemID(rest)
        if not itemID then
            ns.Print("could not read an item there. Shift-click the item into chat, or give its id.")
            return
        end
        if ns.AddItem(itemID) then
            ns.Print("watching " .. (ns.ItemLink(itemID) or ns.ItemLabel(itemID)))
            ns.RefreshWindow()
        else
            ns.Print("already watching " .. ns.ItemLabel(itemID))
        end

    elseif cmd == "remove" or cmd == "rem" or cmd == "del" then
        local itemID = ns.ResolveItemID(rest)
        if itemID and ns.RemoveItem(itemID) then
            ns.Print("stopped watching " .. ns.ItemLabel(itemID))
            ns.RefreshWindow()
        else
            ns.Print("not on your watchlist.")
        end

    elseif cmd == "list" then
        local ids = ns.WatchedIDs()
        if #ids == 0 then
            ns.Print("watchlist is empty. Add one with /ec add and a shift-clicked item.")
            return
        end
        ns.Print(string.format("%d items:", #ids))
        for _, id in ipairs(ids) do
            local latest = ns.Latest(id)
            local priceText = latest and ns.Money(latest.p, true) or "|cff808080no price yet|r"
            local d = ns.ChangePct(id, DAY)
            local dText = d and string.format("  %s%+.1f%%|r",
                d >= 0 and "|cff40d040" or "|cffe05050", d) or ""
            ns.Print(string.format("  %s  %s%s",
                ns.ItemLink(id) or ns.ItemLabel(id), priceText, dText))
        end

    elseif cmd == "set" then
        local itemPart, valuePart = SplitItemAndValue(rest)
        local itemID = ns.ResolveItemID(itemPart)
        local price = ns.ParseMoney(valuePart)
        if not itemID then
            ns.Print("which item? Shift-click it, or give its id.")
            return
        end
        if not price then
            ns.Print("what price? e.g. 1g33s, 250s, or a bare number for copper.")
            return
        end
        if not ns.IsWatched(itemID) then ns.AddItem(itemID) end
        ns.Record(itemID, price, nil, "manual")
        ns.Print(string.format("recorded %s at %s",
            ns.ItemLink(itemID) or ns.ItemLabel(itemID), ns.Money(price, true)))
        ns.RefreshWindow()

    elseif cmd == "alert" then
        local itemPart, tail = SplitItemAndValue(rest)
        local itemID = ns.ResolveItemID(itemPart)
        if not itemID or not ns.IsWatched(itemID) then
            ns.Print("watch the item first with /ec add.")
            return
        end
        local direction, priceText = tail:match("^(%a+)%s*(.*)$")
        direction = (direction or ""):lower()
        if direction == "clear" then
            ns.SetAlert(itemID, "clear")
            ns.Print("alerts cleared for " .. ns.ItemLabel(itemID))
            return
        end
        local price = ns.ParseMoney(priceText)
        if (direction ~= "below" and direction ~= "above") or not price then
            ns.Print("usage: /ec alert <item> below|above <price>")
            return
        end
        ns.SetAlert(itemID, direction, price)
        ns.Print(string.format("alert set: %s %s %s",
            ns.ItemLabel(itemID), direction, ns.Money(price, true)))

    elseif cmd == "scan" then
        ns.RequestScan()

    elseif cmd == "clear" then
        local itemID = ns.ResolveItemID(rest)
        if itemID then
            ns.ClearHistory(itemID)
            ns.Print("history cleared for " .. ns.ItemLabel(itemID))
            ns.RefreshWindow()
        else
            ns.Print("usage: /ec clear <item>")
        end

    elseif cmd == "tooltip" then
        local s = ns.Settings()
        s.tooltip = not s.tooltip
        ns.Print("tooltip prices " .. (s.tooltip and "on" or "off"))

    elseif cmd == "autoscan" then
        local s = ns.Settings()
        s.autoScan = not s.autoScan
        if s.autoScan then
            local mins = tonumber(s.scanInterval) or 0
            ns.Print("auto-scan |cff40d040on|r: scans on opening the auction house"
                .. (mins > 0
                    and string.format(", then every %d min while it stays open", mins)
                    or ", repeat off"))
            if ns.StartRepeat then ns.StartRepeat() end
        else
            ns.Print("auto-scan off")
            if ns.StopRepeat then ns.StopRepeat() end
        end

    elseif cmd == "interval" then
        local s = ns.Settings()
        local mins = tonumber(rest)
        if not mins then
            ns.Print(string.format("scan interval is %d min. Set with |cffffff00/ec interval <minutes>|r (0 = off)",
                tonumber(s.scanInterval) or 0))
        elseif mins < 0 or mins > 720 then
            ns.Print("pick an interval between 0 and 720 minutes.")
        else
            s.scanInterval = math.floor(mins)
            if s.scanInterval == 0 then
                ns.Print("repeat scan off; auto-scan will still fire once when the AH opens.")
                if ns.StopRepeat then ns.StopRepeat() end
            else
                ns.Print(string.format("repeat scan every %d min while the auction house is open.",
                    s.scanInterval))
                if s.autoScan and ns.StartRepeat then ns.StartRepeat() end
            end
        end

    elseif cmd == "sound" then
        local s = ns.Settings()
        s.alertSound = not s.alertSound
        ns.Print("alert sound " .. (s.alertSound and "on" or "off"))

    elseif cmd == "status" then
        ns.Print("version " .. ns.VERSION .. ", profile " .. tostring(ns.profileKey))
        ns.Print("capture: " .. (ns.CaptureDescription and ns.CaptureDescription() or "unknown"))
        ns.Print(string.format("watching %d items", #ns.WatchedIDs()))

        local s = ns.Settings()
        ns.Print(string.format("auto-scan %s, interval %d min, repeat %s",
            s.autoScan and "on" or "off",
            tonumber(s.scanInterval) or 0,
            (ns.RepeatActive and ns.RepeatActive()) and "running" or "idle"))

        local snaps, oldest = 0, nil
        local p = ns.Profile()
        if p then
            for _, hist in pairs(p.hist) do
                snaps = snaps + #hist
                if hist[1] and (not oldest or hist[1].t < oldest) then oldest = hist[1].t end
            end
        end
        ns.Print(string.format("history: %d snapshots%s", snaps,
            oldest and string.format(", oldest %s old", ns.AgeText and ns.AgeText(oldest) or "?") or ""))

    else
        Usage()
    end
end

--------------------------------------------------------------------------------
-- load
--------------------------------------------------------------------------------

local loader = CreateFrame("Frame")
loader:RegisterEvent("ADDON_LOADED")
loader:RegisterEvent("PLAYER_LOGIN")
loader:SetScript("OnEvent", function(self, event, arg1)
    if event == "ADDON_LOADED" and arg1 == ADDON then
        ns.InitDB()
        HookTooltips()

        _G.SLASH_ECONWATCH1 = "/ec"
        _G.SLASH_ECONWATCH2 = "/econwatch"
        _G.SlashCmdList["ECONWATCH"] = HandleSlash

    elseif event == "PLAYER_LOGIN" then
        if ns.SetupCapture then ns.SetupCapture() end
        if ns.BuildWindow then ns.BuildWindow() end
        ns.Print("loaded. /ec for the window, /ec help for commands.")
    end
end)
