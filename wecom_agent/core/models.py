"""Unified cross-platform data models for wecom-agent."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@dataclass
class ChatSession:
    index: int
    name: str
    preview: str = ""
    time: str = ""
    unread: str = ""
    avatar_rect: Optional[Dict[str, int]] = None
    pinned: bool = False


@dataclass
class ChatMessage:
    index: int
    msg_type: str  # text | image | video | voice | media | attachment | system | unknown
    content: str
    sender: str = ""
    time: str = ""
    is_self: Optional[bool] = None
    media_rect: Optional[Dict[str, int]] = None
    avatar_rect: Optional[Dict[str, int]] = None
    quote: Optional[Dict[str, str]] = None
    reactions: Optional[List[Dict[str, Any]]] = None
    card: Optional[Dict[str, Any]] = None


@dataclass
class MemberInfo:
    index: int
    name: str
    status: str = "unknown"  # online | offline | unknown


@dataclass
class SendResult:
    ok: bool
    target: str
    content: str
    dry_run: bool = False
    detail: str = ""
    timestamp: str = field(default_factory=now_iso)


@dataclass
class CapabilityEntry:
    action: str
    status: str  # available | degraded | unsupported
    risk: str    # read | mutate_local | external_write | destructive
    reason: str = ""
    remediation: str = ""


@dataclass
class CapabilityManifest:
    adapter: str
    platform: str
    capabilities: List[CapabilityEntry] = field(default_factory=list)


@dataclass
class AdapterStatus:
    adapter: str
    platform: str
    connected: bool
    pid: Optional[int] = None
    current_chat: str = ""
    listening: bool = False
    listeners: List[str] = field(default_factory=list)
    capabilities: List[str] = field(default_factory=list)
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ListenerEvent:
    event_id: str
    type: str
    adapter: str
    chat: str
    message: ChatMessage
    timestamp: str = field(default_factory=now_iso)


@dataclass
class ActionError:
    code: str
    message: str
    remediation: str = ""


class IMAdapterError(RuntimeError):
    def __init__(self, message: str, code: str = "ADAPTER_ERROR", remediation: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.remediation = remediation
