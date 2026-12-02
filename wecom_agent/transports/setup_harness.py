"""One-command harness setup (`wecom-agent setup --client <harness> [--dry-run]`)."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List

SKILL_SRC = Path(__file__).resolve().parent.parent / "skill" / "SKILL.md"

CLIENT_TARGETS: Dict[str, Dict[str, Path]] = {
    "antigravity": {
        "mcp_config": Path.home() / ".gemini" / "config" / "mcp_config.json",
        "skill_dir": Path.home() / ".gemini" / "config" / "skills" / "wecom-agent",
    },
    "claude_code": {
        "mcp_config": Path.home() / ".claude.json",
        "skill_dir": Path.home() / ".claude" / "skills" / "wecom-agent",
    },
    "cursor": {
        "mcp_config": Path.home() / ".cursor" / "mcp.json",
        "skill_dir": Path.home() / ".cursor" / "skills" / "wecom-agent",
    },
}


def setup_harness(
    client: str,
    dry_run: bool = False,
    install_skill: bool = True,
) -> Dict[str, Any]:
    if client not in CLIENT_TARGETS:
        raise ValueError(f"Unsupported client '{client}'. Supported: {', '.join(CLIENT_TARGETS)}")

    paths = CLIENT_TARGETS[client]
    mcp_path = paths["mcp_config"]
    skill_dir = paths["skill_dir"]

    entry = {
        "command": sys.executable,
        "args": ["-m", "wecom_agent.cli", "mcp"],
    }

    actions: List[Dict[str, Any]] = [
        {
            "op": "update_mcp_config",
            "path": str(mcp_path),
            "server_name": "wecom-agent",
            "entry": entry,
        }
    ]
    if install_skill and SKILL_SRC.is_file():
        actions.append(
            {
                "op": "install_skill",
                "src": str(SKILL_SRC),
                "dest": str(skill_dir / "SKILL.md"),
            }
        )

    if dry_run:
        return {"client": client, "dry_run": True, "planned_actions": actions}

    # Update MCP JSON preserving unrelated keys
    mcp_path.parent.mkdir(parents=True, exist_ok=True)
    data: Dict[str, Any] = {}
    if mcp_path.is_file() and mcp_path.stat().st_size > 0:
        shutil.copy2(mcp_path, str(mcp_path) + ".wecom-agent.backup")
        data = json.loads(mcp_path.read_text(encoding="utf-8"))
    servers = data.setdefault("mcpServers", {})
    servers["wecom-agent"] = entry
    mcp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Install SKILL.md
    if install_skill and SKILL_SRC.is_file():
        skill_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SKILL_SRC, skill_dir / "SKILL.md")

    return {"client": client, "dry_run": False, "applied_actions": actions}
