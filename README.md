# wecom-agent

**Generic local IM automation core** — install once, extend freely, and connect to **any AI Agent Harness, custom product, or our optional official Web Console**.

- **Decoupled Core SDK** (`from wecom_agent import WeComAgent`) — build your own bots, SaaS bridges, middleware, or custom IM adapters **without starting any Web UI**.
- **38 Granular Generic Actions** — sessions, unread, history scrolling, text/image/file/`@mention` sending, drafts, quote-reply, forward, recall, voice transcription, group members & announcements, whitelist/blacklist listeners.
- **REA-Style Universal Harness Integration** (`wecom-agent setup` / `doctor` / `uninstall`) — one command connects MCP + `SKILL.md` to **10 AI Harnesses**: Antigravity, Claude Code, Claude Desktop, Cursor, Codex CLI, Gemini CLI, Windsurf, Cline, OpenCode, Trae (with `--tool-families` permission scoping!).
- **Optional Headless Daemon & Official Web Console** — `wecom-agent daemon` (pure REST/SSE, no UI) or `wecom-agent web` (official interactive console).
- **Cross-Framework Tool Export & Scaffolding** — `export-tools --format openai|gemini|anthropic|mcp|openapi` & `init-plugin --type antigravity|claude_code|cursor|custom_bot|custom_adapter`.

---

## Install

```bash
pip install -e .
# On Windows (when implementing/using UIA):
pip install -e ".[win]"
```

---

## 4 Ways to Use `wecom-agent`

### 1. As a Pure Python Library (No Web UI, Fully Extensible)

```python
from wecom_agent import WeComAgent

agent = WeComAgent(
    adapter="auto",                          # darwin -> wecom_mac, win32 -> wecom_win, or "mock"
    allowed_write_targets={"文件传输助手"},     # policy whitelist
)

@agent.middleware
def audit(action_id, params, next_fn):
    res = next_fn(action_id, params)
    print(action_id, res["ok"], res["elapsed_ms"])
    return res

@agent.on("message.received")
def handle(event):
    print("Incoming:", event["chat"], event["message"]["content"])

print(agent.sessions(limit=10)["data"])
agent.draft("先擬好草稿讓人工確認", target="文件传输助手")
agent.send_image("/path/to/chart.png", target="文件传输助手", dry_run=True)
```

Plug in your own IM backend via `register_adapter("my_im", MyAdapter)` or Python `entry_points` (`wecom_agent.adapters`) — see [examples/sdk_bot.py](examples/sdk_bot.py) and [examples/custom_adapter.py](examples/custom_adapter.py).

---

### 2. Connect to Any AI Agent Harness (REA-Style)

```bash
# Diagnose permissions, daemon, and all 10 supported harnesses:
wecom-agent doctor

# Preview registration changes before writing anything:
wecom-agent setup --client antigravity --dry-run

# Install MCP + SKILL.md into one or multiple harnesses:
wecom-agent setup --client antigravity --client claude_code --client codex --client cursor

# Or configure every detected harness on this machine:
wecom-agent setup --all-detected

# Least-privilege read-only agent (only exposes read-only tools!):
wecom-agent setup --client cursor --tool-families read

# Clean removal:
wecom-agent uninstall --client cursor
```

Supported harness IDs: `antigravity`, `claude_code`, `claude_desktop`, `cursor`, `codex`, `gemini_cli`, `windsurf`, `cline_vscode`, `opencode`, `trae`.

---

### 3. Build Custom Harness Plugins or Export to Any LLM Framework

```bash
# Export tool definitions for OpenAI Agents, Gemini/ADK, Anthropic, MCP, or OpenAPI 3.1:
wecom-agent export-tools --format openai --tool-families read --out tools-openai.json
wecom-agent export-tools --format gemini --out tools-gemini.json
wecom-agent export-tools --format openapi --out openapi.json

# Scaffold your own custom plugin, bot, or custom IM adapter project:
wecom-agent init-plugin --type antigravity --out ./my-wecom-plugin
wecom-agent init-plugin --type claude_code --out ./my-cc-plugin
wecom-agent init-plugin --type custom_bot --out ./my-wecom-bot
wecom-agent init-plugin --type custom_adapter --out ./my-im-adapter
```

---

### 4. Optional Daemon & Official Web Console

```bash
# Headless API + SSE daemon (no HTML UI; shares one UI lock across Apps & multiple MCP harnesses):
wecom-agent daemon --port 8765

# Optional official Web Console (http://127.0.0.1:8765):
wecom-agent web --port 8765

# Offline UI/API testing with MockAdapter:
wecom-agent --adapter mock web --port 8766
```

See [docs/GENERIC_IM_SPEC.md](docs/GENERIC_IM_SPEC.md) for the complete architecture & 38-action contract.
