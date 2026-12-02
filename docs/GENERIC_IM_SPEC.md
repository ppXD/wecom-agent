# Generic IM Core (`im-core`) — 底層架構與通用操作介面規格書

> **定位**：作為最底層的統一 IM 自動化核心倉庫（Single Source of Truth），向上透過標準化契約同時驅動 **Web 控制台、Desktop/Mobile App、CLI、SDK**，以及 **各類 AI Agent Harness（Antigravity、Claude Code、Codex、Cursor 等）的 MCP / Plugin / Skill**。

---

## 1. 為什麼要這樣分層？核心設計原則

要讓「同一個底層倉庫」同時穩定服務人類前端（Web / App）與多個 AI Agent，最關鍵的 5 個設計原則：

1. **Schema-First（單一契約來源）**
   - 每個操作（例如 `chat.switch`、`message.send`、`group.members.list`）只定義一次 **Action Spec**（名稱、輸入/輸出 JSON Schema、風險等級、是否支援 `dry_run`、所需能力）。
   - REST API、MCP Tool Schema、CLI 子命令、TypeScript/Python SDK、OpenAPI 文件全部由同一份 Action Registry 自動派生，避免多端維護漂移。
2. **Single-Daemon Command Bus（單一常駐服務 + 優先權序列化佇列）**
   - 桌面 IM（如企業微信 macOS AXUIElement）本質是**單焦點共享資源**。
   - 若 Web、App、Claude Code、Antigravity 各自直接操作 AX，一定會互相搶焦點而崩潰。
   - 解法：由唯一的 `im-daemon` 持有底層 Adapter 與執行鎖，所有端點都透過 **Command Bus** 提交請求，支援優先權（`interactive > agent > background_listener`）、逾時保護與完整稽核日誌。
3. **Capability Negotiation（能力協商，而非硬寫死介面）**
   - 不同 IM / 作業系統能力不同（例如企業微信 macOS 走 AX + 螢幕錄製裁圖、Windows 微信走 UIA、飛書/釘釘走官方 HTTP API）。
   - 每個 Adapter 必須回報標準 `CapabilityManifest`（每個 Action 標記 `available | degraded | unsupported` 與原因/修復指引）。
   - Web/App 據此動態顯示按鈕，AI Agent 據此決定可呼叫哪些工具，不會盲打報錯。
4. **Risk-Tiered Guardrails（面向 Agent 的安全分級）**
   - 每個 Action 標記風險等級：
     - `read`：只讀（會話、訊息、成員、狀態）— Agent 可自由呼叫
     - `mutate_local`：只改本機狀態（切換視窗、捲動、寫草稿、加減監聽）— 低風險
     - `external_write`：對外發送（發訊息、發圖/檔、@人、轉發、拉人）— 預設支援 `dry_run`，可設定 Policy 要求確認或白名單限制
     - `destructive`：撤回訊息、刪除等 — 強制顯式確認
5. **Transport-Agnostic（傳輸層解耦）**
   - 核心業務完全不綁 HTTP 或 MCP；同一套 `CommandBus + EventBus` 掛載多種傳輸外殼即可支援所有端與 Harness。

---

## 2. 整體四層架構圖

```mermaid
flowchart TD
    subgraph L3["Layer 3: Clients & AI Agent Harnesses"]
        WEB["Web Console (REST + SSE)"]
        APP["Desktop / Mobile App (WS + REST)"]
        CLI["CLI: imctl --json"]
        AGY["Antigravity (MCP + SKILL.md + Plugin)"]
        CC["Claude Code / Codex / Cursor (MCP + Plugin + Rules)"]
    end

    subgraph L2["Layer 2: im-daemon (Multi-Transport Gateway)"]
        HTTP["REST + SSE / WebSocket Gateway"]
        MCP["MCP Server (stdio / Streamable HTTP)"]
        AUTH["Policy & Guardrail Engine (whitelist, dry_run, rate-limit, audit)"]
        BUS["CommandBus (Single-Writer Priority Queue) + EventBus"]
    end

    subgraph L1["Layer 1: Core Contract (Single Source of Truth)"]
        SPEC["Action Registry & JSON Schemas"]
        CAP["Capability Negotiation & Unified Data Models"]
    end

    subgraph L0["Layer 0: Pluggable IM Adapters"]
        WECOM["WeComMacAdapter (macOS AXUIElement + CGEvent)"]
        WXWIN["WeChatWinAdapter (Windows UIA / wxautox4)"]
        API["OfficialAPIAdapter (WeCom / Feishu / Slack API)"]
        MOCK["MockAdapter (CI / Unit Tests / Offline Dev)"]
    end

    WEB --> HTTP
    APP --> HTTP
    CLI --> HTTP
    AGY --> MCP
    CC --> MCP
    HTTP --> AUTH
    MCP --> AUTH
    AUTH --> BUS
    BUS --> SPEC
    BUS --> CAP
    BUS --> WECOM
    BUS --> WXWIN
    BUS --> API
    BUS --> MOCK
```

---

## 3. 推薦底層倉庫目錄結構（Monorepo）

```text
im-core/
├── spec/                          # 單一契約來源（跨語言、跨端共用）
│   ├── actions.schema.json        # 所有 Action 的輸入/輸出/風險等級定義
│   ├── events.schema.json         # 標準化 Event Envelope 定義
│   └── openapi.yaml               # 自動生成給 Web / App / SDK
├── core/                          # Layer 1 + 2 核心引擎
│   ├── models.py                  # ChatSession, ChatMessage, SendResult, Capability...
│   ├── adapter.py                 # BaseIMAdapter 抽象基底類
│   ├── bus.py                     # CommandBus (優先權鎖) + EventBus (Pub/Sub)
│   ├── policy.py                  # 白名單、頻率限制、dry_run 強制規則、稽核日誌
│   └── daemon.py                  # 常駐服務入口 (HTTP/SSE/WS + Unix Socket)
├── adapters/                      # Layer 0 可插拔驅動
│   ├── wecom_mac/                 # 本機企業微信 macOS (AXUIElement / CGEvent / ImageIO)
│   ├── wechat_mac/                # 未來擴充：微信 macOS
│   ├── wechat_win/                # 未來擴充：Windows UIA / wxautox4
│   └── mock/                      # 離線測試與前端開發用 Mock 驅動
├── transports/                    # 多傳輸協議外殼
│   ├── http_gateway.py            # REST + SSE + WebSocket (給 Web / App)
│   ├── mcp_server.py              # MCP Server (stdio / Streamable HTTP，直連 daemon)
│   └── cli.py                     # imctl CLI (支援 --json 輸出)
├── clients/                       # 官方參考前端與 SDK
│   ├── web-console/               # 本機管理與除錯面板
│   ├── sdk-ts/                    # TypeScript SDK (給 Web / Electron / React Native)
│   └── sdk-py/                    # Python SDK (給機器人框架如 SiverWXbot_plus)
└── harnesses/                     # 各 AI Agent 平台的開箱即用套件
    ├── antigravity-plugin/        # plugin.json + mcp_config.json + skills/im-operator/SKILL.md
    ├── claude-code-plugin/        # .claude-plugin/plugin.json + .mcp.json + skills/
    ├── cursor-plugin/             # Cursor MCP + .cursor/rules/
    └── shared-skill/              # 跨平台標準 SKILL.md (可發佈到 skills.sh)
```

---

## 4. 統一回應與事件信封（Standard Envelopes）

### 4.1 統一指令回應（`ActionResponse`）
所有端（REST / MCP / CLI）都回傳一致結構：
```json
{
  "ok": true,
  "action": "message.send",
  "adapter": "wecom_mac",
  "request_id": "req_01J...",
  "elapsed_ms": 184.2,
  "data": { "...": "..." },
  "error": null
}
```
失敗時回傳標準錯誤碼（方便前端與 Agent 做確定性重試或引導）：
- `PERMISSION_DENIED_ACCESSIBILITY`（缺輔助使用權限）
- `PERMISSION_DENIED_SCREEN_CAPTURE`（缺螢幕錄製權限）
- `TARGET_NOT_FOUND`（找不到指定會話/聯絡人）
- `CAPABILITY_UNSUPPORTED`（目前 Adapter 不支援此操作）
- `POLICY_BLOCKED`（被白名單或安全策略攔截）
- `ADAPTER_DISCONNECTED`（目標 IM 未啟動或視窗已關閉）
- `TIMEOUT`（操作逾時）

### 4.2 統一事件信封（`EventEnvelope`）
透過 SSE / WebSocket / Webhook / Agent Hook 推送：
```json
{
  "event_id": "evt_01J...",
  "type": "message.received",
  "adapter": "wecom_mac",
  "timestamp": "2026-12-02T09:15:00+08:00",
  "chat": { "id": "sess:💻NB SOLAR AI LINE", "name": "💻NB SOLAR AI LINE", "is_group": true },
  "payload": {
    "index": 42,
    "msg_type": "text",
    "sender": "Alice",
    "content": "幫我看一下部署進度",
    "is_self": false,
    "media_rect": null
  }
}
```

---

## 5. 最細粒度 Generic 操作介面全集（Action Catalog）

命名規範統一採 `<domain>.<resource>.<verb>`（對應 REST `/v1/<domain>/<resource>/<verb>`、MCP Tool `im_<domain>_<verb>`、CLI `imctl <domain> <verb>`）。

### 5.1 系統與生命週期（`system.*`）

| Action ID | 風險 | 輸入參數 | 回傳資料 | 說明 | WeCom Mac 狀態 |
|---|---|---|---|---|---|
| `system.status` | `read` | — | `AdapterStatus` | 連線狀態、PID、當前會話、監聽狀態、權限狀態 | ✅ 已實作 |
| `system.capabilities` | `read` | — | `CapabilityManifest` | 列出所有 Action 的可用狀態與限制說明 | 🟡 待接線 |
| `system.connect` | `mutate_local` | `{ pid? }` | `{ connected, pid }` | 重新綁定本機 IM 進程 | ✅ 已實作 |
| `system.window.activate` | `mutate_local` | `{ window_id? }` | `{ ok }` | 喚起並聚焦主視窗（`AXRaise` + `AXFrontmost`） | 🟡 AX 可實作 |
| `system.window.minimize` | `mutate_local` | `{ window_id? }` | `{ ok }` | 最小化視窗 | 🟡 AX 可實作 |
| `system.nav.switch` | `mutate_local` | `{ tab }` | `{ ok, tab }` | 切換左側導覽列（`chat`/`mail`/`docs`/`contacts`/`workbench`） | 🟡 AX 可實作 |
| `system.audit.list` | `read` | `{ limit? }` | `List[AuditRecord]` | 查詢近期所有端的 API/Agent 呼叫紀錄 | ✅ 已實作 |

### 5.2 會話列表與切換（`session.*`）

| Action ID | 風險 | 輸入參數 | 回傳資料 | 說明 | WeCom Mac 狀態 |
|---|---|---|---|---|---|
| `session.list` | `read` | `{ limit?, offset? }` | `List[ChatSession]` | 讀取左側會話列表（名稱、預覽、時間、未讀數、索引） | ✅ 已實作 |
| `session.unread.list` | `read` | `{ include_muted? }` | `List[ChatSession]` | 僅回傳有未讀紅點的會話（可排除免打擾） | 🟡 AX 可實作 |
| `session.scroll` | `mutate_local` | `{ direction, steps? }` | `{ ok }` | 上下捲動左側會話列表以載入更多項目 | 🟡 AX 可實作 |
| `session.current` | `read` | — | `{ chat_name }` | 取得目前開啟的聊天視窗標題 | ✅ 已實作 |
| `session.switch` | `mutate_local` | `{ target, exact?, row_index?, include_messages?, limit? }` | `{ switched, current_chat, messages? }` | O(1) 切換至指定會話（支援附帶回傳最新訊息） | ✅ 已實作 |
| `session.search` | `mutate_local` | `{ keyword, category?, auto_open? }` | `List[SearchResult]` | 透過頂部搜尋框搜尋聯絡人/群組/聊天記錄 | 🟡 AX 可實作 |
| `session.search.clear` | `mutate_local` | — | `{ ok }` | 清空搜尋框並返回會話列表 | 🟡 AX 可實作 |
| `session.pin` | `mutate_local` | `{ target, pinned }` | `{ ok }` | 置頂 / 取消置頂會話（右鍵選單） | 🟡 AX 可實作 |
| `session.mute` | `mutate_local` | `{ target, muted }` | `{ ok }` | 開啟 / 關閉訊息免打擾 | 🟡 AX 可實作 |
| `session.mark_read` | `mutate_local` | `{ target, read }` | `{ ok }` | 標記會話為已讀 / 未讀 | 🟡 AX 可實作 |
| `session.popout` | `mutate_local` | `{ target }` | `{ window_id }` | 將會話彈出為獨立視窗以便多視窗監控 | 🟡 AX 可實作 |

### 5.3 訊息讀取與媒體處理（`message.*` — 讀取類）

| Action ID | 風險 | 輸入參數 | 回傳資料 | 說明 | WeCom Mac 狀態 |
|---|---|---|---|---|---|
| `message.list` | `read` | `{ target?, limit? }` | `{ chat, messages: List[ChatMessage] }` | 讀取指定或當前會話最近 N 則訊息（文字/圖片/影片/語音/媒體/系統） | ✅ 已實作 |
| `message.history.load_more` | `mutate_local` | `{ pages? }` | `{ loaded_count, messages }` | 往上捲動聊天視窗載入更早歷史記錄 | 🟡 AX 可實作 |
| `message.scroll_bottom` | `mutate_local` | — | `{ ok }` | 捲動訊息區至最底部 | 🟡 AX 可實作 |
| `message.search` | `read` | `{ target, keyword, limit? }` | `List[ChatMessage]` | 呼叫內建聊天記錄搜尋視窗查詢關鍵字 | 🟡 AX 可實作 |
| `message.media.thumbnail` | `read` | `{ rect: {x,y,w,h} }` | `PNG bytes / base64` | 裁切可見圖片/影片/卡片氣泡縮圖（需螢幕錄製權限） | ✅ 已實作 |
| `message.media.open` | `mutate_local` | `{ msg_index }` | `{ ok }` | 點擊開啟圖片/影片原圖預覽視窗 | 🟠 需點擊座標 |
| `message.file.download` | `mutate_local` | `{ msg_index, save_dir? }` | `{ saved_path }` | 透過右鍵「另存為 / 在 Finder 顯示」取得原檔路徑 | 🟡 AX 可實作 |
| `message.voice.transcribe` | `mutate_local` | `{ msg_index }` | `{ text }` | 觸發企業微信內建「語音轉文字」並讀取轉譯結果 | 🟡 AX 可實作 |
| `message.copy_text` | `mutate_local` | `{ msg_index }` | `{ text }` | 觸發右鍵「複製」並讀剪貼簿（適用自繪卡片） | 🟠 需剪貼簿 |

### 5.4 訊息發送與互動（`message.*` — 寫入類）

| Action ID | 風險 | 輸入參數 | 回傳資料 | 說明 | WeCom Mac 狀態 |
|---|---|---|---|---|---|
| `message.draft.get` | `read` | `{ target? }` | `{ draft }` | 讀取輸入框目前未送出的草稿文字 | 🟡 AX 可實作 |
| `message.draft.set` | `mutate_local` | `{ content, target? }` | `{ ok }` | 僅寫入輸入框草稿而不送出（適合 Agent 先擬稿給人確認） | 🟡 AX 可實作 |
| `message.send` | `external_write` | `{ content, target?, dry_run? }` | `SendResult` | 發送單行或多行純文字訊息 | ✅ 已實作 |
| `message.send_at` | `external_write` | `{ content, at_members, target?, dry_run? }` | `SendResult` | 群聊 `@` 指定成員或 `@all` 後發送訊息 | 🟠 需鍵盤彈窗 |
| `message.send_image` | `external_write` | `{ image_path, target?, dry_run? }` | `SendResult` | 透過剪貼簿貼上並發送圖片 | 🟠 需剪貼簿 |
| `message.send_files` | `external_write` | `{ filepaths, target?, dry_run? }` | `SendResult` | 透過剪貼簿貼上或檔案選擇器發送檔案 | 🟠 需剪貼簿 |
| `message.quote_reply` | `external_write` | `{ msg_index, content, dry_run? }` | `SendResult` | 右鍵引用指定訊息並發送回覆 | 🟡 AX 可實作 |
| `message.forward` | `external_write` | `{ msg_index, targets, dry_run? }` | `SendResult` | 右鍵轉發訊息至一個或多個對象 | 🟡 AX 可實作 |
| `message.react` | `external_write` | `{ msg_index, emoji }` | `{ ok }` | 對指定訊息點選快捷表情回應 | 🟠 需座標操作 |
| `message.recall` | `destructive` | `{ msg_index, confirm: true }` | `{ ok }` | 撤回自己剛發送的訊息（限時內） | 🟡 AX 可實作 |

### 5.5 群組與聯絡人（`group.*` / `contact.*`）

| Action ID | 風險 | 輸入參數 | 回傳資料 | 說明 | WeCom Mac 狀態 |
|---|---|---|---|---|---|
| `group.members.list` | `read` | `{ target? }` | `List[MemberInfo]` | 讀取右側群成員欄 `AXTable`（姓名、在線狀態） | 🟡 AX 可實作 |
| `group.announcement.get` | `read` | `{ target? }` | `{ text }` | 讀取群公告內容 | 🟡 AX 可實作 |
| `group.members.add` | `external_write` | `{ target, members, dry_run? }` | `{ ok }` | 邀請成員加入群聊 | 🟡 AX 可實作 |
| `contact.profile.get` | `read` | `{ name }` | `ContactProfile` | 點擊頭像讀取聯絡人卡片（部門、職稱、信箱） | 🟡 AX 可實作 |

### 5.6 即時監聽與事件訂閱（`listener.*`）

| Action ID | 風險 | 輸入參數 | 回傳資料 | 說明 | WeCom Mac 狀態 |
|---|---|---|---|---|---|
| `listener.add` | `mutate_local` | `{ target }` | `{ listeners }` | 加入監聽對象（白名單模式） | ✅ 已實作 |
| `listener.remove` | `mutate_local` | `{ target }` | `{ listeners }` | 移除監聽對象 | ✅ 已實作 |
| `listener.list` | `read` | — | `{ listening, mode, listeners }` | 查看目前監聽清單與模式 | ✅ 已實作 |
| `listener.mode.set` | `mutate_local` | `{ mode, filter_mute? }` | `{ ok }` | 切換 `whitelist` / `blacklist_all` 與免打擾過濾 | 🟡 AX 可實作 |
| `listener.start` | `mutate_local` | `{ interval? }` | `{ listening: true }` | 啟動背景輪詢監聽 | ✅ 已實作 |
| `listener.stop` | `mutate_local` | — | `{ listening: false }` | 停止背景輪詢監聽 | ✅ 已實作 |
| `listener.events.stream` | `read` | `{ types?, chats? }` | `SSE / WS EventStream` | 即時串流推送 `message.received`、`session.changed` 等事件 | 🟡 待升級 SSE |

---

## 6. 多端與多 Agent Harness 整合設計

### 6.1 Web / Desktop App / Mobile App 如何接？
- 統一連到 `im-daemon` 提供的 `http://127.0.0.1:8765/v1/*`（若跨設備如手機 App，則走 Tailscale / 區域網 + Bearer Token 認證）。
- 使用自動生成的 **TypeScript SDK (`@im-core/sdk`)**，透過 `SSE /v1/events/stream` 接收即時新訊息與狀態變更，無需自己做輪詢。

### 6.2 不同 AI Agent Harness 如何做 Plugin / Skill？
因為所有 Agent Harness（Antigravity、Claude Code、Codex、Cursor、Windsurf 等）都已收斂到 **「MCP Server（工具執行）+ `SKILL.md`（工作流與安全規則）」** 雙層標準，我們只要維護：

1. **一個薄層 MCP Server（`transports/mcp_server.py`）**：
   - **不直接操作 AX**，而是作為 `im-daemon` 的 client（透過本機 Unix Socket / HTTP 轉發給 `im-daemon`）。
   - 好處：**Antigravity、Claude Code、Web 控制台可以同時開著操作同一個企業微信，完全共用同一把 CommandBus 鎖，絕不衝突！**
   - 依 `actions.schema.json` 自動暴露 MCP Tools，並帶上 `readOnlyHint` / `destructiveHint`。
2. **一份跨 Harness 標準 `SKILL.md`**：
   - 教會任何 Agent 正確使用規則：
     - 先呼叫 `system.capabilities` 確認可用功能
     - 發訊息前優先使用 `message.draft.set` 或 `dry_run: true` 讓使用者確認
     - 群聊回覆時主動讀取 `group.members.list` 避免 `@` 錯人
     - 禁止在未授權下對非白名單聯絡人發送訊息
3. **各 Harness 打包清單（極薄封裝）**：
   - **Antigravity Plugin**：`plugin.json` + `mcp_config.json`（指向 `im-core mcp`）+ `skills/im-operator/SKILL.md`
   - **Claude Code Plugin**：`.claude-plugin/plugin.json` + `.mcp.json` + `skills/im-operator/SKILL.md`
   - **Cursor / Codex**：對應的 MCP 設定檔 + Rule / Skill 檔案
   - **無 MCP 環境（如純 Shell Agent / OpenClaw / cron）**：直接透過 `imctl <domain> <verb> --json` 呼叫同一台 `im-daemon`！

---

## 7. 演進路線建議（從目前原型平滑升級）

| 階段 | 目標 | 具體工作 |
|---|---|---|
| **Phase 1（目前已完成）** | 驗證可行性與基礎閉環 | `WeComMacAdapter` + 基礎讀寫/切換/監聽 + 本機 Web 控制台 |
| **Phase 2（核心抽離）** | 成為標準底層倉庫 | 建立 `CommandBus` 佇列 + `Policy`（白名單/稽核）+ `actions.schema.json` + 補齊高頻介面（發圖/檔、`@人`、群成員、歷史捲動、右鍵選單） |
| **Phase 3（多端與 MCP）** | 接通所有 Agent 與 App | 加上 `transports/mcp_server.py`（連到 `im-daemon`）+ SSE 即時推送 + `imctl` CLI |
| **Phase 4（Harness 分發）** | 一鍵安裝到各 Agent | 打包 Antigravity / Claude Code / Cursor Plugin 與跨平台 `SKILL.md` |
