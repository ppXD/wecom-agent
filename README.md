<div align="center">

**English** · [繁體中文](README.zh-TW.md)

# wecom-agent

<img src="assets/logo.svg" alt="wecom-agent logo" width="148">

### Simple, safe AI integration for WeCom.

**Read, draft, send, and listen to local WeCom—from any harness or codebase.**

[![Python](https://img.shields.io/badge/python-3.9%2B-4285F4?style=flat-square)](pyproject.toml)
[![Core Deps](https://img.shields.io/badge/core%20deps-zero-34A853?style=flat-square)](pyproject.toml)
[![Platform](https://img.shields.io/badge/macOS%20%7C%20Windows-1A73E8?style=flat-square)](#platform-support)
[![License](https://img.shields.io/badge/license-MIT-5F6368?style=flat-square)](pyproject.toml)

</div>

---

## Overview

`wecom-agent` drives your local desktop WeCom client through native OS Accessibility APIs—no binary patching, no process injection, and no cloud credentials required.

- **Python SDK** — Embed directly into bots or products with middleware, event hooks, and custom adapters.
- **Universal AI Harnesses** — One-command MCP and `SKILL.md` setup across 14 agent harnesses with drop-in configs in [harnesses/](harnesses/README.md) and permission scoping.
- **Cross-Framework Exports** — Export tool definitions for OpenAI, Gemini, Anthropic, MCP, and OpenAPI, or scaffold custom plugins.
- **Optional Daemon & Web Console** — Run a headless REST/SSE daemon to share one UI lock, or start the official Web console.

---

## Installation

```bash
git clone https://github.com/ppXD/wecom-agent.git
cd wecom-agent
pip install -e .
```

> **macOS prerequisite:** Grant **Accessibility** permission to your terminal or host app in *System Settings → Privacy & Security → Accessibility*. For inline image/video thumbnails, optionally enable **Screen & System Audio Recording**.

---

## Capabilities

| Domain | Highlights |
| :--- | :--- |
| **System & Window** | Live status, capability discovery, activate/minimize window, navigation bar switch |
| **Sessions** | List sessions, unread filter, unread digest with auto-restore, O(1) chat switch, search, pin, mute, mark read |
| **History & Media** | Read text/image/video/voice/attachments, automatic date-range history (`list_since`), scroll, copy, single & batch voice-to-text, wait for reply, thumbnail cropping |
| **Drafts & Sending** | Read/write drafts, text send, `@mention` / `@all`, image & multi-file send, quote-reply, forward, policy-guarded recall |
| **Groups** | List group members with online status, read group announcement |
| **Listeners & Events** | Whitelist or blacklist-all polling with mute filtering, real-time SSE event stream (`/v1/events/stream`) |

---

## Usage

### 1. Python SDK (No Web UI Required)

```python
from wecom_agent import WeComAgent

agent = WeComAgent(
    adapter="auto",                        # darwin -> wecom_mac, win32 -> wecom_win, or "mock"
    allowed_write_targets={"文件传输助手"},   # optional write whitelist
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
agent.draft("Draft reply for review", target="文件传输助手")
agent.send_image("/path/to/report.png", target="文件传输助手", dry_run=True)
```

Register custom IM backends via `register_adapter("my_im", MyAdapter)` or Python `entry_points` (`wecom_agent.adapters`). See [examples/sdk_bot.py](examples/sdk_bot.py) and [examples/custom_adapter.py](examples/custom_adapter.py).

### 2. AI Agent Harnesses (MCP + Skills)

```bash
# Diagnose permissions, daemon health, and all harnesses
wecom-agent doctor

# Preview changes before writing config files
wecom-agent setup --client antigravity --dry-run

# Install MCP + SKILL.md into selected harnesses (or --all-detected)
wecom-agent setup --client antigravity --client claude_code --client codex --client cursor

# Least-privilege setup: expose read-only tools only
wecom-agent setup --client cursor --tool-families read

# Cleanly remove MCP registration and Skill
wecom-agent uninstall --client cursor
```

**Supported harnesses (14):** `antigravity`, `claude_code`, `claude_desktop`, `cursor`, `codex`, `gemini_cli`, `windsurf`, `cline_vscode`, `opencode`, `trae`, `vscode_copilot`, `roo_code`, `zed`, `deepseek_harness` — ready-to-use configs live under [harnesses/](harnesses/README.md).

### 3. Schema Export & Plugin Scaffolding

```bash
# Export tool schemas for any LLM or agent framework
wecom-agent export-tools --format openai --tool-families read --out tools-openai.json
wecom-agent export-tools --format gemini --out tools-gemini.json
wecom-agent export-tools --format anthropic --out tools-anthropic.json
wecom-agent export-tools --format openapi --out openapi.json

# Scaffold a standalone custom plugin, bot, or custom adapter
wecom-agent init-plugin --type antigravity --out ./my-wecom-plugin
wecom-agent init-plugin --type claude_code --out ./my-cc-plugin
wecom-agent init-plugin --type custom_bot --out ./my-wecom-bot
wecom-agent init-plugin --type custom_adapter --out ./my-im-adapter
```

### 4. Optional Daemon, Web Console & CLI

```bash
# Headless REST + SSE daemon (no HTML UI; shares one UI lock across apps and MCP clients)
wecom-agent daemon --port 8765

# Optional official Web console (http://127.0.0.1:8765)
wecom-agent web --port 8765

# Offline development using the built-in MockAdapter
wecom-agent --adapter mock web --port 8766

# Direct CLI execution (JSON output)
wecom-agent capabilities --json
wecom-agent exec message.list_since '{"target": "研發群", "days": 7}' --json
```

---

## Platform Support

| Platform | Adapter | Status | Notes |
| :--- | :--- | :--- | :--- |
| **macOS** (`darwin`) | `wecom_mac` | Ready | Native `AXUIElement`, `CGEvent`, `NSPasteboard`, `ImageIO` (zero third-party deps) |
| **Windows** (`win32`) | `wecom_win` | Skeleton | Reserved UIA adapter (`pip install -e ".[win]"`) |
| **Any OS** | `mock` | Ready | In-memory driver for CI, tests, and offline development |

---

## Safety & Architecture

- **Single-Writer Lock:** `CommandBus` serializes all desktop UI access so concurrent Web, App, and multi-agent MCP requests never collide.
- **Policy Guardrails:** Built-in `PolicyEngine` supports write target whitelists, `force_dry_run`, read-only mode, and explicit confirmation for destructive actions.
- **Local-First:** Everything runs locally; `wecom-agent` makes no outbound network calls.

---

## Testing

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

---

## License

MIT
