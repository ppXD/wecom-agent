"""Windows WeCom (企业微信 / WXWork.exe) adapter skeleton via Windows UI Automation (UIA).

To complete Windows support:
1. Install optional extra on Windows: `pip install "wecom-agent[win]"` (installs `uiautomation`).
2. Inspect `WXWork.exe` control names/ClassNames using Windows `Inspect.exe` or `uiautomation`.
3. Fill in `_locate_window()`, `list_sessions()`, `switch_chat()`, `get_messages()`, `send_message()`.
"""

from __future__ import annotations

import sys
from typing import Callable, List, Optional

from ...core.adapter import BaseIMAdapter
from ...core.models import (
    AdapterStatus,
    CapabilityEntry,
    CapabilityManifest,
    ChatMessage,
    ChatSession,
    IMAdapterError,
    ListenerEvent,
    SendResult,
)


class WeComWinAdapter(BaseIMAdapter):
    """Cross-platform placeholder & UIA skeleton for Windows 企业微信 (WXWork.exe)."""

    def __init__(self, pid: Optional[int] = None) -> None:
        self.pid = pid
        self._listeners: List[str] = []
        self._listening = False
        if sys.platform != "win32":
            raise IMAdapterError(
                "WeComWinAdapter can only run on Windows (win32).",
                code="UNSUPPORTED_PLATFORM",
                remediation="Use 'wecom_mac' on macOS or 'mock' for cross-platform testing.",
            )

    @property
    def adapter_id(self) -> str:
        return "wecom_win"

    @property
    def adapter_name(self) -> str:
        return "WeComWinAdapter (Windows UI Automation Skeleton)"

    @property
    def platform_name(self) -> str:
        return "win32"

    def _not_ready(self, action: str) -> IMAdapterError:
        return IMAdapterError(
            f"Windows UIA selector for '{action}' is not yet wired in WeComWinAdapter.",
            code="CAPABILITY_UNSUPPORTED",
            remediation="Install 'wecom-agent[win]' and implement UIA selectors in wecom_agent/adapters/wecom_win/adapter.py.",
        )

    def status(self) -> AdapterStatus:
        return AdapterStatus(
            adapter=self.adapter_name,
            platform=self.platform_name,
            connected=False,
            pid=self.pid,
            current_chat="",
            listening=self._listening,
            listeners=list(self._listeners),
            capabilities=[],
            extra={"process_name": "WXWork.exe", "skeleton": True},
        )

    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(
            adapter=self.adapter_id,
            platform=self.platform_name,
            capabilities=[
                CapabilityEntry(
                    "session.list",
                    "unsupported",
                    "read",
                    reason="Windows UIA selectors pending",
                    remediation="Implement UIA tree mapping in WeComWinAdapter",
                ),
                CapabilityEntry(
                    "message.list",
                    "unsupported",
                    "read",
                    reason="Windows UIA selectors pending",
                    remediation="Implement UIA tree mapping in WeComWinAdapter",
                ),
                CapabilityEntry(
                    "message.send",
                    "unsupported",
                    "external_write",
                    reason="Windows UIA selectors pending",
                    remediation="Implement UIA tree mapping in WeComWinAdapter",
                ),
            ],
        )

    def get_current_chat(self) -> str:
        raise self._not_ready("session.current")

    def list_sessions(self, limit: int = 30, offset: int = 0) -> List[ChatSession]:
        raise self._not_ready("session.list")

    def switch_chat(
        self, target: str, exact: bool = False, row_index: Optional[int] = None
    ) -> bool:
        raise self._not_ready("session.switch")

    def get_messages(
        self, target: Optional[str] = None, limit: int = 30
    ) -> List[ChatMessage]:
        raise self._not_ready("message.list")

    def send_message(
        self, content: str, target: Optional[str] = None, dry_run: bool = False
    ) -> SendResult:
        raise self._not_ready("message.send")

    def add_listener(
        self, target: str, callback: Callable[[ListenerEvent], None]
    ) -> None:
        if target not in self._listeners:
            self._listeners.append(target)

    def remove_listener(self, target: str) -> None:
        if target in self._listeners:
            self._listeners.remove(target)

    def list_listeners(self) -> List[str]:
        return list(self._listeners)

    def start_listening(self, interval: float = 1.5) -> None:
        raise self._not_ready("listener.start")

    def stop_listening(self) -> None:
        self._listening = False
