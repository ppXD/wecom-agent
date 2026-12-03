"""Full in-memory MockAdapter supporting all 38 generic IM actions for CI & offline dev."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Union

from ..core.adapter import BaseIMAdapter
from ..core.models import (
    AdapterStatus,
    CapabilityEntry,
    CapabilityManifest,
    ChatMessage,
    ChatSession,
    IMAdapterError,
    ListenerEvent,
    MemberInfo,
    SendResult,
)

_SPEC_PATH = Path(__file__).resolve().parent.parent / "spec" / "actions.schema.json"


class MockAdapter(BaseIMAdapter):
    def __init__(self) -> None:
        self._sessions: List[ChatSession] = [
            ChatSession(index=0, name="文件传输助手", preview="歡迎使用 wecom-agent", time="09:00", unread=""),
            ChatSession(index=1, name="研發測試群", preview="Alice: 部署完成", time="09:10", unread="2"),
        ]
        self._messages: Dict[str, List[ChatMessage]] = {
            "文件传输助手": [
                ChatMessage(index=0, msg_type="text", content="歡迎使用 wecom-agent", time="09:00", is_self=True),
            ],
            "研發測試群": [
                ChatMessage(index=0, msg_type="text", content="部署完成", sender="Alice", time="09:10", is_self=False),
                ChatMessage(index=1, msg_type="image", content="[圖片 320×240]", sender="Bob", time="09:11", is_self=False),
                ChatMessage(index=2, msg_type="voice", content="[語音 5\"]", sender="Alice", time="09:12", is_self=False),
            ],
        }
        self._members: Dict[str, List[MemberInfo]] = {
            "研發測試群": [
                MemberInfo(index=0, name="Alice", status="online"),
                MemberInfo(index=1, name="Bob", status="online"),
                MemberInfo(index=2, name="Charlie", status="offline"),
            ]
        }
        self._announcements: Dict[str, str] = {"研發測試群": "群公告：週五下午 5 點發版"}
        self._drafts: Dict[str, str] = {}
        self._current = "文件传输助手"
        self._listeners: Dict[str, Callable[[ListenerEvent], None]] = {}
        self._listen_mode = "whitelist"
        self._filter_mute = True
        self._listening = False
        self._cached_media: List[Dict[str, object]] = []
        self._indexed_conversations: List[Dict[str, object]] = [
            {"conv_id": "mock_0", "conv_name": "文件传输助手", "conv_type": 0, "chunk_count": 5, "last_active_ts": 0, "last_active": "", "senders_sample": []},
            {"conv_id": "mock_1", "conv_name": "研發測試群", "conv_type": 1, "chunk_count": 12, "last_active_ts": 0, "last_active": "", "senders_sample": ["Alice", "Bob"]},
        ]

    @property
    def adapter_id(self) -> str:
        return "mock"

    @property
    def adapter_name(self) -> str:
        return "MockAdapter (In-Memory Full Driver)"

    @property
    def platform_name(self) -> str:
        return "mock"

    def status(self) -> AdapterStatus:
        caps = [c.action for c in self.capabilities().capabilities]
        return AdapterStatus(
            adapter=self.adapter_name,
            platform=self.platform_name,
            connected=True,
            pid=0,
            current_chat=self._current,
            listening=self._listening,
            listeners=list(self._listeners.keys()),
            capabilities=caps,
            extra={"mock": True, "screen_capture_enabled": False, "listen_mode": self._listen_mode},
        )

    def capabilities(self) -> CapabilityManifest:
        specs = json.loads(_SPEC_PATH.read_text(encoding="utf-8")).get("actions", [])
        return CapabilityManifest(
            adapter=self.adapter_id,
            platform=self.platform_name,
            capabilities=[CapabilityEntry(s["id"], "available", s.get("risk", "read")) for s in specs],
        )

    def activate_window(self) -> bool:
        return True

    def minimize_window(self) -> bool:
        return True

    def switch_nav_tab(self, tab: Union[str, int]) -> bool:
        return True

    def get_current_chat(self) -> str:
        return self._current

    def list_sessions(self, limit: int = 30, offset: int = 0) -> List[ChatSession]:
        return self._sessions[offset : offset + limit]

    def scroll_sessions(self, direction: str = "down", steps: int = 5) -> bool:
        return True

    def switch_chat(
        self, target: str, exact: bool = False, row_index: Optional[int] = None
    ) -> bool:
        if row_index is not None and 0 <= row_index < len(self._sessions):
            self._current = self._sessions[row_index].name
            return True
        for s in self._sessions:
            if (exact and s.name == target) or (not exact and (s.name == target or target in s.name)):
                self._current = s.name
                return True
        return False

    def search_sessions(self, keyword: str, auto_open: bool = False) -> List[str]:
        matches = [s.name for s in self._sessions if keyword.lower() in s.name.lower()]
        if auto_open and matches:
            self._current = matches[0]
        return matches

    def clear_search(self) -> bool:
        return True

    def pin_session(self, target: str, pinned: bool = True) -> bool:
        return True

    def mute_session(self, target: str, muted: bool = True) -> bool:
        return True

    def mark_session_read(self, target: str, read: bool = True) -> bool:
        for s in self._sessions:
            if target in s.name:
                s.unread = "" if read else "1"
                return True
        return False

    def get_messages(self, target: Optional[str] = None, limit: int = 30) -> List[ChatMessage]:
        if target and not self.switch_chat(target):
            raise IMAdapterError(f"Chat not found: {target}", code="TARGET_NOT_FOUND")
        return self._messages.get(self._current, [])[-limit:]

    def load_more_history(self, pages: int = 1, limit: int = 60) -> List[ChatMessage]:
        return self.get_messages(limit=limit)

    def scroll_messages_bottom(self) -> bool:
        return True

    def copy_message_text(self, msg_index: int) -> str:
        msgs = self._messages.get(self._current, [])
        if not (0 <= msg_index < len(msgs)):
            raise IMAdapterError("Invalid msg_index", code="INVALID_PARAMS")
        return msgs[msg_index].content

    def transcribe_voice_message(self, msg_index: int) -> str:
        return f"[轉譯文字 row={msg_index}]"

    def open_message_media(self, msg_index: int) -> bool:
        return True

    def extract_message_media(
        self,
        msg_index: int,
        out_dir: str,
        expected_content: Optional[str] = None,
        allow_ui_fallback: bool = True,
        since_ts: Optional[float] = None,
    ) -> Dict[str, object]:
        msgs = self._messages.get(self._current, [])
        if not (0 <= msg_index < len(msgs)):
            raise IMAdapterError("Invalid msg_index", code="INVALID_PARAMS")
        m = msgs[msg_index]
        if expected_content and expected_content not in m.content:
            raise IMAdapterError("Message content mismatch", code="STALE_MESSAGE_INDEX")
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        is_vid = m.msg_type == "video" or (m.card and m.card.get("file_type") == "video")
        ext = ".mp4" if is_vid else (".png" if m.msg_type in ("image", "media") else ".bin")
        kind = "video" if is_vid else ("image" if m.msg_type in ("image", "media") else "file")
        dest = out / f"mock_row_{msg_index}{ext}"
        payload = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" if is_vid else b"\x89PNG\r\n\x1a\nMOCK"
        dest.write_bytes(payload)
        return {
            "kind": kind,
            "path": str(dest),
            "filename": dest.name,
            "size_bytes": len(payload),
            "mime_type": "video/mp4" if is_vid else ("image/png" if kind == "image" else "application/octet-stream"),
            "source": "mock_cache" if not allow_ui_fallback else "mock",
        }

    def plaintext_index_stats(self) -> Dict[str, object]:
        return {
            "available": True,
            "active_profile": "mock",
            "apfs_clone_supported": False,
            "local_storage_index": {"available": True, "records": len(self._cached_media)},
            "ai_chunks_index": {"available": True, "chunks": len(self._indexed_conversations), "cached_conversations": len(self._indexed_conversations)},
        }

    def search_plaintext_conversations(self, keyword: Optional[str] = None, limit: int = 50) -> List[Dict[str, object]]:
        q = (keyword or "").strip().lower()
        items = self._indexed_conversations
        if q:
            items = [
                c
                for c in items
                if q in str(c.get("conv_name", "")).lower()
                or q in str(c.get("conv_id", "")).lower()
                or any(q in str(s).lower() for s in (c.get("senders_sample") or []))
            ]
        return list(items[: max(1, int(limit))])

    def find_cached_media(
        self,
        *,
        media_types: Optional[Sequence[str]] = None,
        filename: Optional[str] = None,
        ext: Optional[str] = None,
        min_size: int = 0,
        max_size: Optional[int] = None,
        since_ts: Optional[float] = None,
        include_duration: bool = False,
        exclude_paths: Optional[Sequence[str]] = None,
        order: str = "desc",
        limit: int = 30,
    ) -> List[Dict[str, object]]:
        types_set = {t.lower() for t in (media_types or []) if t} or None
        excl = {str(p).strip() for p in (exclude_paths or ()) if str(p or "").strip()}
        out: List[Dict[str, object]] = []
        for item in self._cached_media:
            if str(item.get("path", "")) in excl:
                continue
            if types_set and str(item.get("kind", "")).lower() not in types_set:
                continue
            if filename and filename.lower() not in str(item.get("filename", "")).lower():
                continue
            if ext:
                want = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
                if str(item.get("ext", "")).lower() != want:
                    continue
            sz = int(item.get("size_bytes", 0))
            if min_size > 0 and sz < min_size:
                continue
            if max_size is not None and sz > max_size:
                continue
            if since_ts is not None and float(item.get("mtime_ts", 0.0)) < float(since_ts):
                continue
            out.append(dict(item))
        if str(order).lower() == "asc":
            out.sort(key=lambda x: (float(x.get("mtime_ts", 0.0)), str(x.get("path", ""))))
        else:
            out.sort(key=lambda x: (-float(x.get("mtime_ts", 0.0)), str(x.get("path", ""))))
        return out[: max(1, int(limit))]

    def wait_for_cached_media(
        self,
        *,
        media_types: Optional[Sequence[str]] = None,
        filename: Optional[str] = None,
        ext: Optional[str] = None,
        since_ts: Optional[float] = None,
        duration_seconds: Optional[float] = None,
        duration_tolerance: float = 2.5,
        min_size: int = 1,
        wait_seconds: float = 15.0,
        poll_interval: float = 0.5,
        stable_seconds: float = 0.6,
        copy_to_dir: Optional[str] = None,
        exclude_paths: Optional[Sequence[str]] = None,
        max_items: int = 1,
        settle_window_seconds: float = 0.0,
    ) -> Dict[str, object]:
        import time as _t

        target_max = max(1, min(50, int(max_items or 1)))
        deadline = _t.perf_counter() + max(0.0, min(5.0, float(wait_seconds)))
        while True:
            hits = self.find_cached_media(
                media_types=media_types,
                filename=filename,
                ext=ext,
                min_size=min_size,
                since_ts=since_ts,
                include_duration=True,
                exclude_paths=exclude_paths,
                order="asc",
                limit=max(20, target_max * 2),
            )
            matched: List[Dict[str, object]] = []
            for h in hits:
                if duration_seconds is not None and duration_seconds > 0:
                    d = h.get("duration_seconds")
                    if d is None or abs(float(d) - float(duration_seconds)) > float(duration_tolerance):
                        continue
                matched.append(h)
            if matched:
                batch = matched[:target_max]
                return {
                    "found": True,
                    "timed_out": False,
                    "count": len(batch),
                    "media": batch[0],
                    "items": batch,
                    "inflight_count": 0,
                    "remaining_ready_count": max(0, len(matched) - len(batch)),
                }
            rem = deadline - _t.perf_counter()
            if rem <= 0:
                return {"found": False, "timed_out": True, "count": 0, "media": None, "items": [], "inflight_count": 0, "remaining_ready_count": 0}
            _t.sleep(min(max(0.02, float(poll_interval)), rem))

    def get_draft(self, target: Optional[str] = None) -> str:
        return self._drafts.get(target or self._current, "")

    def set_draft(self, content: str, target: Optional[str] = None) -> bool:
        self._drafts[target or self._current] = content
        return True

    def _append_msg(self, chat: str, msg_type: str, content: str) -> ChatMessage:
        msgs = self._messages.setdefault(chat, [])
        msg = ChatMessage(index=len(msgs), msg_type=msg_type, content=content, is_self=True)
        msgs.append(msg)
        if self._listening and chat in self._listeners:
            self._listeners[chat](
                ListenerEvent(
                    event_id=f"evt_{uuid.uuid4().hex[:10]}",
                    type="message.received",
                    adapter=self.adapter_id,
                    chat=chat,
                    message=msg,
                )
            )
        return msg

    def send_message(self, content: str, target: Optional[str] = None, dry_run: bool = False) -> SendResult:
        if target and not self.switch_chat(target):
            raise IMAdapterError(f"Chat not found: {target}", code="TARGET_NOT_FOUND")
        chat = self._current
        if not dry_run:
            self._append_msg(chat, "text", content)
            self._drafts[chat] = ""
        return SendResult(ok=True, target=chat, content=content, dry_run=dry_run, detail="mock")

    def send_at_message(
        self, content: str, at_members: Sequence[str], target: Optional[str] = None, dry_run: bool = False
    ) -> SendResult:
        text = " ".join(f"@{m.lstrip('@')}" for m in at_members) + (f" {content}" if content else "")
        return self.send_message(text, target=target, dry_run=dry_run)

    def send_image(self, image_path: str, target: Optional[str] = None, dry_run: bool = False) -> SendResult:
        if target and not self.switch_chat(target):
            raise IMAdapterError(f"Chat not found: {target}", code="TARGET_NOT_FOUND")
        chat = self._current
        label = f"[image: {Path(image_path).name}]"
        if not dry_run:
            self._append_msg(chat, "image", label)
        return SendResult(ok=True, target=chat, content=label, dry_run=dry_run, detail="mock")

    def send_files(self, filepaths: Sequence[str], target: Optional[str] = None, dry_run: bool = False) -> SendResult:
        if target and not self.switch_chat(target):
            raise IMAdapterError(f"Chat not found: {target}", code="TARGET_NOT_FOUND")
        chat = self._current
        label = "[files: " + ", ".join(Path(p).name for p in filepaths) + "]"
        if not dry_run:
            self._append_msg(chat, "media", label)
        return SendResult(ok=True, target=chat, content=label, dry_run=dry_run, detail="mock")

    def quote_reply(self, msg_index: int, content: str, dry_run: bool = False) -> SendResult:
        return self.send_message(f"[引用#{msg_index}] {content}", dry_run=dry_run)

    def forward_message(self, msg_index: int, targets: Sequence[str], dry_run: bool = False) -> SendResult:
        return SendResult(ok=True, target=", ".join(targets), content=f"[forward#{msg_index}]", dry_run=dry_run, detail="mock")

    def recall_message(self, msg_index: int, confirm: bool = False) -> bool:
        if not confirm:
            raise IMAdapterError("recall requires confirm=True", code="POLICY_BLOCKED")
        msgs = self._messages.get(self._current, [])
        if 0 <= msg_index < len(msgs):
            msgs.pop(msg_index)
            return True
        return False

    def list_group_members(self, target: Optional[str] = None, limit: int = 100) -> List[MemberInfo]:
        return self._members.get(target or self._current, [])[:limit]

    def get_group_announcement(self, target: Optional[str] = None) -> str:
        return self._announcements.get(target or self._current, "")

    def add_listener(self, target: str, callback: Callable[[ListenerEvent], None]) -> None:
        self._listeners[target] = callback

    def remove_listener(self, target: str) -> None:
        self._listeners.pop(target, None)

    def list_listeners(self) -> List[str]:
        return list(self._listeners.keys())

    def set_listen_mode(self, mode: str = "whitelist", filter_mute: bool = True) -> None:
        self._listen_mode = mode
        self._filter_mute = filter_mute

    def get_listen_mode(self) -> tuple[str, bool]:
        return (self._listen_mode, self._filter_mute)

    def start_listening(self, interval: float = 1.5) -> None:
        self._listening = True

    def stop_listening(self) -> None:
        self._listening = False
