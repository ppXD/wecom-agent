"""Policy & guardrail engine driven by actions.schema.json risk tiers."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Set

from .models import IMAdapterError

_SPEC_PATH = Path(__file__).resolve().parent.parent / "spec" / "actions.schema.json"


def _load_default_risk_map() -> Dict[str, str]:
    try:
        data = json.loads(_SPEC_PATH.read_text(encoding="utf-8"))
        return {a["id"]: a.get("risk", "mutate_local") for a in data.get("actions", [])}
    except Exception:
        return {}


@dataclass
class PolicyConfig:
    """Configurable guardrails applied by CommandBus before executing actions."""

    allowed_write_targets: Optional[Set[str]] = None
    force_dry_run: bool = False
    allow_external_write: bool = True
    allow_destructive: bool = False
    risk_map: Dict[str, str] = field(default_factory=_load_default_risk_map)


class PolicyEngine:
    def __init__(self, config: Optional[PolicyConfig] = None) -> None:
        self.config = config or PolicyConfig()

    def check(self, action_id: str, params: Dict[str, Any], resolved_target: Optional[str] = None) -> Dict[str, Any]:
        risk = self.config.risk_map.get(action_id, "mutate_local")
        out = dict(params)

        if risk == "destructive":
            if not self.config.allow_destructive:
                raise IMAdapterError(
                    f"Action '{action_id}' is blocked by policy (destructive actions disabled).",
                    code="POLICY_BLOCKED",
                )
            if not out.get("confirm", False):
                raise IMAdapterError(
                    f"Action '{action_id}' requires explicit confirm=true.",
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
                    targets = out.get("targets") or ([out.get("target") or resolved_target or ""])
                    for t in targets:
                        if t not in self.config.allowed_write_targets:
                            raise IMAdapterError(
                                f"Target '{t}' is not in allowed_write_targets whitelist.",
                                code="POLICY_BLOCKED",
                            )
        return out
