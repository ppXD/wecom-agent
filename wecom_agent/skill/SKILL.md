---
name: wecom-agent
description: Operate local WeCom (企业微信) safely via 53 generic MCP tools or CLI to read/search/filter/export sessions and messages, silently monitor burst/multi-video arrivals and batch-extract cached local media (video/image/audio/file) without moving the mouse, poll real-time events (including media.ready), send background HTTPS webhooks, digest unread chats, batch-transcribe voice, wait for replies, list group members/announcements, write drafts, and send text, @mentions, images, files, quote-replies, or forwards.
---

# WeCom Agent Skill

Use `wecom-agent` MCP tools (or `wecom-agent exec <action_id> '<json>'`) to operate the user's local WeCom desktop client through a single serialized, policy-guarded CommandBus backed by a local CQRS Shadow SQLite store (with persistent monotonic `media_ledger`) and read-only unencrypted local cache indexes.

## Available Tool Families (53 Generic Actions)
- **System**: `wecom_status`, `wecom_capabilities`, `wecom_activate_window`, `wecom_minimize_window`, `wecom_switch_nav_tab`
- **Sessions**: `wecom_list_sessions`, `wecom_list_unread_sessions`, `wecom_unread_digest`, `wecom_scroll_sessions`, `wecom_current_chat`, `wecom_switch_chat`, `wecom_search_sessions`, `wecom_clear_search`, `wecom_pin_session`, `wecom_mute_session`, `wecom_mark_session_read`
- **Messages (Read/Filter/Export/Media)**: `wecom_get_messages`, `wecom_filter_messages`, `wecom_export_chat`, `wecom_get_messages_since`, `wecom_load_more_history`, `wecom_scroll_messages_bottom`, `wecom_copy_message_text`, `wecom_transcribe_voice`, `wecom_transcribe_voices`, `wecom_wait_reply`, `wecom_open_media`, `wecom_extract_media`, `wecom_extract_media_batch`
- **Messages (Write/Media)**: `wecom_get_draft`, `wecom_set_draft`, `wecom_send_message`, `wecom_send_at_message`, `wecom_send_image`, `wecom_send_files`, `wecom_quote_reply`, `wecom_forward_message`, `wecom_recall_message`
- **Group**: `wecom_list_group_members`, `wecom_get_group_announcement`
- **Listeners & Events**: `wecom_list_listeners`, `wecom_set_listen_mode`, `wecom_add_listener`, `wecom_remove_listener`, `wecom_start_listening`, `wecom_stop_listening`, `wecom_poll_events`
- **Shadow CQRS & Zero-Mouse Background Cache/Index**: `wecom_search_history`, `wecom_shadow_status`, `wecom_list_cached_media`, `wecom_wait_cached_media`, `wecom_list_indexed_conversations`
- **Zero-UI Notifications**: `wecom_send_webhook`

## Multi-Video & Rapid-Burst Monitoring Playbook (Zero-Loss, Zero-Duplicate)

- **Continuous / rapid-burst video monitoring (works even for back-to-back sends, out-of-order large/small downloads, and muted background chats)**:
  1. Snapshot baseline cursor once: `cursor_seq = wecom_list_cached_media(limit=1).latest_cursor_seq` (or `since_seq = wecom_poll_events(wait_seconds=0).current_seq`).
  2. Poll with FIFO cursor queue — **never advance by wall-clock timestamps**:
     - Option A (cache ledger FIFO batch): `wecom_wait_cached_media(media_types=["video"], cursor_seq=cursor_seq, max_items=20, settle_window_seconds=1.0, wait_seconds=30)` → iterate every file in `items` in order, then set `cursor_seq = next_cursor_seq`.
     - Option B (real-time event stream): `wecom_poll_events(since_seq=since_seq, event_types=["media.ready", "message.created"], wait_seconds=30)` → process every `media.ready` event's `media.path`, then set `since_seq = next_seq`.
- **Multiple videos/files inside one chat (including identical durations or forwarded multi-video bundles)**:
  - Call `wecom_extract_media_batch(target="<chat>", msg_types=["video"], since_msg_index=..., wait_seconds=15)` instead of looping `wecom_extract_media`. It performs 1-to-1 non-colliding bijective matching and returns per-message `items` + flat FIFO `media_files` + `last_msg_index` + `next_cursor_seq`.

## Safe & Background-First Operating Workflow

1. **Check readiness**: Call `wecom_status` / `wecom_capabilities` when unsure about permissions or supported features.
2. **Prefer zero-mouse / zero-focus background primitives**:
   - Use `wecom_poll_events`, `wecom_search_history`, `wecom_list_indexed_conversations`, `wecom_list_cached_media`, `wecom_wait_cached_media`, and `wecom_extract_media_batch` to watch chats and retrieve downloaded videos/files/images/voices completely in the background without moving the mouse, touching the clipboard, or stealing focus.
   - Pass `allow_ui_fallback: false` to `wecom_extract_media` / `wecom_extract_media_batch` (and optionally set `WECOM_AGENT_NO_FOCUS_STEAL=1`) when strict silent background mode is required; any UI fallback automatically preserves and restores user focus, mouse cursor, and clipboard (`WECOM_AGENT_RESTORE_USER_CONTEXT=1` by default).
   - Use `wecom_send_webhook` (with `target: "self"` or `webhook_url`) for 100% UI-free delivery of text, markdown, native `@mentions` (`mentioned_list` / `mentioned_mobile_list`), images (`image_path`), and files (`file_path`), or pass `restore_chat: true` + `wait_idle_seconds` on `wecom_send_message`, `wecom_send_at_message`, `wecom_send_image`, `wecom_send_files`, `wecom_quote_reply`, or `wecom_forward_message` to avoid interrupting active typing.
   - `wecom_mark_session_read(read=true)` clears unread badges in background with 0 focus steal; `wecom_transcribe_voice(prefer_offline=true)` supports zero-UI offline ASR via local `Caches/Voices/` + Whisper / macOS `Speech.framework`.
3. **Verify exact target before sending**: Confirm exact chat names via `wecom_list_sessions` and member names via `wecom_list_group_members` before sending `@` mentions. Pass `expected_content` on `wecom_quote_reply`, `wecom_forward_message`, `wecom_recall_message`, and `wecom_extract_media`.
4. **Prefer drafts or `dry_run: true`**: Draft first or dry-run unless the user explicitly instructed sending.
5. **Destructive guard**: Never call `wecom_recall_message` without explicit user confirmation (`confirm: true`).
