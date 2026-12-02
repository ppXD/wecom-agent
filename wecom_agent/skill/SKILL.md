---
name: wecom-agent
description: Operate local WeCom (企业微信) safely via generic MCP tools or CLI to read sessions, inspect chat history, list group members, write drafts, and send messages.
---

# WeCom Agent Skill

Use the `wecom-agent` MCP tools (or `wecom-agent` CLI) to interact with the user's local WeCom desktop client through a serialized, policy-guarded CommandBus.

## Safe Operating Workflow

1. **Check readiness first**: Call `wecom_status` or `wecom_capabilities` if you are unsure whether WeCom is running or which capabilities are available on this OS.
2. **Read before acting**: Use `wecom_list_sessions`, `wecom_get_messages`, and `wecom_list_group_members` to confirm the exact contact/group name and conversation context before sending anything.
3. **Prefer drafts or dry-run for sensitive sends**:
   - When composing an important or unconfirmed message, prefer `wecom_set_draft` (writes into the input box without sending) or `wecom_send_message` with `dry_run: true`, then ask the user to confirm before sending for real.
   - Only call `wecom_send_message` with `dry_run: false` when the user has explicitly asked to send that message to that target.
4. **Avoid rapid focus thrashing**: `wecom_switch_chat` switches the user's visible desktop chat window. Batch reads per chat instead of bouncing rapidly across many chats.
5. **Handle permission errors gracefully**:
   - `PERMISSION_DENIED_ACCESSIBILITY`: Ask the user to enable Accessibility permission for the host app / terminal in macOS System Settings.
   - `ADAPTER_DISCONNECTED`: Ask the user to open and log into WeCom.
