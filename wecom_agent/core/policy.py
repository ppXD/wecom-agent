"""Policy & guardrail engine driven by actions.schema.json risk tiers."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Set

from .models import IMAdapterError

_SPEC_PATH = Path(__file__).resolve().parent.parent / "spec" / "actions.schema.json"
DEFAULT_POLICY_PATH = Path.home() / ".wecom-agent" / "policy.json"


def _load_default_risk_map() -> Dict[str, str]:
    try:
        data = json.loads(_SPEC_PATH.read_text(encoding="utf-8"))
        return {a["id"]: a.get("risk", "mutate_local") for a in data.get("actions", [])}
    except Exception:
        return {}


def _env_truthy(name: str) -> Optional[bool]:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class PolicyConfig:
    """Configurable guardrails applied by CommandBus before & after target resolution."""

    allowed_write_targets: Optional[Set[str]] = None
    force_dry_run: bool = False
    allow_external_write: bool = True
    allow_destructive: bool = False
    webhooks: Dict[str, str] = field(default_factory=dict)
    allowed_webhook_hosts: Optional[Set[str]] = None
    risk_map: Dict[str, str] = field(default_factory=_load_default_risk_map)

    @classmethod
    def from_env_and_file(
        cls,
        policy_file: Optional[Path] = None,
        *,
        read_only: Optional[bool] = None,
        force_dry_run: Optional[bool] = None,
        allow_targets: Optional[Sequence[str]] = None,
        allow_destructive: Optional[bool] = None,
    ) -> "PolicyConfig":
        """Build a PolicyConfig layering: policy.json -> WECOM_AGENT_* env vars -> explicit CLI args."""
        cfg = cls()
        pf = policy_file if policy_file is not None else DEFAULT_POLICY_PATH
        if pf and pf.is_file():
            try:
                raw = json.loads(pf.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    if "allow_external_write" in raw:
                        cfg.allow_external_write = bool(raw["allow_external_write"])
                    if "read_only" in raw and raw["read_only"]:
                        cfg.allow_external_write = False
                    if "force_dry_run" in raw:
                        cfg.force_dry_run = bool(raw["force_dry_run"])
                    if "allow_destructive" in raw:
                        cfg.allow_destructive = bool(raw["allow_destructive"])
                    if isinstance(raw.get("allowed_write_targets"), list):
                        cfg.allowed_write_targets = {str(x).strip() for x in raw["allowed_write_targets"] if str(x).strip()}
                    if isinstance(raw.get("webhooks"), dict):
                        cfg.webhooks = {
                            str(k).strip(): str(v).strip()
                            for k, v in raw["webhooks"].items()
                            if str(k).strip() and str(v).strip()
                        }
                    if isinstance(raw.get("allowed_webhook_hosts"), list):
                        cfg.allowed_webhook_hosts = {
                            str(h).strip().lower() for h in raw["allowed_webhook_hosts"] if str(h).strip()
                        }
            except Exception:
                pass

        env_ro = _env_truthy("WECOM_AGENT_READ_ONLY")
        if env_ro is True:
            cfg.allow_external_write = False
        env_dry = _env_truthy("WECOM_AGENT_FORCE_DRY_RUN")
        if env_dry is not None:
            cfg.force_dry_run = env_dry
        env_dest = _env_truthy("WECOM_AGENT_ALLOW_DESTRUCTIVE")
        if env_dest is not None:
            cfg.allow_destructive = env_dest
        env_targets = os.environ.get("WECOM_AGENT_ALLOW_TARGETS", "").strip()
        if env_targets:
            cfg.allowed_write_targets = {t.strip() for t in env_targets.split(",") if t.strip()}
        env_wh = os.environ.get("WECOM_AGENT_WEBHOOK_URL", "").strip()
        if env_wh:
            cfg.webhooks.setdefault("default", env_wh)
            cfg.webhooks.setdefault("self", env_wh)
        env_wh_hosts = os.environ.get("WECOM_AGENT_ALLOWED_WEBHOOK_HOSTS", "").strip()
        if env_wh_hosts:
            cfg.allowed_webhook_hosts = {h.strip().lower() for h in env_wh_hosts.split(",") if h.strip()}

        if read_only is True:
            cfg.allow_external_write = False
        if force_dry_run is True:
            cfg.force_dry_run = True
        if allow_destructive is not None:
            cfg.allow_destructive = bool(allow_destructive)
        if allow_targets is not None:
            cleaned = {str(t).strip() for t in allow_targets if str(t).strip()}
            if cleaned:
                cfg.allowed_write_targets = cleaned
        return cfg


class PolicyEngine:
    def __init__(self, config: Optional[PolicyConfig] = None) -> None:
        self.config = config or PolicyConfig()

    def verify_resolved_target(self, action_id: str, actual_target: str, dry_run: bool = False) -> None:
        """Post-switch enforcement: verify the ACTUAL opened chat name against allowed_write_targets."""
        if dry_run:
            return
        risk = self.config.risk_map.get(action_id, "mutate_local")
        if risk == "external_write" and self.config.allowed_write_targets is not None:
            actual = (actual_target or "").strip()
            if actual not in self.config.allowed_write_targets:
                raise IMAdapterError(
                    f"Actual opened chat '{actual}' is not in allowed_write_targets whitelist.",
                    code="POLICY_BLOCKED",
                )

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
                if action_id != "notify.webhook.send" and self.config.allowed_write_targets is not None:
                    targets = out.get("targets") or ([out.get("target") or resolved_target or ""])
                    for t in targets:
                        if t not in self.config.allowed_write_targets:
                            raise IMAdapterError(
                                f"Target '{t}' is not in allowed_write_targets whitelist.",
                                code="POLICY_BLOCKED",
                            )
        return out
