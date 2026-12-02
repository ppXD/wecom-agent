"""wecom-agent — Generic local IM automation core for SDK, Web, Daemon, CLI, and all AI Harnesses."""

from .adapters import MockAdapter, create_adapter, list_registered_adapters, register_adapter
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
from .harnesses import (
    export_tools,
    get_harness_registry,
    init_plugin,
    run_doctor,
    setup_harnesses,
    uninstall_harnesses,
)
from .sdk import WeComAgent

__version__ = "0.2.0"

__all__ = [
    "__version__",
    "WeComAgent",
    "create_adapter",
    "register_adapter",
    "list_registered_adapters",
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
    "get_harness_registry",
    "setup_harnesses",
    "uninstall_harnesses",
    "run_doctor",
    "export_tools",
    "init_plugin",
]
