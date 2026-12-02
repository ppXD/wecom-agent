<p align="right">
  <strong>English</strong> · <a href="README.zh-TW.md">繁體中文</a>
</p>

# wecom-agent

A generic, local-first IM automation core for **WeCom (企业微信)**—built for Python SDKs, headless daemons, custom applications, and AI agent harnesses.

[![Python](https://img.shields.io/badge/python-3.9%2B-4285F4?style=flat-square)](pyproject.toml)
[![Dependencies](https://img.shields.io/badge/core%20deps-zero-34A853?style=flat-square)](pyproject.toml)
[![Actions](https://img.shields.io/badge/generic%20actions-42-1A73E8?style=flat-square)](wecom_agent/spec/actions.schema.json)
[![License](https://img.shields.io/badge/license-MIT-5F6368?style=flat-square)](pyproject.toml)

---

## Overview

`wecom-agent` exposes your local desktop WeCom client through a single, serialized, policy-guarded **CommandBus** backed by **42 schema-defined generic actions**.

It operates entirely locally using native OS Accessibility APIs (no binary patching, no process injection, no mandatory cloud credentials) and decouples the core SDK from any specific UI or agent harness:

- **Pure Python SDK** — Embed directly in bots, workflows, or products with middleware, event hooks, and custom adapters. No Web UI required.
- **Universal AI Harnesses** — One-command MCP + `SKILL.md` installation and diagnostics across 10 agent harnesses, with least-privilege tool scoping.
- **Cross-Framework Exports** — Export tool schemas for OpenAI, Gemini, Anthropic, MCP, and OpenAPI 3.1, or scaffold standalone plugins and bots.
- **Optional Daemon & Web Console** — Run a headless REST/SSE daemon to share one UI lock across multiple clients, or enable the official Web console.

---

## Installation

```bash
git clone https://github.com/ppXD/wecom-agent.git
cd wecom-agent
pip install -e .
```

> **macOS prerequisite:** Grant **Accessibility** permission to your terminal or host app in *System Settings → Privacy & Security → Accessibility*. To enable inline image/video thumbnail cropping, optionally grant **Screen & System Audio Recording**.

---

## Capabilities

All 42 actions share one contract in [actions.schema.json](wecom_agent/spec/actions.schema.json) and follow consistent risk tiers (`read`, `mutate_local`, `external_write`, `destructive`).

| Domain | Actions | Highlights |
| :--- | :---: | :--- |
| **System & Window** | 5 | Live status, capability negotiation, activate/minimize window, navigation rail switch |
| **Sessions** | 11 | List sessions, unread filter, **unread digest with auto-restore**, O(1) chat switch, search, pin, mute, mark read |
| **History & Media** | 9 | Read messages (text, image, video, voice, attachment), **auto date-range history (`list_since`)**, scroll, copy, **single/batch voice-to-text**, wait for reply, window-cropped thumbnails |
| **Drafts & Sending** | 9 | Read/write drafts, text send, **`@mention` / `@all`**, **image & multi-file send**, quote-reply, forward, policy-guarded recall |
| **Groups** | 2 | List group members with online status, read group announcement |
| **Listeners & Events** | 6 | Whitelist or blacklist-all polling with mute filtering, SSE live event stream (`/v1/events/stream`) |

See [docs/GENERIC_IM_SPEC.md](docs/GENERIC_IM_SPEC.md) for the full architecture and action contract.

---

## Usage

### 1. Python SDK (Decoupled, No Web UI)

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

# Fetch the past 7 days of history automatically
history = agent.messages_since(target="研發群", days=7, restore_chat=True)

# Write a draft for human review, or send with dry_run verification
agent.draft("Draft reply for review", target="文件传输助手")
agent.send_image("/path/to/report.png", target="文件传输助手", dry_run=True)
```

Register custom IM backends via `register_adapter("my_im", MyAdapter)` or Python `entry_points` (`wecom_agent.adapters`). See [examples/sdk_bot.py](examples/sdk_bot.py) and [examples/custom_adapter.py](examples/custom_adapter.py).

### 2. AI Agent Harnesses (MCP + Skills)

```bash
# Diagnose permissions, daemon health, and all 10 harnesses
wecom-agent doctor

# Preview changes before writing config files
wecom-agent setup --client antigravity --dry-run

# Install MCP + SKILL.md into selected harnesses (or --all-detected)
wecom-agent setup --client antigravity --client claude_code --client codex --client cursor

# Least-privilege setup: expose read-only tools only
wecom-agent setup --client cursor --tool-families read

# Cleanly remove MCP registration and Skill (preserves unrelated configs)
wecom-agent uninstall --client cursor
```

**Supported harnesses:** `antigravity`, `claude_code`, `claude_desktop`, `cursor`, `codex`, `gemini_cli`, `windsurf`, `cline_vscode`, `opencode`, `trae`.

### 3. Schema Export & Plugin Scaffolding

```bash
# Export tool schemas for any LLM / Agent framework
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
| **Any OS** | `mock` | Ready | Full in-memory 42-action driver for CI, tests, and offline development |

---

## Architecture & Safety

- **Single-Writer Serialization:** `CommandBus` enforces exclusive access to the desktop UI so concurrent Web, App, and multi-agent MCP requests never collide.
- **Policy Guardrails:** Built-in `PolicyEngine` supports write target whitelists, `force_dry_run`, read-only mode (`allow_external_write=False`), and explicit confirmation gates for destructive actions (`message.recall`).
- **Local-First Execution:** All analysis and automation run locally; `wecom-agent` makes no outbound network calls.

---

## Testing

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

Includes 32 tests covering concurrency lock exclusivity, EventBus backpressure, policy matrices, 10-harness idempotency, real subprocess MCP stdio + daemon proxy, schema exporters, scaffolded code execution, concurrent HTTP load, and live SSE streaming.

---

## License

MIT
