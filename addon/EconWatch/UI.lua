local ADDON, ns = ...

local DAY         = 86400
local ROW_HEIGHT  = 18
local VISIBLE     = 14
local WIN_W       = 560

local win, rows, offset = nil, {}, 0
local sortedCache = {}

--------------------------------------------------------------------------------
-- column layout
--------------------------------------------------------------------------------

local COLUMNS = {
    { key = "name",   label = "Item",    x =  30, w = 170, justify = "LEFT"  },
    { key = "price",  label = "Price",   x = 200, w =  90, justify = "RIGHT" },
    { key = "change", label = "24h",     x = 292, w =  58, justify = "RIGHT" },
    { key = "week",   label = "7d",      x = 352, w =  58, justify = "RIGHT" },
    { key = "qty",    label = "Listed",  x = 412, w =  55, justify = "RIGHT" },
    { key = "age",    label = "Updated", x = 469, w =  67, justify = "RIGHT" },
}

--------------------------------------------------------------------------------
-- formatting
--------------------------------------------------------------------------------

local AgeText = ns.AgeText

local function PctText(pct)
    if not pct then return "|cff606060-|r" end
    local colour = pct >= 0 and "|cff40d040" or "|cffe05050"
    return string.format("%s%+.1f%%|r", colour, pct)
end

--------------------------------------------------------------------------------
-- row data
--------------------------------------------------------------------------------

local function BuildRowData()
    local out = {}
    for _, itemID in ipairs(ns.WatchedIDs()) do
        local latest = ns.Latest(itemID)
        out[#out + 1] = {
            itemID = itemID,
            name   = ns.ItemLabel(itemID),
            price  = latest and latest.p or nil,
            qty    = latest and latest.q or nil,
            stamp  = latest and latest.t or nil,
            change = ns.ChangePct(itemID, DAY),
            week   = ns.ChangePct(itemID, 7 * DAY),
        }
    end
    return out
end

-- nils always sort to the bottom whichever direction is active
local function Compare(a, b, key, ascending)
    local av, bv = a[key], b[key]
    if key == "age" then av, bv = a.stamp, b.stamp end

    if av == nil and bv == nil then return a.name < b.name end
    if av == nil then return false end
    if bv == nil then return true end

    if av == bv then return a.name < b.name end
    if ascending then return av < bv end
    return av > bv
end

local function SortRows(data)
    local s = ns.Settings()
    local key = s.sortKey or "change"
    local asc = s.sortAsc and true or false
    table.sort(data, function(a, b)
        if key == "name" then
            if asc then return a.name < b.name else return a.name > b.name end
        end
        return Compare(a, b, key, asc)
    end)
    return data
end

--------------------------------------------------------------------------------
-- rendering
--------------------------------------------------------------------------------

local function UpdateRows()
    if not win then return end

    sortedCache = SortRows(BuildRowData())

    local total   = #sortedCache
    local maxOff  = math.max(0, total - VISIBLE)
    if offset > maxOff then offset = maxOff end
    if offset < 0 then offset = 0 end

    for i = 1, VISIBLE do
        local row  = rows[i]
        local data = sortedCache[i + offset]

        if not data then
            row:Hide()
        else
            row:Show()
            row.itemID = data.itemID

            local texture = ns.ItemTexture(data.itemID)
            if texture then
                row.icon:SetTexture(texture)
                row.icon:Show()
            else
                row.icon:Hide()
            end

            row.cells.name:SetText(data.name)
            row.cells.price:SetText(data.price and ns.Money(data.price, true)
                or "|cff606060-|r")
            row.cells.change:SetText(PctText(data.change))
            row.cells.week:SetText(PctText(data.week))
            row.cells.qty:SetText(data.qty and data.qty > 0 and tostring(data.qty)
                or "|cff606060-|r")
            row.cells.age:SetText(AgeText(data.stamp))
        end
    end

    if total == 0 then
        win.empty:Show()
    else
        win.empty:Hide()
    end

    win.status:SetText(string.format("%d watched  |cff808080\194\183|r  %s",
        total, ns.CaptureMode() == "none" and "manual entry" or "scan ready"))
end

ns.RefreshWindow = function()
    if win and win:IsShown() then UpdateRows() end
end

--------------------------------------------------------------------------------
-- construction
--------------------------------------------------------------------------------

local function MakeRow(parent, index)
    local row = CreateFrame("Button", nil, parent)
    row:SetHeight(ROW_HEIGHT)
    row:SetPoint("TOPLEFT", parent, "TOPLEFT", 0, -(index - 1) * ROW_HEIGHT)
    row:SetPoint("TOPRIGHT", parent, "TOPRIGHT", 0, -(index - 1) * ROW_HEIGHT)
    row:RegisterForClicks("LeftButtonUp", "RightButtonUp")

    local stripe = row:CreateTexture(nil, "BACKGROUND")
    stripe:SetAllPoints()
    if index % 2 == 0 then
        stripe:SetColorTexture(1, 1, 1, 0.03)
    else
        stripe:SetColorTexture(0, 0, 0, 0)
    end

    local highlight = row:CreateTexture(nil, "HIGHLIGHT")
    highlight:SetAllPoints()
    highlight:SetColorTexture(0.4, 0.8, 1, 0.12)

    row.icon = row:CreateTexture(nil, "ARTWORK")
    row.icon:SetSize(14, 14)
    row.icon:SetPoint("LEFT", row, "LEFT", 8, 0)
    row.icon:SetTexCoord(0.08, 0.92, 0.08, 0.92)

    row.cells = {}
    for _, col in ipairs(COLUMNS) do
        local fs = row:CreateFontString(nil, "OVERLAY", "GameFontHighlightSmall")
        fs:SetPoint("LEFT", row, "LEFT", col.x, 0)
        fs:SetWidth(col.w)
        fs:SetJustifyH(col.justify)
        fs:SetWordWrap(false)
        row.cells[col.key] = fs
    end
    row.cells.name:SetTextColor(1, 1, 1)

    row:SetScript("OnClick", function(self, button)
        if not self.itemID then return end
        if button == "RightButton" then
            ns.RemoveItem(self.itemID)
            ns.Print("stopped watching " .. ns.ItemLabel(self.itemID))
            UpdateRows()
        elseif IsShiftKeyDown() then
            local link = ns.ItemLink(self.itemID)
            if link and ChatEdit_InsertLink then ChatEdit_InsertLink(link) end
        end
    end)

    row:SetScript("OnEnter", function(self)
        if not self.itemID then return end
        local link = ns.ItemLink(self.itemID)
        GameTooltip:SetOwner(self, "ANCHOR_RIGHT")
        if link then
            GameTooltip:SetHyperlink(link)
        else
            GameTooltip:SetText(ns.ItemLabel(self.itemID))
            ns.AddTooltipLines(GameTooltip, self.itemID)
        end
        GameTooltip:AddLine(" ")
        GameTooltip:AddLine("Shift-click to link, right-click to stop watching.",
            0.5, 0.5, 0.5)
        GameTooltip:Show()
    end)
    row:SetScript("OnLeave", function() GameTooltip:Hide() end)

    return row
end

function ns.BuildWindow()
    if win then return win end

    local backdropTemplate = BackdropTemplateMixin and "BackdropTemplate" or nil
    win = CreateFrame("Frame", "EconWatchFrame", UIParent, backdropTemplate)
    win:SetSize(WIN_W, 120 + VISIBLE * ROW_HEIGHT)
    win:SetFrameStrata("MEDIUM")
    win:SetClampedToScreen(true)
    win:SetMovable(true)
    win:EnableMouse(true)
    win:RegisterForDrag("LeftButton")
    win:SetScript("OnDragStart", win.StartMoving)
    win:SetScript("OnDragStop", function(self)
        self:StopMovingOrSizing()
        local point, _, _, x, y = self:GetPoint()
        local s = ns.Settings()
        s.window = { point = point, x = x, y = y }
    end)

    if win.SetBackdrop then
        win:SetBackdrop({
            bgFile   = "Interface\\DialogFrame\\UI-DialogBox-Background-Dark",
            edgeFile = "Interface\\DialogFrame\\UI-DialogBox-Border",
            tile = true, tileSize = 32, edgeSize = 24,
            insets = { left = 6, right = 6, top = 6, bottom = 6 },
        })
    end

    local s = ns.Settings()
    local pos = s.window or { point = "CENTER", x = 0, y = 0 }
    win:SetPoint(pos.point or "CENTER", UIParent, pos.point or "CENTER",
        pos.x or 0, pos.y or 0)

    -- title
    local title = win:CreateFontString(nil, "OVERLAY", "GameFontNormalLarge")
    title:SetPoint("TOPLEFT", win, "TOPLEFT", 16, -14)
    title:SetText("EconWatch")

    local sub = win:CreateFontString(nil, "OVERLAY", "GameFontDisableSmall")
    sub:SetPoint("LEFT", title, "RIGHT", 8, -1)
    sub:SetText(ns.profileKey or "")

    -- close
    local close = CreateFrame("Button", nil, win, "UIPanelCloseButton")
    close:SetPoint("TOPRIGHT", win, "TOPRIGHT", -6, -6)
    close:SetScript("OnClick", function() win:Hide() end)

    -- scan
    local scan = CreateFrame("Button", nil, win, "UIPanelButtonTemplate")
    scan:SetSize(80, 20)
    scan:SetPoint("TOPRIGHT", win, "TOPRIGHT", -32, -14)
    scan:SetText("Scan")
    scan:SetScript("OnClick", function() ns.RequestScan() end)
    scan:SetScript("OnEnter", function(self)
        GameTooltip:SetOwner(self, "ANCHOR_LEFT")
        GameTooltip:SetText("Scan the auction house")
        GameTooltip:AddLine("Queries each watched item in turn. The auction\nhouse must be open.",
            0.8, 0.8, 0.8, true)
        GameTooltip:AddLine(ns.CaptureDescription(), 0.5, 0.5, 0.5, true)
        GameTooltip:Show()
    end)
    scan:SetScript("OnLeave", function() GameTooltip:Hide() end)

    -- header
    local header = CreateFrame("Frame", nil, win)
    header:SetHeight(18)
    header:SetPoint("TOPLEFT", win, "TOPLEFT", 12, -46)
    header:SetPoint("TOPRIGHT", win, "TOPRIGHT", -12, -46)

    local rule = header:CreateTexture(nil, "ARTWORK")
    rule:SetHeight(1)
    rule:SetPoint("BOTTOMLEFT")
    rule:SetPoint("BOTTOMRIGHT")
    rule:SetColorTexture(1, 1, 1, 0.15)

    for _, col in ipairs(COLUMNS) do
        local btn = CreateFrame("Button", nil, header)
        btn:SetHeight(16)
        btn:SetPoint("LEFT", header, "LEFT", col.x, 0)
        btn:SetWidth(col.w)

        local fs = btn:CreateFontString(nil, "OVERLAY", "GameFontNormalSmall")
        fs:SetAllPoints()
        fs:SetJustifyH(col.justify)
        fs:SetText(col.label)
        btn.label = fs
        btn.key = col.key

        btn:SetScript("OnClick", function(self)
            local st = ns.Settings()
            if st.sortKey == self.key then
                st.sortAsc = not st.sortAsc
            else
                st.sortKey = self.key
                st.sortAsc = (self.key == "name")
            end
            offset = 0
            UpdateRows()
        end)
        btn:SetScript("OnEnter", function(self) self.label:SetTextColor(1, 1, 1) end)
        btn:SetScript("OnLeave", function(self) self.label:SetTextColor(1, 0.82, 0) end)
    end

    -- rows
    local list = CreateFrame("Frame", nil, win)
    list:SetPoint("TOPLEFT", header, "BOTTOMLEFT", 0, -2)
    list:SetPoint("TOPRIGHT", header, "BOTTOMRIGHT", 0, -2)
    list:SetHeight(VISIBLE * ROW_HEIGHT)
    list:EnableMouseWheel(true)
    list:SetScript("OnMouseWheel", function(_, delta)
        local total  = #sortedCache
        local maxOff = math.max(0, total - VISIBLE)
        offset = math.min(maxOff, math.max(0, offset - delta))
        UpdateRows()
    end)

    for i = 1, VISIBLE do
        rows[i] = MakeRow(list, i)
    end

    win.empty = win:CreateFontString(nil, "OVERLAY", "GameFontDisable")
    win.empty:SetPoint("CENTER", list, "CENTER", 0, 0)
    win.empty:SetWidth(WIN_W - 80)
    win.empty:SetText("Nothing watched yet.\n\nShift-click an item into chat after |cffffff00/ec add|r,\nor type |cffffff00/ec add 13457|r with an item id.")

    -- footer
    win.status = win:CreateFontString(nil, "OVERLAY", "GameFontDisableSmall")
    win.status:SetPoint("BOTTOMLEFT", win, "BOTTOMLEFT", 16, 16)
    win.status:SetJustifyH("LEFT")

    local hint = win:CreateFontString(nil, "OVERLAY", "GameFontDisableSmall")
    hint:SetPoint("BOTTOMRIGHT", win, "BOTTOMRIGHT", -16, 16)
    hint:SetText("|cff808080/ec help|r")

    win:SetScript("OnShow", UpdateRows)
    win:Hide()

    -- lets the player close it with Escape
    if _G.UISpecialFrames then
        table.insert(UISpecialFrames, "EconWatchFrame")
    end

    return win
end

function ns.ToggleWindow()
    if not win then ns.BuildWindow() end
    if not win then return end
    if win:IsShown() then
        win:Hide()
    else
        win:Show()
    end
end
