"""Policy & guardrail engine for safe multi-client and AI Agent execution."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Set

from .models import IMAdapterError


@dataclass
class PolicyConfig:
    """Configurable guardrails applied by CommandBus before executing actions."""

    allowed_write_targets: Optional[Set[str]] = None  # None = allow all; set = strict whitelist
    force_dry_run: bool = False
    allow_external_write: bool = True
    allow_destructive: bool = False
    risk_map: Dict[str, str] = field(
        default_factory=lambda: {
            "system.status": "read",
            "system.capabilities": "read",
            "session.list": "read",
            "session.current": "read",
            "session.switch": "mutate_local",
            "message.list": "read",
            "message.draft.get": "read",
            "message.draft.set": "mutate_local",
            "message.send": "external_write",
            "group.members.list": "read",
            "listener.list": "read",
            "listener.add": "mutate_local",
            "listener.remove": "mutate_local",
            "listener.start": "mutate_local",
            "listener.stop": "mutate_local",
        }
    )


class PolicyEngine:
    def __init__(self, config: Optional[PolicyConfig] = None) -> None:
        self.config = config or PolicyConfig()

    def check(self, action_id: str, params: Dict[str, Any], resolved_target: Optional[str] = None) -> Dict[str, Any]:
        """Validate action against policy; returns possibly adjusted params (e.g. force_dry_run)."""
        risk = self.config.risk_map.get(action_id, "mutate_local")
        out = dict(params)

        if risk == "destructive" and not self.config.allow_destructive:
            raise IMAdapterError(
                f"Action '{action_id}' is blocked by policy (destructive actions disabled).",
                code="POLICY_BLOCKED",
            )

        if risk == "external_write":
            if self.config.force_dry_run:
                out["dry_run"] = True
            if not out.get("dry_run", False):
                if not self.config.allow_external_write:
                    raise IMAdapterError(
                        f"Action '{action_id}' is blocked by policy (external_write disabled).",
                        code="POLICY_BLOCKED",
                    )
                if self.config.allowed_write_targets is not None:
                    target = out.get("target") or resolved_target or ""
                    if target not in self.config.allowed_write_targets:
                        raise IMAdapterError(
                            f"Target '{target}' is not in allowed_write_targets whitelist.",
                            code="POLICY_BLOCKED",
                        )
        return out
