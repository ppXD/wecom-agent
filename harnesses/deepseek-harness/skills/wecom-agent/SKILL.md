---
name: wecom-agent
description: Operate local WeCom (企业微信) safely via 48 generic MCP tools or CLI to read/search/filter/export sessions and messages, extract media (video/image/file), poll real-time events, digest unread chats, batch-transcribe voice, wait for replies, list group members/announcements, write drafts, and send text, @mentions, images, files, quote-replies, or forwards.
---

# WeCom Agent Skill

Use `wecom-agent` MCP tools (or `wecom-agent exec <action_id> '<json>'`) to operate the user's local WeCom desktop client through a single serialized, policy-guarded CommandBus backed by a local CQRS Shadow SQLite store.

## Available Tool Families (48 Generic Actions)
- **System**: `wecom_status`, `wecom_capabilities`, `wecom_activate_window`, `wecom_minimize_window`, `wecom_switch_nav_tab`
- **Sessions**: `wecom_list_sessions`, `wecom_list_unread_sessions`, `wecom_unread_digest`, `wecom_scroll_sessions`, `wecom_current_chat`, `wecom_switch_chat`, `wecom_search_sessions`, `wecom_clear_search`, `wecom_pin_session`, `wecom_mute_session`, `wecom_mark_session_read`
- **Messages (Read/Filter/Export/Media)**: `wecom_get_messages`, `wecom_filter_messages`, `wecom_export_chat`, `wecom_get_messages_since`, `wecom_load_more_history`, `wecom_scroll_messages_bottom`, `wecom_copy_message_text`, `wecom_transcribe_voice`, `wecom_transcribe_voices`, `wecom_wait_reply`, `wecom_open_media`, `wecom_extract_media`
- **Messages (Write/Media)**: `wecom_get_draft`, `wecom_set_draft`, `wecom_send_message`, `wecom_send_at_message`, `wecom_send_image`, `wecom_send_files`, `wecom_quote_reply`, `wecom_forward_message`, `wecom_recall_message`
- **Group**: `wecom_list_group_members`, `wecom_get_group_announcement`
- **Listeners & Events**: `wecom_list_listeners`, `wecom_set_listen_mode`, `wecom_add_listener`, `wecom_remove_listener`, `wecom_start_listening`, `wecom_stop_listening`, `wecom_poll_events`
- **Shadow CQRS Search**: `wecom_search_history`, `wecom_shadow_status`

## Safe Operating Workflow

1. **Check readiness**: Call `wecom_status` / `wecom_capabilities` when unsure about permissions or supported features.
2. **Read & filter before switching**: Prefer `wecom_search_history` / `wecom_filter_messages(freshness="cache")` / `wecom_poll_events` before touching active WeCom UI.
3. **Verify exact target before sending**: Confirm exact chat names via `wecom_list_sessions` and member names via `wecom_list_group_members` before sending `@` mentions. Pass `expected_content` on `wecom_quote_reply`, `wecom_forward_message`, `wecom_recall_message`, and `wecom_extract_media`.
4. **Prefer drafts or `dry_run: true`**: Draft first or dry-run unless the user explicitly instructed sending.
5. **Destructive guard**: Never call `wecom_recall_message` without explicit user confirmation (`confirm: true`).
