"""Pluggable adapter registry with built-in drivers and Python entry_points discovery."""

from __future__ import annotations

import sys
from importlib.metadata import entry_points
from typing import Callable, Dict, List, Optional

from ..core.adapter import BaseIMAdapter
from ..core.models import IMAdapterError
from .mock import MockAdapter

AdapterFactory = Callable[..., BaseIMAdapter]
_CUSTOM_ADAPTERS: Dict[str, AdapterFactory] = {}


def register_adapter(name: str, factory: AdapterFactory) -> None:
    """Register a custom BaseIMAdapter factory at runtime (for third-party IMs/products)."""
    _CUSTOM_ADAPTERS[name] = factory


def list_registered_adapters() -> List[str]:
    """List built-in, runtime-registered, and pip entry_point adapters."""
    names = ["auto", "wecom_mac", "wecom_win", "mock"]
    names.extend(k for k in _CUSTOM_ADAPTERS if k not in names)
    for ep in _discover_entry_points():
        if ep.name not in names:
            names.append(ep.name)
    return names


def _discover_entry_points():
    try:
        eps = entry_points()
        if hasattr(eps, "select"):
            return list(eps.select(group="wecom_agent.adapters"))
        return list(eps.get("wecom_agent.adapters", []))
    except Exception:
        return []


def create_adapter(name: str = "auto", pid: Optional[int] = None, **kwargs) -> BaseIMAdapter:
    """Instantiate an IM adapter by name ('auto' | 'wecom_mac' | 'wecom_win' | 'mock' | custom)."""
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
                remediation="Pass adapter='mock', register a custom adapter, or install a platform plugin.",
            )

    if selected in _CUSTOM_ADAPTERS:
        return _CUSTOM_ADAPTERS[selected](pid=pid, **kwargs) if pid is not None else _CUSTOM_ADAPTERS[selected](**kwargs)

    for ep in _discover_entry_points():
        if ep.name == selected:
            factory = ep.load()
            return factory(pid=pid, **kwargs) if pid is not None else factory(**kwargs)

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
        remediation=f"Available adapters: {', '.join(list_registered_adapters())}",
    )


__all__ = ["create_adapter", "register_adapter", "list_registered_adapters", "MockAdapter"]
