"""Generic BaseIMAdapter contract for macOS, Windows, Official API, and Mock drivers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Callable, List, Optional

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


class BaseIMAdapter(ABC):
    """Abstract base contract implemented by every IM platform adapter.

    Core methods are abstract; extended/platform-specific operations have explicit
    `CAPABILITY_UNSUPPORTED` defaults so adapters can progressively implement them
    while advertising exact support via `capabilities()`.
    """

    @property
    @abstractmethod
    def adapter_id(self) -> str:
        """Stable machine ID, e.g. 'wecom_mac', 'wecom_win', 'mock'."""

    @property
    @abstractmethod
    def adapter_name(self) -> str:
        """Human-readable adapter description."""

    @property
    @abstractmethod
    def platform_name(self) -> str:
        """Target OS or transport platform, e.g. 'darwin', 'win32', 'mock'."""

    @abstractmethod
    def status(self) -> AdapterStatus: ...

    @abstractmethod
    def capabilities(self) -> CapabilityManifest: ...

    @abstractmethod
    def get_current_chat(self) -> str: ...

    @abstractmethod
    def list_sessions(self, limit: int = 30, offset: int = 0) -> List[ChatSession]: ...

    @abstractmethod
    def switch_chat(
        self, target: str, exact: bool = False, row_index: Optional[int] = None
    ) -> bool: ...

    @abstractmethod
    def get_messages(
        self, target: Optional[str] = None, limit: int = 30
    ) -> List[ChatMessage]: ...

    @abstractmethod
    def send_message(
        self, content: str, target: Optional[str] = None, dry_run: bool = False
    ) -> SendResult: ...

    @abstractmethod
    def add_listener(
        self, target: str, callback: Callable[[ListenerEvent], None]
    ) -> None: ...

    @abstractmethod
    def remove_listener(self, target: str) -> None: ...

    @abstractmethod
    def list_listeners(self) -> List[str]: ...

    @abstractmethod
    def start_listening(self, interval: float = 1.5) -> None: ...

    @abstractmethod
    def stop_listening(self) -> None: ...

    # --- Optional granular capabilities (override when supported) ---

    def get_draft(self, target: Optional[str] = None) -> str:
        raise IMAdapterError("get_draft is not implemented by this adapter", code="CAPABILITY_UNSUPPORTED")

    def set_draft(self, content: str, target: Optional[str] = None) -> bool:
        raise IMAdapterError("set_draft is not implemented by this adapter", code="CAPABILITY_UNSUPPORTED")

    def list_group_members(
        self, target: Optional[str] = None, limit: int = 100
    ) -> List[MemberInfo]:
        raise IMAdapterError("list_group_members is not implemented by this adapter", code="CAPABILITY_UNSUPPORTED")

    def capture_media_thumbnail(self, x: float, y: float, w: float, h: float) -> Optional[bytes]:
        return None
