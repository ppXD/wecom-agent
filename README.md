# wecom-agent

**Generic local IM automation core** — install once, use everywhere:
- **Web Console & Daemon** (`wecom-agent web`) — REST + SSE + interactive dark-mode UI (`http://127.0.0.1:8765`)
- **AI Agent Harnesses** (`wecom-agent mcp` & `wecom-agent setup`) — zero-dependency stdio MCP Server + standard `SKILL.md` for **Antigravity**, **Claude Code**, **Cursor**, **Codex**
- **CLI** (`wecom-agent sessions / messages / send / members --json`)
- **Python SDK** (`from wecom_agent import create_adapter, CommandBus, PolicyEngine, BaseIMAdapter`)

## Architecture

```text
Clients / Harnesses:  Web Console  |  Desktop/Mobile App  |  CLI  |  Antigravity / Claude Code / Cursor (MCP + Skill)
                                                     ↓
Core Gateway:         im-daemon (HTTP/REST + SSE + /v1/execute)  ←  MCP Proxy (shares single UI lock!)
                      CommandBus (Single-Writer Lock + Audit) + PolicyEngine (Risk Tiers / Whitelist / Dry-Run)
                                                     ↓
Pluggable Adapters:   WeComMacAdapter (macOS AX ✅)  |  WeComWinAdapter (Windows UIA 🟡 Skeleton)  |  MockAdapter (CI ✅)
```

See [docs/GENERIC_IM_SPEC.md](docs/GENERIC_IM_SPEC.md) for the full 40+ granular action specification.

## Quickstart

```bash
# 1. Install editable package (zero external core dependencies!)
pip install -e .

# 2. Launch Web Console & local Daemon (macOS WeCom auto-detected)
wecom-agent web

# Or test offline without WeCom using MockAdapter:
wecom-agent --adapter mock web

# 3. Register MCP Server & SKILL.md into your AI Agent Harness:
wecom-agent setup --client antigravity --dry-run
wecom-agent setup --client antigravity
# Also supports: --client claude_code | --client cursor
```

## Python SDK Example

```python
from wecom_agent import CommandBus, PolicyConfig, PolicyEngine, create_adapter

adapter = create_adapter("auto")  # macOS -> wecom_mac, Windows -> wecom_win
policy = PolicyEngine(PolicyConfig(allowed_write_targets={"文件传输助手"}))
bus = CommandBus(adapter, policy=policy)

print(bus.execute("session.list", {"limit": 10}))
print(bus.execute("message.list", {"target": "文件传输助手", "limit": 10}))
print(bus.execute("message.send", {"target": "文件传输助手", "content": "Hello!", "dry_run": True}))
```

## Platform Support

| Platform | Adapter | Status |
|---|---|---|
| macOS (`darwin`) | `WeComMacAdapter` (`AXUIElement` + `CGEvent` + `ImageIO`) | ✅ Working (sessions, switch, messages, images/videos, send, draft, group members, listeners) |
| Windows (`win32`) | `WeComWinAdapter` (Windows UIA) | 🟡 Skeleton reserved (`wecom_agent/adapters/wecom_win/adapter.py`) |
| Any OS | `MockAdapter` | ✅ Working (tests, CI, offline UI/Agent dev) |
