<p align="right">
  <a href="README.md">English</a> · <strong>繁體中文</strong>
</p>

# wecom-agent

一套通用、本機優先的 **企業微信（WeCom）** 底層自動化核心——專為 Python SDK、無頭常駐服務、自定義產品與各類 AI Agent Harness 打造。

[![Python](https://img.shields.io/badge/python-3.9%2B-4285F4?style=flat-square)](pyproject.toml)
[![Dependencies](https://img.shields.io/badge/核心依賴-零外部套件-34A853?style=flat-square)](pyproject.toml)
[![Actions](https://img.shields.io/badge/通用介面-42%20個-1A73E8?style=flat-square)](wecom_agent/spec/actions.schema.json)
[![License](https://img.shields.io/badge/license-MIT-5F6368?style=flat-square)](pyproject.toml)

---

## 概覽

`wecom-agent` 透過單一序列化且具安全策略護欄的 **CommandBus**，將本機桌面端企業微信抽象為 **42 個由單一 Schema 定義的通用操作介面**。

完全於本機透過作業系統原生 Accessibility API 運作（不修改二進位檔、不進程注入、無需雲端金鑰），並將核心 SDK 與任何前端或 Agent 平台徹底解耦：

- **純 Python SDK** — 不依賴 Web UI，內建 Middleware、事件裝飾器與外掛式驅動註冊，可直接嵌入自定義機器人或產品。
- **全平台 AI Harness 支援** — 一鍵安裝 MCP 與 `SKILL.md` 至 10 大主流 Agent 平台，並支援環境健檢與最小權限工具裁切。
- **跨框架匯出與腳手架** — 匯出 OpenAI、Gemini、Anthropic、MCP 與 OpenAPI 3.1 工具描述，或一鍵生成自定義外掛與機器人專案。
- **選用式 Daemon 與官方 Web** — 可啟動純 REST/SSE 背景服務讓多端共用單一 UI 鎖，或選用開啟官方 Web 控制台。

---

## 安裝

```bash
git clone https://github.com/ppXD/wecom-agent.git
cd wecom-agent
pip install -e .
```

> **macOS 前置權限**：請至 *系統設定 → 隱私權與安全性 → 輔助使用* 允許你的終端機或宿主 App。若需在 Web 渲染圖片/影片縮圖，可選配開啟 *螢幕與系統音訊錄製* 權限。

---

## 功能一覽

全部 42 個動作由 [actions.schema.json](wecom_agent/spec/actions.schema.json) 統一定義，並標註一致的風險分級（`read`、`mutate_local`、`external_write`、`destructive`）。

| 模組 | 介面數 | 核心能力 |
| :--- | :---: | :--- |
| **系統與視窗** | 5 | 即時狀態、能力協商、喚起/最小化視窗、切換左側導覽列 |
| **會話管理** | 11 | 會話列表、未讀過濾、**未讀早報並自動還原原視窗**、O(1) 切換、搜尋、置頂、免打擾、標記已讀 |
| **歷史與媒體** | 9 | 讀取各類訊息（文字/圖片/影片/語音/內嵌附件）、**按天數自動翻頁拉歷史（`list_since`）**、捲動、複製、**單則與批次語音轉文字**、等待回覆、氣泡縮圖裁切 |
| **草稿與發送** | 9 | 讀寫草稿、純文字、**群聊 `@成員` / `@all`**、**圖片與多檔案發送**、引用回覆、轉發、受保護撤回 |
| **群組資訊** | 2 | 讀取群成員與在線狀態、讀取群公告 |
| **監聽與事件** | 6 | 白名單 / 全域黑名單輪詢（支援過濾免打擾）、SSE 即時事件串流（`/v1/events/stream`） |

完整底層架構與契約規格請參閱 [docs/GENERIC_IM_SPEC.md](docs/GENERIC_IM_SPEC.md)。

---

## 使用方式

### 1. 純 Python SDK（無須啟動 Web）

```python
from wecom_agent import WeComAgent

agent = WeComAgent(
    adapter="auto",                        # darwin -> wecom_mac, win32 -> wecom_win, 或 "mock"
    allowed_write_targets={"文件传输助手"},   # 選用：寫入白名單
)

@agent.middleware
def log_middleware(action_id, params, next_fn):
    res = next_fn(action_id, params)
    print(f"{action_id}: ok={res['ok']} ({res['elapsed_ms']}ms)")
    return res

@agent.on("message.received")
def on_message(event):
    print(event["chat"], event["message"]["content"])

# 自動往上翻頁拉取過去 7 天的聊天記錄，完成後還原原視窗
history = agent.messages_since(target="研發群", days=7, restore_chat=True)

# 先寫入草稿供人工確認，或以 dry_run 驗證發圖流程
agent.draft("待確認回覆草稿", target="文件传输助手")
agent.send_image("/path/to/report.png", target="文件传输助手", dry_run=True)
```

可透過 `register_adapter("my_im", MyAdapter)` 或 Python `entry_points`（`wecom_agent.adapters`）掛載自定義 IM 驅動。詳見 [examples/sdk_bot.py](examples/sdk_bot.py) 與 [examples/custom_adapter.py](examples/custom_adapter.py)。

### 2. 接入各大 AI Agent Harness（MCP + Skill）

```bash
# 診斷權限、本機 Daemon 與全部 10 個 Harness 的註冊狀態
wecom-agent doctor

# 預覽將異動的設定路徑與備份（不實際寫入）
wecom-agent setup --client antigravity --dry-run

# 一鍵安裝 MCP 與 SKILL.md 至指定平台（或使用 --all-detected）
wecom-agent setup --client antigravity --client claude_code --client codex --client cursor

# 最小權限模式：僅暴露唯讀工具
wecom-agent setup --client cursor --tool-families read

# 無痕移除註冊與 Skill（完整保留其他既有設定）
wecom-agent uninstall --client cursor
```

**支援的 Harness**：`antigravity`、`claude_code`、`claude_desktop`、`cursor`、`codex`、`gemini_cli`、`windsurf`、`cline_vscode`、`opencode`、`trae`。

### 3. 跨框架 Schema 匯出與外掛腳手架

```bash
# 匯出給 OpenAI Agents、Gemini/ADK、Anthropic、MCP 或 OpenAPI 3.1
wecom-agent export-tools --format openai --tool-families read --out tools-openai.json
wecom-agent export-tools --format gemini --out tools-gemini.json
wecom-agent export-tools --format anthropic --out tools-anthropic.json
wecom-agent export-tools --format openapi --out openapi.json

# 一鍵生成獨立的外掛、機器人或自定義驅動專案模板
wecom-agent init-plugin --type antigravity --out ./my-wecom-plugin
wecom-agent init-plugin --type claude_code --out ./my-cc-plugin
wecom-agent init-plugin --type custom_bot --out ./my-wecom-bot
wecom-agent init-plugin --type custom_adapter --out ./my-im-adapter
```

### 4. 選用式 Daemon、官方 Web 控制台與 CLI

```bash
# 純背景 API + SSE 服務（無 Web UI，供自家 App 與多個 MCP 共用單一 UI 鎖）
wecom-agent daemon --port 8765

# 選用啟動官方 Web 控制台（http://127.0.0.1:8765）
wecom-agent web --port 8765

# 使用內建 MockAdapter 離線開發與測試
wecom-agent --adapter mock web --port 8766

# 直接透過 CLI 執行任何通用介面（JSON 輸出）
wecom-agent capabilities --json
wecom-agent exec message.list_since '{"target": "研發群", "days": 7}' --json
```

---

## 平台支援

| 平台 | 驅動 | 狀態 | 說明 |
| :--- | :--- | :--- | :--- |
| **macOS** (`darwin`) | `wecom_mac` | 可用 | 原生 `AXUIElement`、`CGEvent`、`NSPasteboard`、`ImageIO`（零第三方依賴） |
| **Windows** (`win32`) | `wecom_win` | 骨架預留 | 預留 Windows UIA 驅動介面（`pip install -e ".[win]"`） |
| **任意系統** | `mock` | 可用 | 完整 42 介面記憶體驅動，供 CI、測試與離線開發使用 |

---

## 架構與安全設計

- **單一寫入鎖（Single-Writer Serialization）**：`CommandBus` 嚴格序列化所有桌面 UI 操作，確保 Web、App 與多個 Agent MCP 並發請求互不衝突。
- **策略護欄（PolicyEngine）**：內建寫入對象白名單、`force_dry_run`、唯讀模式（`allow_external_write=False`）與高風險動作（`message.recall`）雙重確認機制。
- **完全本機運行**：所有讀取與自動化皆在本機完成，不主動對外傳送任何聊天資料。

---

## 測試驗證

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

內建 32 項零警告自動化測試，涵蓋 30 執行緒鎖互斥壓測、EventBus 背壓、Policy 矩陣、10 Harness 冪等安裝回滾、真實子進程 MCP stdio + Daemon 代理、5 框架 Schema 匯出、腳手架實跑、20 客戶端 HTTP 併發壓測與即時 SSE 串流。

---

## 授權條款

MIT
