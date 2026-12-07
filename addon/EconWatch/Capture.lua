local ADDON, ns = ...

--------------------------------------------------------------------------------
-- Capture layer.
--
-- Two auction house APIs exist across WoW clients and the sources disagree on
-- which one Forever ships. Rather than bet on either, this detects what is
-- actually present at login:
--
--   "modern"  C_AuctionHouse (8.3+ style). Per-item search queries.
--   "classic" QueryAuctionItems. Page queries gated by CanSendAuctionQuery.
--   "none"    neither. The addon still works; prices come from /ec set.
--
-- Either way the rest of the addon only ever sees ns.Record().
--------------------------------------------------------------------------------

local mode = "none"

local queue    = {}     -- itemIDs waiting to be queried
local pending  = nil    -- itemID currently out for a reply
local scanning = false
local captured = 0

local QUERY_GAP = 0.35      -- seconds between queries, keeps us well under
                            -- the modern 100-per-minute search limit
local TIMEOUT   = 5         -- give up on a silent item and move on

local frame = CreateFrame("Frame")

--------------------------------------------------------------------------------
-- detection
--------------------------------------------------------------------------------

local function DetectMode()
    if _G.C_AuctionHouse and _G.C_AuctionHouse.SendSearchQuery then
        return "modern"
    elseif _G.QueryAuctionItems and _G.CanSendAuctionQuery then
        return "classic"
    end
    return "none"
end

function ns.CaptureDescription()
    if mode == "modern" then
        return "C_AuctionHouse (modern API), automatic on scan"
    elseif mode == "classic" then
        return "QueryAuctionItems (classic API), automatic on scan"
    end
    return "none detected — use |cffffff00/ec set|r to record prices by hand"
end

function ns.CaptureMode() return mode end

--------------------------------------------------------------------------------
-- queue
--------------------------------------------------------------------------------

local function FinishScan()
    scanning = false
    pending  = nil
    queue    = {}
    if captured > 0 then
        ns.Print(string.format("scan done, %d item%s updated.",
            captured, captured == 1 and "" or "s"))
    else
        ns.Print("scan done, nothing found for your watched items.")
    end
    captured = 0
    ns.RefreshWindow()
end

local Step  -- forward declaration

local function Advance()
    pending = nil
    if #queue > 0 then
        C_Timer.After(QUERY_GAP, Step)
    else
        FinishScan()
    end
end

--------------------------------------------------------------------------------
-- modern: C_AuctionHouse
--------------------------------------------------------------------------------

-- A pcall around MakeItemKey returns (false, "message") on failure, and the
-- message is truthy, so the result has to be checked rather than or'd.
local function ItemKeyFor(itemID)
    local AH = _G.C_AuctionHouse
    if AH and AH.MakeItemKey then
        local ok, key = pcall(AH.MakeItemKey, itemID)
        if ok and type(key) == "table" then return key end
    end
    return { itemID = itemID, itemLevel = 0, itemSuffix = 0, battlePetSpeciesID = 0 }
end

local function ModernQuery(itemID)
    local AH = _G.C_AuctionHouse
    local itemKey = ItemKeyFor(itemID)

    local sorts = {}
    local ok = pcall(AH.SendSearchQuery, itemKey, sorts, true)
    if not ok then
        -- some builds want (itemKey, sorts) only
        pcall(AH.SendSearchQuery, itemKey, sorts)
    end
end

-- Reads whichever result set the client populated for this item.
local function ModernCollect(itemID)
    local AH = _G.C_AuctionHouse
    if not AH then return nil, nil end

    -- commodity path (stackable goods: herbs, ore, potions on a modern AH)
    if AH.GetCommoditySearchResultsQuantity and AH.GetCommoditySearchResultInfo then
        local okQ, qty = pcall(AH.GetCommoditySearchResultsQuantity, itemID)
        if okQ and qty and qty > 0 then
            local okI, info = pcall(AH.GetCommoditySearchResultInfo, itemID, 1)
            if okI and info and info.unitPrice and info.unitPrice > 0 then
                local total = 0
                local okN, n = pcall(AH.GetNumCommoditySearchResults, itemID)
                if okN and n then
                    for i = 1, n do
                        local okR, r = pcall(AH.GetCommoditySearchResultInfo, itemID, i)
                        if okR and r and r.quantity then total = total + r.quantity end
                    end
                end
                return info.unitPrice, (total > 0 and total or qty)
            end
        end
    end

    -- item path (gear and anything the AH treats as unique listings)
    if AH.GetItemSearchResultsQuantity and AH.GetItemSearchResultInfo then
        local itemKey = ItemKeyFor(itemID)

        local okN, n = pcall(AH.GetNumItemSearchResults, itemKey)
        if okN and n and n > 0 then
            local best, total = nil, 0
            for i = 1, n do
                local okR, r = pcall(AH.GetItemSearchResultInfo, itemKey, i)
                if okR and r then
                    local count = r.quantity or 1
                    total = total + count
                    local unit = r.buyoutAmount
                    if not unit and r.bidAmount then unit = nil end
                    if unit and count > 0 then
                        unit = math.floor(unit / count)
                        if unit > 0 and (not best or unit < best) then best = unit end
                    end
                end
            end
            if best then return best, total end
        end
    end

    return nil, nil
end

--------------------------------------------------------------------------------
-- classic: QueryAuctionItems
--------------------------------------------------------------------------------

local function ClassicQuery(itemID)
    local name = ns.ItemName(itemID)
    if not name then return false end
    if not CanSendAuctionQuery() then return false end
    QueryAuctionItems(name, nil, nil, nil, nil, nil, 0, nil, nil, false)
    return true
end

local function ClassicCollect(itemID)
    if not _G.GetNumAuctionItems or not _G.GetAuctionItemInfo then return nil, nil end

    local shown = GetNumAuctionItems("list")
    if not shown or shown == 0 then return nil, nil end

    local best, total = nil, 0
    for i = 1, shown do
        local info = { GetAuctionItemInfo("list", i) }
        -- name, texture, count, quality, canUse, level, levelColHeader,
        -- minBid, minIncrement, buyoutPrice, ... , itemId
        local count       = info[3] or 1
        local buyoutPrice = info[10]
        local rowItemID   = info[17]

        -- the query is by name, so filter to the item we actually asked for
        local matches = (rowItemID == itemID)
        if rowItemID == nil then
            local link = GetAuctionItemLink and GetAuctionItemLink("list", i)
            local parsed = link and tonumber(link:match("item:(%d+)"))
            matches = (parsed == itemID)
        end

        if matches then
            total = total + count
            if buyoutPrice and buyoutPrice > 0 and count > 0 then
                local unit = math.floor(buyoutPrice / count)
                if unit > 0 and (not best or unit < best) then best = unit end
            end
        end
    end

    if total == 0 then return nil, nil end
    return best, total
end

--------------------------------------------------------------------------------
-- step
--------------------------------------------------------------------------------

Step = function()
    if not scanning then return end

    local itemID = table.remove(queue, 1)
    if not itemID then
        FinishScan()
        return
    end

    pending = itemID

    if mode == "modern" then
        ModernQuery(itemID)
    elseif mode == "classic" then
        if not ClassicQuery(itemID) then
            -- throttled or the item name has not cached yet; retry once at the back
            queue[#queue + 1] = itemID
            C_Timer.After(1.0, function()
                if scanning and pending == itemID then Advance() end
            end)
            return
        end
    else
        Advance()
        return
    end

    -- safety net in case no result event arrives
    C_Timer.After(TIMEOUT, function()
        if scanning and pending == itemID then Advance() end
    end)
end

local function Collect(itemID)
    local price, qty
    if mode == "modern" then
        price, qty = ModernCollect(itemID)
    elseif mode == "classic" then
        price, qty = ClassicCollect(itemID)
    end

    if price and price > 0 then
        ns.Record(itemID, price, qty, "scan")
        captured = captured + 1
    end
end

--------------------------------------------------------------------------------
-- public
--------------------------------------------------------------------------------

function ns.RequestScan()
    if mode == "none" then
        ns.Print("no auction house API detected on this client.")
        ns.Print("record prices by hand instead: |cffffff00/ec set <item> <price>|r")
        return
    end

    local atAH = (_G.AuctionHouseFrame and AuctionHouseFrame:IsShown())
        or (_G.AuctionFrame and AuctionFrame:IsShown())
    if not atAH then
        ns.Print("open the auction house first, then run |cffffff00/ec scan|r.")
        return
    end

    if scanning then
        ns.Print("already scanning.")
        return
    end

    local ids = ns.WatchedIDs()
    if #ids == 0 then
        ns.Print("watchlist is empty. Add something with |cffffff00/ec add|r.")
        return
    end

    queue    = {}
    for _, id in ipairs(ids) do queue[#queue + 1] = id end
    scanning = true
    captured = 0
    pending  = nil

    ns.Print(string.format("scanning %d item%s...", #ids, #ids == 1 and "" or "s"))
    Step()
end

--------------------------------------------------------------------------------
-- repeating scan
--
-- The auction house API only answers while the AH window is open, so the ticker
-- lives and dies with that window: started on AUCTION_HOUSE_SHOW, stopped on
-- AUCTION_HOUSE_CLOSED. Parking at an auctioneer logs the market; walking away
-- stops it. There is no way around that from inside the addon sandbox.
--------------------------------------------------------------------------------

local ticker

function ns.StopRepeat()
    if ticker then
        ticker:Cancel()
        ticker = nil
    end
end

function ns.StartRepeat()
    ns.StopRepeat()

    local mins = tonumber(ns.Settings().scanInterval) or 0
    if mins <= 0 then return end

    ticker = C_Timer.NewTicker(mins * 60, function()
        local atAH = (_G.AuctionHouseFrame and AuctionHouseFrame:IsShown())
            or (_G.AuctionFrame and AuctionFrame:IsShown())
        if not atAH then
            ns.StopRepeat()
            return
        end
        if not scanning then ns.RequestScan() end
    end)
end

function ns.RepeatActive()
    return ticker ~= nil
end

function ns.SetupCapture()
    mode = DetectMode()

    frame:UnregisterAllEvents()
    frame:RegisterEvent("AUCTION_HOUSE_SHOW")
    frame:RegisterEvent("AUCTION_HOUSE_CLOSED")

    if mode == "modern" then
        frame:RegisterEvent("ITEM_SEARCH_RESULTS_UPDATED")
        frame:RegisterEvent("COMMODITY_SEARCH_RESULTS_UPDATED")
    elseif mode == "classic" then
        frame:RegisterEvent("AUCTION_ITEM_LIST_UPDATE")
    end

    frame:SetScript("OnEvent", function(_, event, arg1)
        if event == "AUCTION_HOUSE_CLOSED" then
            ns.StopRepeat()
            if scanning then
                scanning = false
                queue, pending, captured = {}, nil, 0
                ns.Print("auction house closed, scan stopped.")
            end
            return
        end

        if event == "AUCTION_HOUSE_SHOW" then
            local s = ns.Settings()
            if s.autoScan then
                C_Timer.After(1.5, function() ns.RequestScan() end)
                ns.StartRepeat()
            end
            return
        end

        if not scanning or not pending then return end

        -- Modern commodity results carry the itemID; item results carry an
        -- itemKey. Either way we only care that a reply landed for the item
        -- we are currently waiting on.
        if event == "COMMODITY_SEARCH_RESULTS_UPDATED" then
            if arg1 and arg1 ~= pending then return end
        end

        local itemID = pending
        Collect(itemID)
        Advance()
    end)
end
