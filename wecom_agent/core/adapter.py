"""Generic IM capability protocols (ISP) & BaseIMAdapter contract."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence, Union, runtime_checkable

from .models import (
    AdapterStatus,
    CapabilityManifest,
    ChatMessage,
    ChatSession,
    IMAdapterError,
    ListenerEvent,
    MemberInfo,
    SendResult,
)


# ---------------------------------------------------------------------------
# Segregated Capability Protocols (Interface Segregation Principle)
# Custom adapters or consumers can type-check/implement only what they need.
# ---------------------------------------------------------------------------


@runtime_checkable
class SessionReadable(Protocol):
    def get_current_chat(self) -> str: ...
    def list_sessions(self, limit: int = 30, offset: int = 0) -> List[ChatSession]: ...
    def list_unread_sessions(self, limit: int = 50, include_muted: bool = True) -> List[ChatSession]: ...
    def switch_chat(self, target: str, exact: bool = False, row_index: Optional[int] = None) -> bool: ...


@runtime_checkable
class SessionManageable(Protocol):
    def scroll_sessions(self, direction: str = "down", steps: int = 5) -> bool: ...
    def search_sessions(self, keyword: str, auto_open: bool = False) -> List[str]: ...
    def clear_search(self) -> bool: ...
    def pin_session(self, target: str, pinned: bool = True) -> bool: ...
    def mute_session(self, target: str, muted: bool = True) -> bool: ...
    def mark_session_read(self, target: str, read: bool = True) -> bool: ...


@runtime_checkable
class MessageReadable(Protocol):
    def get_messages(self, target: Optional[str] = None, limit: int = 30) -> List[ChatMessage]: ...
    def load_more_history(self, pages: int = 1, limit: int = 60) -> List[ChatMessage]: ...
    def scroll_messages_bottom(self) -> bool: ...
    def copy_message_text(self, msg_index: int) -> str: ...
    def transcribe_voice_message(self, msg_index: int) -> str: ...


@runtime_checkable
class MessageWritable(Protocol):
    def get_draft(self, target: Optional[str] = None) -> str: ...
    def set_draft(self, content: str, target: Optional[str] = None) -> bool: ...
    def send_message(self, content: str, target: Optional[str] = None, dry_run: bool = False) -> SendResult: ...
    def send_at_message(
        self, content: str, at_members: Sequence[str], target: Optional[str] = None, dry_run: bool = False
    ) -> SendResult: ...
    def send_image(self, image_path: str, target: Optional[str] = None, dry_run: bool = False) -> SendResult: ...
    def send_files(
        self, filepaths: Sequence[str], target: Optional[str] = None, dry_run: bool = False
    ) -> SendResult: ...
    def quote_reply(
        self, msg_index: int, content: str, dry_run: bool = False, expected_content: Optional[str] = None
    ) -> SendResult: ...
    def forward_message(
        self, msg_index: int, targets: Sequence[str], dry_run: bool = False, expected_content: Optional[str] = None
    ) -> SendResult: ...
    def recall_message(
        self, msg_index: int, confirm: bool = False, expected_content: Optional[str] = None
    ) -> bool: ...


@runtime_checkable
class MediaCapable(Protocol):
    def open_message_media(self, msg_index: int) -> bool: ...
    def capture_media_thumbnail(self, x: float, y: float, w: float, h: float) -> Optional[bytes]: ...
    def capture_session_avatars(
        self, offset: int = 0, limit: int = 40, skip_names: Optional[Sequence[str]] = None
    ) -> Dict[str, bytes]: ...
    def capture_message_assets(
        self,
        limit: int = 40,
        skip_avatar_keys: Optional[Sequence[str]] = None,
        skip_media_indices: Optional[Sequence[int]] = None,
    ) -> Dict[str, Any]: ...
    def extract_message_media(self, msg_index: int, out_dir: str) -> Dict[str, Any]: ...


@runtime_checkable
class GroupReadable(Protocol):
    def list_group_members(self, target: Optional[str] = None, limit: int = 100) -> List[MemberInfo]: ...
    def get_group_announcement(self, target: Optional[str] = None) -> str: ...


@runtime_checkable
class EventListenable(Protocol):
    def add_listener(self, target: str, callback: Callable[[ListenerEvent], None]) -> None: ...
    def remove_listener(self, target: str) -> None: ...
    def list_listeners(self) -> List[str]: ...
    def set_listen_mode(self, mode: str = "whitelist", filter_mute: bool = True) -> None: ...
    def get_listen_mode(self) -> tuple[str, bool]: ...
    def start_listening(self, interval: float = 1.5) -> None: ...
    def stop_listening(self) -> None: ...


@runtime_checkable
class BackgroundSyncable(Protocol):
    def activity_fingerprint(self) -> int: ...
    def session_total_count(self) -> int: ...
    def user_idle_seconds(self) -> float: ...
    def has_foreground_waiters(self) -> bool: ...
    def list_sessions_background(self, limit: int = 30, offset: int = 0) -> List[ChatSession]: ...
    def get_messages_background(self, limit: int = 30) -> List[ChatMessage]: ...


class BaseIMAdapter(ABC):
    """Abstract base contract implemented by every IM platform adapter.

    Subclasses only need to implement the minimal abstract core methods; all optional
    capabilities default cleanly to `CAPABILITY_UNSUPPORTED` or sensible no-ops.
    """

    @property
    @abstractmethod
    def adapter_id(self) -> str: ...

    @property
    @abstractmethod
    def adapter_name(self) -> str: ...

    @property
    @abstractmethod
    def platform_name(self) -> str: ...

    # --- 1. System & Window ---
    @abstractmethod
    def status(self) -> AdapterStatus: ...

    @abstractmethod
    def capabilities(self) -> CapabilityManifest: ...

    def activate_window(self) -> bool:
        raise IMAdapterError("activate_window not supported", code="CAPABILITY_UNSUPPORTED")

    def minimize_window(self) -> bool:
        raise IMAdapterError("minimize_window not supported", code="CAPABILITY_UNSUPPORTED")

    def switch_nav_tab(self, tab: Union[str, int]) -> bool:
        raise IMAdapterError("switch_nav_tab not supported", code="CAPABILITY_UNSUPPORTED")

    # --- 2. Sessions & Navigation ---
    @abstractmethod
    def get_current_chat(self) -> str: ...

    @abstractmethod
    def list_sessions(self, limit: int = 30, offset: int = 0) -> List[ChatSession]: ...

    def list_unread_sessions(self, limit: int = 50, include_muted: bool = True) -> List[ChatSession]:
        return [s for s in self.list_sessions(limit=limit) if s.unread]

    def scroll_sessions(self, direction: str = "down", steps: int = 5) -> bool:
        raise IMAdapterError("scroll_sessions not supported", code="CAPABILITY_UNSUPPORTED")

    @abstractmethod
    def switch_chat(
        self, target: str, exact: bool = False, row_index: Optional[int] = None
    ) -> bool: ...

    def search_sessions(self, keyword: str, auto_open: bool = False) -> List[str]:
        raise IMAdapterError("search_sessions not supported", code="CAPABILITY_UNSUPPORTED")

    def clear_search(self) -> bool:
        raise IMAdapterError("clear_search not supported", code="CAPABILITY_UNSUPPORTED")

    def pin_session(self, target: str, pinned: bool = True) -> bool:
        raise IMAdapterError("pin_session not supported", code="CAPABILITY_UNSUPPORTED")

    def mute_session(self, target: str, muted: bool = True) -> bool:
        raise IMAdapterError("mute_session not supported", code="CAPABILITY_UNSUPPORTED")

    def mark_session_read(self, target: str, read: bool = True) -> bool:
        raise IMAdapterError("mark_session_read not supported", code="CAPABILITY_UNSUPPORTED")

    # --- 3. Messages: Read & History & Media ---
    @abstractmethod
    def get_messages(
        self, target: Optional[str] = None, limit: int = 30
    ) -> List[ChatMessage]: ...

    def load_more_history(self, pages: int = 1, limit: int = 60) -> List[ChatMessage]:
        raise IMAdapterError("load_more_history not supported", code="CAPABILITY_UNSUPPORTED")

    def scroll_messages_bottom(self) -> bool:
        raise IMAdapterError("scroll_messages_bottom not supported", code="CAPABILITY_UNSUPPORTED")

    def copy_message_text(self, msg_index: int) -> str:
        raise IMAdapterError("copy_message_text not supported", code="CAPABILITY_UNSUPPORTED")

    def transcribe_voice_message(self, msg_index: int) -> str:
        raise IMAdapterError("transcribe_voice_message not supported", code="CAPABILITY_UNSUPPORTED")

    def open_message_media(self, msg_index: int) -> bool:
        raise IMAdapterError("open_message_media not supported", code="CAPABILITY_UNSUPPORTED")

    def capture_media_thumbnail(self, x: float, y: float, w: float, h: float) -> Optional[bytes]:
        return None

    def capture_session_avatars(
        self, offset: int = 0, limit: int = 40, skip_names: Optional[Sequence[str]] = None
    ) -> Dict[str, bytes]:
        return {}

    def capture_message_avatars(
        self, limit: int = 40, skip_keys: Optional[Sequence[str]] = None
    ) -> Dict[str, bytes]:
        return {}

    def capture_message_assets(
        self,
        limit: int = 40,
        skip_avatar_keys: Optional[Sequence[str]] = None,
        skip_media_indices: Optional[Sequence[int]] = None,
    ) -> Dict[str, Any]:
        return {"avatars": self.capture_message_avatars(limit=limit, skip_keys=skip_avatar_keys), "media": {}}

    def extract_message_media(self, msg_index: int, out_dir: str) -> Dict[str, Any]:
        raise IMAdapterError("extract_message_media not supported", code="CAPABILITY_UNSUPPORTED")

    # --- 4. Messages: Draft, Send, Rich Media & Interactive ---
    def get_draft(self, target: Optional[str] = None) -> str:
        raise IMAdapterError("get_draft not supported", code="CAPABILITY_UNSUPPORTED")

    def set_draft(self, content: str, target: Optional[str] = None) -> bool:
        raise IMAdapterError("set_draft not supported", code="CAPABILITY_UNSUPPORTED")

    @abstractmethod
    def send_message(
        self, content: str, target: Optional[str] = None, dry_run: bool = False
    ) -> SendResult: ...

    def send_at_message(
        self,
        content: str,
        at_members: Sequence[str],
        target: Optional[str] = None,
        dry_run: bool = False,
    ) -> SendResult:
        raise IMAdapterError("send_at_message not supported", code="CAPABILITY_UNSUPPORTED")

    def send_image(
        self, image_path: str, target: Optional[str] = None, dry_run: bool = False
    ) -> SendResult:
        raise IMAdapterError("send_image not supported", code="CAPABILITY_UNSUPPORTED")

    def send_files(
        self, filepaths: Sequence[str], target: Optional[str] = None, dry_run: bool = False
    ) -> SendResult:
        raise IMAdapterError("send_files not supported", code="CAPABILITY_UNSUPPORTED")

    def quote_reply(
        self, msg_index: int, content: str, dry_run: bool = False, expected_content: Optional[str] = None
    ) -> SendResult:
        raise IMAdapterError("quote_reply not supported", code="CAPABILITY_UNSUPPORTED")

    def forward_message(
        self, msg_index: int, targets: Sequence[str], dry_run: bool = False, expected_content: Optional[str] = None
    ) -> SendResult:
        raise IMAdapterError("forward_message not supported", code="CAPABILITY_UNSUPPORTED")

    def recall_message(
        self, msg_index: int, confirm: bool = False, expected_content: Optional[str] = None
    ) -> bool:
        raise IMAdapterError("recall_message not supported", code="CAPABILITY_UNSUPPORTED")

    # --- 5. Group & Contacts ---
    def list_group_members(
        self, target: Optional[str] = None, limit: int = 100
    ) -> List[MemberInfo]:
        raise IMAdapterError("list_group_members not supported", code="CAPABILITY_UNSUPPORTED")

    def get_group_announcement(self, target: Optional[str] = None) -> str:
        raise IMAdapterError("get_group_announcement not supported", code="CAPABILITY_UNSUPPORTED")

    # --- 6. Listeners & Events ---
    @abstractmethod
    def add_listener(
        self, target: str, callback: Callable[[ListenerEvent], None]
    ) -> None: ...

    @abstractmethod
    def remove_listener(self, target: str) -> None: ...

    @abstractmethod
    def list_listeners(self) -> List[str]: ...

    def set_listen_mode(self, mode: str = "whitelist", filter_mute: bool = True) -> None:
        raise IMAdapterError("set_listen_mode not supported", code="CAPABILITY_UNSUPPORTED")

    def get_listen_mode(self) -> tuple[str, bool]:
        return ("whitelist", True)

    @abstractmethod
    def start_listening(self, interval: float = 1.5) -> None: ...

    @abstractmethod
    def stop_listening(self) -> None: ...

    # --- 7. Generic CQRS Read-Model Sync Hooks (Platform-Agnostic Public Contract) ---
    def activity_fingerprint(self) -> int:
        """Return a cheap monotonic activity token (e.g. OS stat mtime_ns or webhook seq) to wake the CQRS syncer."""
        return 0

    def session_total_count(self) -> int:
        """Return total available sessions in the IM client for background lazy-sweep progress tracking."""
        return 0

    def user_idle_seconds(self) -> float:
        """Return seconds since last local user HID activity for safe idle background hydration."""
        return 0.0

    def has_foreground_waiters(self) -> bool:
        """Return True if a foreground user/API request is currently waiting for adapter access."""
        return False

    def list_sessions_background(self, limit: int = 30, offset: int = 0) -> List[ChatSession]:
        """Background-priority session scan (yields to foreground requests on UI-locked adapters)."""
        return self.list_sessions(limit=limit, offset=offset)

    def get_messages_background(self, limit: int = 30) -> List[ChatMessage]:
        """Background-priority active-chat read (yields to foreground requests on UI-locked adapters)."""
        return self.get_messages(limit=limit)

    # --- 8. Optional Read-Only Plaintext Local Index Hooks (Zero-UI Auxiliary Metadata) ---
    def plaintext_index_stats(self) -> Dict[str, Any]:
        """Return PII-free stats for any unencrypted native local SQLite auxiliary indexes."""
        return {}

    def search_plaintext_conversations(self, keyword: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        """List/filter conversation metadata from unencrypted local auxiliary indexes (zero UI touch)."""
        return []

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
    ) -> List[Dict[str, Any]]:
        """Query locally cached media/file metadata from unencrypted local indexes (zero UI touch)."""
        return []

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
    ) -> Dict[str, Any]:
        """Non-blocking wait for one or more matching local cached media files (zero UI/mouse touch)."""
        return {"found": False, "timed_out": True, "count": 0, "media": None, "items": []}
