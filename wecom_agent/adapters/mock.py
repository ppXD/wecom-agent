"""In-memory MockAdapter for CI, unit tests, and offline Web/Agent development."""

from __future__ import annotations

import uuid
from typing import Callable, Dict, List, Optional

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
            ],
        }
        self._members: Dict[str, List[MemberInfo]] = {
            "研發測試群": [
                MemberInfo(index=0, name="Alice", status="online"),
                MemberInfo(index=1, name="Bob", status="online"),
                MemberInfo(index=2, name="Charlie", status="offline"),
            ]
        }
        self._drafts: Dict[str, str] = {}
        self._current = "文件传输助手"
        self._listeners: Dict[str, Callable[[ListenerEvent], None]] = {}
        self._listening = False

    @property
    def adapter_id(self) -> str:
        return "mock"

    @property
    def adapter_name(self) -> str:
        return "MockAdapter (In-Memory Test Driver)"

    @property
    def platform_name(self) -> str:
        return "mock"

    def status(self) -> AdapterStatus:
        return AdapterStatus(
            adapter=self.adapter_name,
            platform=self.platform_name,
            connected=True,
            pid=0,
            current_chat=self._current,
            listening=self._listening,
            listeners=list(self._listeners.keys()),
            capabilities=[
                "system.status",
                "system.capabilities",
                "session.list",
                "session.switch",
                "message.list",
                "message.draft.get",
                "message.draft.set",
                "message.send",
                "group.members.list",
                "listener.add",
                "listener.remove",
                "listener.start",
                "listener.stop",
            ],
            extra={"mock": True, "screen_capture_enabled": False},
        )

    def capabilities(self) -> CapabilityManifest:
        actions = [
            ("system.status", "read"),
            ("system.capabilities", "read"),
            ("session.list", "read"),
            ("session.switch", "mutate_local"),
            ("message.list", "read"),
            ("message.draft.get", "read"),
            ("message.draft.set", "mutate_local"),
            ("message.send", "external_write"),
            ("group.members.list", "read"),
            ("listener.add", "mutate_local"),
            ("listener.remove", "mutate_local"),
            ("listener.start", "mutate_local"),
            ("listener.stop", "mutate_local"),
        ]
        return CapabilityManifest(
            adapter=self.adapter_id,
            platform=self.platform_name,
            capabilities=[CapabilityEntry(a, "available", r) for a, r in actions],
        )

    def get_current_chat(self) -> str:
        return self._current

    def list_sessions(self, limit: int = 30, offset: int = 0) -> List[ChatSession]:
        return self._sessions[offset : offset + limit]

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

    def get_messages(
        self, target: Optional[str] = None, limit: int = 30
    ) -> List[ChatMessage]:
        if target and not self.switch_chat(target):
            raise IMAdapterError(f"Chat not found: {target}", code="TARGET_NOT_FOUND")
        return self._messages.get(self._current, [])[-limit:]

    def get_draft(self, target: Optional[str] = None) -> str:
        chat = target or self._current
        return self._drafts.get(chat, "")

    def set_draft(self, content: str, target: Optional[str] = None) -> bool:
        chat = target or self._current
        self._drafts[chat] = content
        return True

    def send_message(
        self, content: str, target: Optional[str] = None, dry_run: bool = False
    ) -> SendResult:
        if target and not self.switch_chat(target):
            raise IMAdapterError(f"Chat not found: {target}", code="TARGET_NOT_FOUND")
        chat = self._current
        if not dry_run:
            msgs = self._messages.setdefault(chat, [])
            msg = ChatMessage(index=len(msgs), msg_type="text", content=content, is_self=True)
            msgs.append(msg)
            self._drafts[chat] = ""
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
        return SendResult(ok=True, target=chat, content=content, dry_run=dry_run, detail="mock")

    def list_group_members(
        self, target: Optional[str] = None, limit: int = 100
    ) -> List[MemberInfo]:
        chat = target or self._current
        return self._members.get(chat, [])[:limit]

    def add_listener(
        self, target: str, callback: Callable[[ListenerEvent], None]
    ) -> None:
        self._listeners[target] = callback

    def remove_listener(self, target: str) -> None:
        self._listeners.pop(target, None)

    def list_listeners(self) -> List[str]:
        return list(self._listeners.keys())

    def start_listening(self, interval: float = 1.5) -> None:
        self._listening = True

    def stop_listening(self) -> None:
        self._listening = False
