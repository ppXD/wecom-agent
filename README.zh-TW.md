<div align="center">

[English](README.md) · **繁體中文**

# wecom-agent

<img src="assets/logo.svg" alt="wecom-agent logo" width="148">

### 簡單、安全地將 AI 融入企業微信。

**從任何 Agent Harness 或程式碼中，直接讀取、擬稿、發送與監聽本機企業微信。**

[![Python](https://img.shields.io/badge/python-3.9%2B-4285F4?style=flat-square)](pyproject.toml)
[![Core Deps](https://img.shields.io/badge/核心依賴-零外部套件-34A853?style=flat-square)](pyproject.toml)
[![Platform](https://img.shields.io/badge/macOS%20%7C%20Windows-1A73E8?style=flat-square)](#平台支援)
[![License](https://img.shields.io/badge/license-MIT-5F6368?style=flat-square)](pyproject.toml)

</div>

---

## 概覽

`wecom-agent` 透過作業系統原生 Accessibility API 驅動本機桌面端企業微信——無需修改二進位檔、不進程注入、不依賴雲端金鑰。

- **Python SDK** — 不綁定 Web UI，內建 Middleware、事件鉤子與外掛式驅動註冊，可直接嵌入自定義機器人或產品。
- **全平台 AI Harness** — 一鍵安裝 MCP 與 `SKILL.md` 至 14 大 Agent 平台（含 [harnesses/](harnesses/README.md) 開箱即用設定包），並支援權限範圍裁切。
- **跨框架匯出與腳手架** — 匯出 OpenAI、Gemini、Anthropic、MCP 與 OpenAPI 工具描述，或一鍵生成自定義外掛模板。
- **選用式 Daemon 與 Web 控制台** — 可執行純 REST/SSE 背景服務共用單一 UI 鎖，或選用開啟官方 Web 控制台。

---

## 安裝

```bash
git clone https://github.com/ppXD/wecom-agent.git
cd wecom-agent
pip install -e .
```

> **macOS 前置權限**：請至 *系統設定 → 隱私權與安全性 → 輔助使用* 允許終端機或宿主 App。若需顯示圖片/影片縮圖，可選配開啟 *螢幕與系統音訊錄製* 權限。

---

## 核心功能

| 模組 | 能力說明 |
| :--- | :--- |
| **系統與視窗** | 即時狀態、能力發現、喚起/最小化視窗、切換左側導覽列 |
| **會話管理** | 會話列表、未讀過濾、未讀早報並自動還原原視窗、O(1) 切換、搜尋、置頂、免打擾、標記已讀 |
| **歷史與媒體** | 讀取文字/圖片/影片/語音/內嵌附件、按天數自動翻頁拉歷史（`list_since`）、捲動、複製、單則與批次語音轉文字、等待回覆、氣泡縮圖裁切 |
| **草稿與發送** | 讀寫草稿、純文字發送、群聊 `@成員` / `@all`、圖片與多檔案發送、引用回覆、轉發、受保護撤回 |
| **群組資訊** | 讀取群成員與在線狀態、讀取群公告 |
| **監聽與事件** | 白名單 / 全域黑名單輪詢（支援過濾免打擾）、即時 SSE 事件串流（`/v1/events/stream`） |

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

history = agent.messages_since(target="研發群", days=7, restore_chat=True)
agent.draft("待確認回覆草稿", target="文件传输助手")
agent.send_image("/path/to/report.png", target="文件传输助手", dry_run=True)
```

可透過 `register_adapter("my_im", MyAdapter)` 或 Python `entry_points`（`wecom_agent.adapters`）掛載自定義驅動。詳見 [examples/sdk_bot.py](examples/sdk_bot.py) 與 [examples/custom_adapter.py](examples/custom_adapter.py)。

### 2. 接入各大 AI Agent Harness（MCP + Skill）

```bash
# 診斷權限、本機 Daemon 與所有 Harness 註冊狀態
wecom-agent doctor

# 預覽將異動的設定路徑與備份（不實際寫入）
wecom-agent setup --client antigravity --dry-run

# 一鍵安裝 MCP 與 SKILL.md 至指定平台（或使用 --all-detected）
wecom-agent setup --client antigravity --client claude_code --client codex --client cursor

# 最小權限模式：僅暴露唯讀工具
wecom-agent setup --client cursor --tool-families read

# 無痕移除 MCP 註冊與 Skill
wecom-agent uninstall --client cursor
```

**支援的 Harness（14 個）**：`antigravity`、`claude_code`、`claude_desktop`、`cursor`、`codex`、`gemini_cli`、`windsurf`、`cline_vscode`、`opencode`、`trae`、`vscode_copilot`、`roo_code`、`zed`、`deepseek_harness` — 開箱即用設定檔見 [harnesses/](harnesses/README.md)。

### 3. 跨框架 Schema 匯出與外掛腳手架

```bash
# 匯出給 OpenAI、Gemini、Anthropic、MCP 或 OpenAPI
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
# 純背景 REST + SSE 服務（無 Web UI，供 App 與多個 MCP 共用單一 UI 鎖）
wecom-agent daemon --port 8765

# 選用啟動官方 Web 控制台（http://127.0.0.1:8765）
wecom-agent web --port 8765

# 使用內建 MockAdapter 離線開發與測試
wecom-agent --adapter mock web --port 8766

# 直接透過 CLI 執行（JSON 輸出）
wecom-agent capabilities --json
wecom-agent exec message.list_since '{"target": "研發群", "days": 7}' --json
```

---

## 平台支援

| 平台 | 驅動 | 狀態 | 說明 |
| :--- | :--- | :--- | :--- |
| **macOS** (`darwin`) | `wecom_mac` | 可用 | 原生 `AXUIElement`、`CGEvent`、`NSPasteboard`、`ImageIO`（零第三方依賴） |
| **Windows** (`win32`) | `wecom_win` | 骨架預留 | 預留 Windows UIA 驅動（`pip install -e ".[win]"`） |
| **任意系統** | `mock` | 可用 | 記憶體驅動，供 CI、測試與離線開發使用 |

---

## 安全與架構

- **單一寫入鎖**：`CommandBus` 嚴格序列化所有桌面 UI 存取，確保 Web、App 與多 Agent 並發請求互不衝突。
- **策略護欄**：`PolicyEngine` 支援寫入白名單、`force_dry_run`、唯讀模式與高風險動作顯式確認。
- **完全本機運行**：所有操作皆於本機執行，不主動對外傳送任何聊天資料。

---

## 測試

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

---

## 授權條款

MIT
