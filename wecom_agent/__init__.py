"""wecom-agent — Generic local IM automation core for Web, Apps, CLI, SDK, and AI Harnesses."""

from .adapters import MockAdapter, create_adapter
from .core import (
    AdapterStatus,
    BaseIMAdapter,
    CapabilityEntry,
    CapabilityManifest,
    ChatMessage,
    ChatSession,
    CommandBus,
    EventBus,
    IMAdapterError,
    ListenerEvent,
    MemberInfo,
    PolicyConfig,
    PolicyEngine,
    SendResult,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "create_adapter",
    "BaseIMAdapter",
    "MockAdapter",
    "CommandBus",
    "EventBus",
    "PolicyConfig",
    "PolicyEngine",
    "AdapterStatus",
    "CapabilityEntry",
    "CapabilityManifest",
    "ChatSession",
    "ChatMessage",
    "MemberInfo",
    "SendResult",
    "ListenerEvent",
    "IMAdapterError",
]
