"""Platform-aware adapter factory."""

from __future__ import annotations

import sys
from typing import Optional

from ..core.adapter import BaseIMAdapter
from ..core.models import IMAdapterError
from .mock import MockAdapter


def create_adapter(name: str = "auto", pid: Optional[int] = None) -> BaseIMAdapter:
    """Instantiate an IM adapter by name ('auto' | 'wecom_mac' | 'wecom_win' | 'mock')."""
    selected = name
    if selected == "auto":
        if sys.platform == "darwin":
            selected = "wecom_mac"
        elif sys.platform == "win32":
            selected = "wecom_win"
        else:
            raise IMAdapterError(
                f"No default desktop WeCom adapter for platform '{sys.platform}'.",
                code="UNSUPPORTED_PLATFORM",
                remediation="Pass adapter='mock' for testing or implement a custom BaseIMAdapter.",
            )

    if selected == "mock":
        return MockAdapter()
    if selected == "wecom_mac":
        from .wecom_mac import WeComMacAdapter

        return WeComMacAdapter(pid=pid)
    if selected == "wecom_win":
        from .wecom_win import WeComWinAdapter

        return WeComWinAdapter(pid=pid)

    raise IMAdapterError(
        f"Unknown adapter '{name}'.",
        code="UNKNOWN_ADAPTER",
        remediation="Choose from: auto, wecom_mac, wecom_win, mock.",
    )


__all__ = ["create_adapter", "MockAdapter"]
