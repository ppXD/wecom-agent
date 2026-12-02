"""Cross-framework Tool Schema exporter & custom Plugin/Bot/Adapter scaffolder."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

SPEC_PATH = Path(__file__).resolve().parent.parent / "spec" / "actions.schema.json"
SKILL_SRC = Path(__file__).resolve().parent.parent / "skill" / "SKILL.md"


def filter_actions(
    actions: List[Dict[str, Any]],
    tool_families: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """Filter actions by domain/risk family (e.g. ['read'], ['session', 'message'], ['all'])."""
    if not tool_families:
        return list(actions)
    fams = {f.strip().lower() for f in tool_families if f.strip()}
    if not fams or "all" in fams:
        return list(actions)
    selected: List[Dict[str, Any]] = []
    for a in actions:
        aid = a["id"]
        domain = aid.split(".")[0]
        risk = a.get("risk", "read")
        if domain in fams or risk in fams or aid in fams:
            selected.append(a)
        elif "read" in fams and risk == "read":
            selected.append(a)
        elif "write" in fams and risk in ("mutate_local", "external_write"):
            selected.append(a)
    return selected


def export_tools(
    fmt: str = "openai",
    tool_families: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Export wecom-agent actions into OpenAI, Gemini, Anthropic, MCP, or OpenAPI 3.1 schema."""
    raw = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
    actions = filter_actions(raw.get("actions", []), tool_families=tool_families)

    if fmt == "mcp":
        return {
            "format": "mcp",
            "tools": [
                {
                    "name": a["mcp_name"],
                    "description": a["description"],
                    "inputSchema": a["input_schema"],
                    "annotations": {
                        "readOnlyHint": a.get("risk") == "read",
                        "destructiveHint": a.get("risk") == "destructive",
                        "openWorldHint": a.get("risk") == "external_write",
                    },
                }
                for a in actions
            ],
        }

    if fmt == "openai":
        return {
            "format": "openai",
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": a["mcp_name"],
                        "description": a["description"],
                        "parameters": a["input_schema"],
                    },
                }
                for a in actions
            ],
        }

    if fmt == "gemini":
        return {
            "format": "gemini",
            "function_declarations": [
                {
                    "name": a["mcp_name"],
                    "description": a["description"],
                    "parameters": a["input_schema"],
                }
                for a in actions
            ],
        }

    if fmt == "anthropic":
        return {
            "format": "anthropic",
            "tools": [
                {
                    "name": a["mcp_name"],
                    "description": a["description"],
                    "input_schema": a["input_schema"],
                }
                for a in actions
            ],
        }

    if fmt == "openapi":
        paths: Dict[str, Any] = {
            "/v1/execute": {
                "post": {
                    "operationId": "executeAction",
                    "summary": "Execute any generic wecom-agent action",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["action"],
                                    "properties": {
                                        "action": {"type": "string", "enum": [a["id"] for a in actions]},
                                        "params": {"type": "object"},
                                        "source": {"type": "string"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "ActionResponse JSON"}},
                }
            }
        }
        return {
            "openapi": "3.1.0",
            "info": {"title": "wecom-agent Generic IM API", "version": raw.get("schema_version", "2.0.0")},
            "servers": [{"url": "http://127.0.0.1:8765"}],
            "paths": paths,
            "x-actions": actions,
        }

    raise ValueError(f"Unsupported export format '{fmt}'. Choose: openai, gemini, anthropic, mcp, openapi.")


def init_plugin(plugin_type: str, out_dir: str, name: Optional[str] = None) -> Dict[str, Any]:
    """Scaffold a standalone customizable Harness plugin, SDK bot, or custom Adapter project."""
    dest = Path(out_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    pkg_name = name or dest.name
    created: List[str] = []

    if plugin_type == "antigravity":
        (dest / "plugin.json").write_text(
            json.dumps(
                {
                    "name": pkg_name,
                    "version": "0.1.0",
                    "description": f"Custom Antigravity plugin built on wecom-agent ({pkg_name}).",
                    "skills": ["skills"],
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        (dest / "mcp_config.json").write_text(
            json.dumps(
                {"mcpServers": {"wecom-agent": {"command": "wecom-agent", "args": ["mcp"]}}},
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        skill_dir = dest / "skills" / pkg_name
        skill_dir.mkdir(parents=True, exist_ok=True)
        if SKILL_SRC.is_file():
            shutil.copy2(SKILL_SRC, skill_dir / "SKILL.md")
        created = [str(dest / "plugin.json"), str(dest / "mcp_config.json"), str(skill_dir / "SKILL.md")]

    elif plugin_type == "claude_code":
        meta_dir = dest / ".claude-plugin"
        meta_dir.mkdir(parents=True, exist_ok=True)
        (meta_dir / "plugin.json").write_text(
            json.dumps(
                {"name": pkg_name, "version": "0.1.0", "description": f"Custom Claude Code plugin built on wecom-agent ({pkg_name})."},
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        (dest / ".mcp.json").write_text(
            json.dumps(
                {"mcpServers": {"wecom-agent": {"command": "wecom-agent", "args": ["mcp"]}}},
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        skill_dir = dest / "skills" / pkg_name
        skill_dir.mkdir(parents=True, exist_ok=True)
        if SKILL_SRC.is_file():
            shutil.copy2(SKILL_SRC, skill_dir / "SKILL.md")
        created = [str(meta_dir / "plugin.json"), str(dest / ".mcp.json"), str(skill_dir / "SKILL.md")]

    elif plugin_type == "cursor":
        (dest / "mcp.json").write_text(
            json.dumps(
                {"mcpServers": {"wecom-agent": {"command": "wecom-agent", "args": ["mcp"]}}},
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        rules_dir = dest / ".cursor" / "rules"
        rules_dir.mkdir(parents=True, exist_ok=True)
        (rules_dir / f"{pkg_name}.mdc").write_text(
            "---\ndescription: Custom WeCom Agent workflow\nalwaysApply: false\n---\n\n"
            "Use `wecom-agent` MCP tools to inspect WeCom sessions/messages and draft replies before sending.\n",
            encoding="utf-8",
        )
        created = [str(dest / "mcp.json"), str(rules_dir / f"{pkg_name}.mdc")]

    elif plugin_type == "codex":
        cfg_toml = dest / "config.toml"
        cfg_toml.write_text(
            '# BEGIN wecom-agent\n[mcp_servers.wecom-agent]\ncommand = "wecom-agent"\nargs = ["mcp"]\n# END wecom-agent\n',
            encoding="utf-8",
        )
        skill_dir = dest / "skills" / pkg_name
        skill_dir.mkdir(parents=True, exist_ok=True)
        if SKILL_SRC.is_file():
            shutil.copy2(SKILL_SRC, skill_dir / "SKILL.md")
        created = [str(cfg_toml), str(skill_dir / "SKILL.md")]

    elif plugin_type == "gemini_cli":
        settings_json = dest / "settings.json"
        settings_json.write_text(
            json.dumps({"mcpServers": {"wecom-agent": {"command": "wecom-agent", "args": ["mcp"]}}}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        skill_dir = dest / "skills" / pkg_name
        skill_dir.mkdir(parents=True, exist_ok=True)
        if SKILL_SRC.is_file():
            shutil.copy2(SKILL_SRC, skill_dir / "SKILL.md")
        created = [str(settings_json), str(skill_dir / "SKILL.md")]

    elif plugin_type == "windsurf":
        cfg = dest / "mcp_config.json"
        cfg.write_text(
            json.dumps({"mcpServers": {"wecom-agent": {"command": "wecom-agent", "args": ["mcp"]}}}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        skill_dir = dest / "skills" / pkg_name
        skill_dir.mkdir(parents=True, exist_ok=True)
        if SKILL_SRC.is_file():
            shutil.copy2(SKILL_SRC, skill_dir / "SKILL.md")
        created = [str(cfg), str(skill_dir / "SKILL.md")]

    elif plugin_type == "opencode":
        cfg = dest / "opencode.json"
        cfg.write_text(
            json.dumps(
                {
                    "$schema": "https://opencode.ai/config.json",
                    "mcp": {"wecom-agent": {"type": "local", "command": ["wecom-agent", "mcp"], "enabled": True}},
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        skill_dir = dest / "skills" / pkg_name
        skill_dir.mkdir(parents=True, exist_ok=True)
        if SKILL_SRC.is_file():
            shutil.copy2(SKILL_SRC, skill_dir / "SKILL.md")
        created = [str(cfg), str(skill_dir / "SKILL.md")]

    elif plugin_type == "vscode_copilot":
        vs_dir = dest / ".vscode"
        vs_dir.mkdir(parents=True, exist_ok=True)
        cfg = vs_dir / "mcp.json"
        cfg.write_text(
            json.dumps(
                {"servers": {"wecom-agent": {"type": "stdio", "command": "wecom-agent", "args": ["mcp"]}}},
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        created = [str(cfg)]

    elif plugin_type == "zed":
        cfg = dest / "settings.json"
        cfg.write_text(
            json.dumps(
                {"context_servers": {"wecom-agent": {"command": {"path": "wecom-agent", "args": ["mcp"], "env": {}}}}},
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        created = [str(cfg)]

    elif plugin_type == "deepseek_harness":
        patch_dir = dest / "profiles" / "web"
        patch_dir.mkdir(parents=True, exist_ok=True)
        patch_yml = patch_dir / "cordis.patch.yml"
        patch_yml.write_text(
            "# BEGIN wecom-agent\n"
            "- insert:\n"
            "  - id: mcp-wecom-agent\n"
            "    name: '@deepseek-ai/dsh-mcp-client'\n"
            "    config:\n"
            "      serverName: wecom_agent\n"
            "      transport: stdio\n"
            '      command: "wecom-agent"\n'
            "      args:\n"
            '        - "mcp"\n'
            "# END wecom-agent\n",
            encoding="utf-8",
        )
        skill_dir = dest / "skills" / pkg_name
        skill_dir.mkdir(parents=True, exist_ok=True)
        if SKILL_SRC.is_file():
            shutil.copy2(SKILL_SRC, skill_dir / "SKILL.md")
        created = [str(patch_yml), str(skill_dir / "SKILL.md")]

    elif plugin_type == "custom_bot":
        bot_py = dest / "bot.py"
        bot_py.write_text(
            '"""Standalone custom bot built on wecom-agent SDK (no Web UI required)."""\n\n'
            "import time\n"
            "from wecom_agent import WeComAgent\n\n"
            "agent = WeComAgent(\n"
            '    adapter="auto",\n'
            '    allowed_write_targets={"文件传输助手"},  # safety whitelist\n'
            ")\n\n"
            "@agent.middleware\n"
            "def log_calls(action_id, params, next_fn):\n"
            "    res = next_fn(action_id, params)\n"
            '    print(f"[MW] {action_id} -> ok={res[\'ok\']} ({res[\'elapsed_ms\']}ms)")\n'
            "    return res\n\n"
            '@agent.on("message.received")\n'
            "def on_incoming(event):\n"
            '    chat = event["chat"]\n'
            '    text = event["message"]["content"]\n'
            '    print(f"[EVENT] {chat}: {text}")\n'
            '    if text.strip() == "/ping":\n'
            '        agent.send("pong from custom bot!", target=chat)\n\n'
            'if __name__ == "__main__":\n'
            '    print("Status:", agent.status()["data"]["current_chat"])\n'
            '    agent.listen(["文件传输助手"], interval=1.5)\n'
            "    try:\n"
            "        while True:\n"
            "            time.sleep(1)\n"
            "    except KeyboardInterrupt:\n"
            "        agent.stop()\n",
            encoding="utf-8",
        )
        created = [str(bot_py)]

    elif plugin_type == "custom_adapter":
        adapter_py = dest / "my_adapter.py"
        adapter_py.write_text(
            '"""Custom IM Adapter template plugging into wecom-agent via register_adapter()."""\n\n'
            "from wecom_agent import BaseIMAdapter, MockAdapter, register_adapter, WeComAgent\n\n"
            "class MyCustomIMAdapter(MockAdapter):\n"
            '    @property\n    def adapter_id(self) -> str: return "my_custom_im"\n'
            '    @property\n    def adapter_name(self) -> str: return "MyCustomIMAdapter"\n\n'
            'register_adapter("my_custom_im", MyCustomIMAdapter)\n\n'
            'if __name__ == "__main__":\n'
            '    agent = WeComAgent(adapter="my_custom_im")\n'
            "    print(agent.status())\n",
            encoding="utf-8",
        )
        created = [str(adapter_py)]

    else:
        raise ValueError(
            f"Unsupported plugin_type '{plugin_type}'. Choose: antigravity, claude_code, cursor, codex, gemini_cli, windsurf, opencode, vscode_copilot, zed, deepseek_harness, custom_bot, custom_adapter."
        )

    return {"plugin_type": plugin_type, "out_dir": str(dest), "created_files": created}
