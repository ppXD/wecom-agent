"""REA-style multi-harness manager: setup, doctor, and uninstall across 10+ AI Agent harnesses."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

SKILL_SRC = Path(__file__).resolve().parent.parent / "skill" / "SKILL.md"
SERVER_NAME = "wecom-agent"


@dataclass
class HarnessSpec:
    id: str
    display_name: str
    config_format: str  # json_mcp_servers | json_opencode | json_vscode_servers | json_zed | toml_codex | yaml_dsh_cordis
    mcp_config: Path
    skill_dir: Optional[Path] = None
    detect_dir: Optional[Path] = None


def _home() -> Path:
    return Path.home()


def _app_support() -> Path:
    if sys.platform == "darwin":
        return _home() / "Library" / "Application Support"
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", str(_home() / "AppData" / "Roaming")))
    return Path(os.environ.get("XDG_CONFIG_HOME", str(_home() / ".config")))


def get_harness_registry(home_override: Optional[Path] = None) -> Dict[str, HarnessSpec]:
    """Return all 14 supported AI Agent harness specifications."""
    h = home_override or _home()
    app_sup = (home_override / "Library" / "Application Support") if home_override else _app_support()
    xdg = (home_override / ".config") if home_override else Path(os.environ.get("XDG_CONFIG_HOME", str(h / ".config")))
    dsh_home = (home_override / ".dsh") if home_override else Path(os.environ.get("DSH_HOME", str(h / ".dsh")))

    specs = [
        HarnessSpec(
            id="antigravity",
            display_name="Antigravity",
            config_format="json_mcp_servers",
            mcp_config=h / ".gemini" / "config" / "mcp_config.json",
            skill_dir=h / ".gemini" / "config" / "skills" / SERVER_NAME,
            detect_dir=h / ".gemini" / "config",
        ),
        HarnessSpec(
            id="claude_code",
            display_name="Claude Code",
            config_format="json_mcp_servers",
            mcp_config=h / ".claude.json",
            skill_dir=h / ".claude" / "skills" / SERVER_NAME,
            detect_dir=h / ".claude",
        ),
        HarnessSpec(
            id="claude_desktop",
            display_name="Claude Desktop",
            config_format="json_mcp_servers",
            mcp_config=app_sup / "Claude" / "claude_desktop_config.json",
            skill_dir=None,
            detect_dir=app_sup / "Claude",
        ),
        HarnessSpec(
            id="cursor",
            display_name="Cursor",
            config_format="json_mcp_servers",
            mcp_config=h / ".cursor" / "mcp.json",
            skill_dir=h / ".cursor" / "skills" / SERVER_NAME,
            detect_dir=h / ".cursor",
        ),
        HarnessSpec(
            id="codex",
            display_name="Codex CLI",
            config_format="toml_codex",
            mcp_config=h / ".codex" / "config.toml",
            skill_dir=h / ".codex" / "skills" / SERVER_NAME,
            detect_dir=h / ".codex",
        ),
        HarnessSpec(
            id="gemini_cli",
            display_name="Gemini CLI",
            config_format="json_mcp_servers",
            mcp_config=h / ".gemini" / "settings.json",
            skill_dir=h / ".gemini" / "skills" / SERVER_NAME,
            detect_dir=h / ".gemini",
        ),
        HarnessSpec(
            id="windsurf",
            display_name="Windsurf",
            config_format="json_mcp_servers",
            mcp_config=h / ".codeium" / "windsurf" / "mcp_config.json",
            skill_dir=h / ".codeium" / "windsurf" / "skills" / SERVER_NAME,
            detect_dir=h / ".codeium" / "windsurf",
        ),
        HarnessSpec(
            id="cline_vscode",
            display_name="Cline (VS Code)",
            config_format="json_mcp_servers",
            mcp_config=app_sup / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev" / "settings" / "cline_mcp_settings.json",
            skill_dir=None,
            detect_dir=app_sup / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev",
        ),
        HarnessSpec(
            id="opencode",
            display_name="OpenCode",
            config_format="json_opencode",
            mcp_config=xdg / "opencode" / "opencode.json",
            skill_dir=xdg / "opencode" / "skills" / SERVER_NAME,
            detect_dir=xdg / "opencode",
        ),
        HarnessSpec(
            id="trae",
            display_name="Trae",
            config_format="json_mcp_servers",
            mcp_config=app_sup / "Trae" / "User" / "mcp.json",
            skill_dir=None,
            detect_dir=app_sup / "Trae",
        ),
        HarnessSpec(
            id="vscode_copilot",
            display_name="VS Code / GitHub Copilot",
            config_format="json_vscode_servers",
            mcp_config=app_sup / "Code" / "User" / "mcp.json",
            skill_dir=None,
            detect_dir=app_sup / "Code" / "User",
        ),
        HarnessSpec(
            id="roo_code",
            display_name="Roo Code (VS Code)",
            config_format="json_mcp_servers",
            mcp_config=app_sup / "Code" / "User" / "globalStorage" / "rooveterinaryinc.roo-cline" / "settings" / "mcp_settings.json",
            skill_dir=None,
            detect_dir=app_sup / "Code" / "User" / "globalStorage" / "rooveterinaryinc.roo-cline",
        ),
        HarnessSpec(
            id="zed",
            display_name="Zed Editor",
            config_format="json_zed",
            mcp_config=xdg / "zed" / "settings.json",
            skill_dir=None,
            detect_dir=xdg / "zed",
        ),
        HarnessSpec(
            id="deepseek_harness",
            display_name="DeepSeek Harness (dsh)",
            config_format="yaml_dsh_cordis",
            mcp_config=dsh_home / "profiles" / "web" / "cordis.patch.yml",
            skill_dir=dsh_home / "skills" / SERVER_NAME,
            detect_dir=dsh_home,
        ),
    ]
    return {s.id: s for s in specs}


def build_mcp_command(
    tool_families: Optional[Sequence[str]] = None,
    adapter: str = "auto",
    daemon_url: str = "http://127.0.0.1:8765",
    standalone: bool = False,
) -> tuple[str, List[str]]:
    args = ["-m", "wecom_agent.cli"]
    if adapter and adapter != "auto":
        args.extend(["--adapter", adapter])
    args.append("mcp")
    if standalone:
        args.append("--standalone")
    elif daemon_url != "http://127.0.0.1:8765":
        args.extend(["--daemon-url", daemon_url])
    if tool_families:
        args.extend(["--tool-families", ",".join(tool_families)])
    return sys.executable, args


def _format_toml_block(command: str, args: List[str]) -> str:
    args_str = ", ".join(json.dumps(a) for a in args)
    return (
        f"\n# BEGIN wecom-agent\n"
        f"[mcp_servers.{SERVER_NAME}]\n"
        f"command = {json.dumps(command)}\n"
        f"args = [{args_str}]\n"
        f"# END wecom-agent\n"
    )


def _remove_toml_block(content: str) -> str:
    content = re.sub(r"\n?# BEGIN wecom-agent.*?# END wecom-agent\n?", "\n", content, flags=re.S)
    content = re.sub(rf"\n?\[mcp_servers\.{re.escape(SERVER_NAME)}\][^\[]*", "\n", content, flags=re.S)
    return content.strip() + ("\n" if content.strip() else "")


def _format_dsh_cordis_block(command: str, args: List[str]) -> str:
    args_lines = "\n".join(f"        - {json.dumps(a)}" for a in args)
    return (
        f"\n# BEGIN wecom-agent\n"
        f"- insert:\n"
        f"  - id: mcp-{SERVER_NAME}\n"
        f"    name: '@deepseek-ai/dsh-mcp-client'\n"
        f"    config:\n"
        f"      serverName: wecom_agent\n"
        f"      transport: stdio\n"
        f"      command: {json.dumps(command)}\n"
        f"      args:\n"
        f"{args_lines}\n"
        f"# END wecom-agent\n"
    )


def _remove_dsh_cordis_block(content: str) -> str:
    content = re.sub(r"\n?# BEGIN wecom-agent.*?# END wecom-agent\n?", "\n", content, flags=re.S)
    return content.strip() + ("\n" if content.strip() else "")


def _detect_installed(spec: HarnessSpec) -> bool:
    if spec.mcp_config.is_file():
        return True
    if spec.detect_dir and spec.detect_dir.exists():
        return True
    return False


def _inspect_registration(spec: HarnessSpec, expected_cmd: str, expected_args: List[str]) -> Dict[str, Any]:
    detected = _detect_installed(spec)
    state = "missing"
    registered_cmd: Optional[List[str]] = None

    if spec.mcp_config.is_file() and spec.mcp_config.stat().st_size > 0:
        try:
            raw = spec.mcp_config.read_text(encoding="utf-8")
            if spec.config_format == "toml_codex":
                if f"[mcp_servers.{SERVER_NAME}]" in raw:
                    state = "aligned" if json.dumps(expected_cmd) in raw else "config_drift"
            elif spec.config_format == "yaml_dsh_cordis":
                if f"id: mcp-{SERVER_NAME}" in raw:
                    state = "aligned" if json.dumps(expected_cmd) in raw else "config_drift"
            else:
                data = json.loads(raw)
                key_map = {
                    "json_opencode": "mcp",
                    "json_vscode_servers": "servers",
                    "json_zed": "context_servers",
                }
                key = key_map.get(spec.config_format, "mcpServers")
                entry = (data.get(key) or {}).get(SERVER_NAME)
                if entry:
                    if spec.config_format == "json_opencode":
                        cmd_list = entry.get("command") or []
                        registered_cmd = cmd_list
                        state = "aligned" if cmd_list == [expected_cmd, *expected_args] else "config_drift"
                    elif spec.config_format == "json_zed":
                        cobj = entry.get("command") or {}
                        c = cobj.get("path") if isinstance(cobj, dict) else None
                        a = (cobj.get("args") or []) if isinstance(cobj, dict) else []
                        registered_cmd = [c, *a] if c else []
                        state = "aligned" if (c == expected_cmd and a == expected_args) else "config_drift"
                    else:
                        c = entry.get("command")
                        a = entry.get("args") or []
                        registered_cmd = [c, *a] if c else []
                        state = "aligned" if (c == expected_cmd and a == expected_args) else "config_drift"
        except Exception:
            state = "parse_error"

    skill_installed = bool(spec.skill_dir and (spec.skill_dir / "SKILL.md").is_file())
    return {
        "client": spec.id,
        "name": spec.display_name,
        "detected": detected,
        "mcp_config": str(spec.mcp_config),
        "state": state,
        "registered_command": registered_cmd,
        "skill_path": str(spec.skill_dir / "SKILL.md") if spec.skill_dir else None,
        "skill_installed": skill_installed,
    }


def setup_harnesses(
    clients: Sequence[str],
    *,
    all_detected: bool = False,
    dry_run: bool = False,
    install_skill: bool = True,
    tool_families: Optional[Sequence[str]] = None,
    adapter: str = "auto",
    daemon_url: str = "http://127.0.0.1:8765",
    standalone: bool = False,
    home_override: Optional[Path] = None,
) -> Dict[str, Any]:
    reg = get_harness_registry(home_override=home_override)
    selected_ids = list(clients)
    if all_detected:
        selected_ids = [sid for sid, spec in reg.items() if _detect_installed(spec)]
    if not selected_ids:
        raise ValueError(f"No clients selected. Supported: {', '.join(reg)}")

    cmd, args = build_mcp_command(
        tool_families=tool_families,
        adapter=adapter,
        daemon_url=daemon_url,
        standalone=standalone,
    )
    planned: List[Dict[str, Any]] = []

    for cid in selected_ids:
        if cid not in reg:
            raise ValueError(f"Unsupported client '{cid}'. Supported: {', '.join(reg)}")
        spec = reg[cid]
        backup = str(spec.mcp_config) + ".wecom-agent.backup"
        step: Dict[str, Any] = {
            "client": cid,
            "name": spec.display_name,
            "mcp_config": str(spec.mcp_config),
            "backup": backup if spec.mcp_config.is_file() else None,
            "command": [cmd, *args],
            "skill_dest": str(spec.skill_dir / "SKILL.md") if (install_skill and spec.skill_dir) else None,
        }
        planned.append(step)

        if dry_run:
            continue

        spec.mcp_config.parent.mkdir(parents=True, exist_ok=True)
        if spec.mcp_config.is_file() and spec.mcp_config.stat().st_size > 0:
            shutil.copy2(spec.mcp_config, backup)

        if spec.config_format == "toml_codex":
            existing = spec.mcp_config.read_text(encoding="utf-8") if spec.mcp_config.is_file() else ""
            cleaned = _remove_toml_block(existing)
            spec.mcp_config.write_text(cleaned + _format_toml_block(cmd, args), encoding="utf-8")
        elif spec.config_format == "yaml_dsh_cordis":
            existing = spec.mcp_config.read_text(encoding="utf-8") if spec.mcp_config.is_file() else ""
            cleaned = _remove_dsh_cordis_block(existing)
            spec.mcp_config.write_text(cleaned + _format_dsh_cordis_block(cmd, args), encoding="utf-8")
        elif spec.config_format == "json_opencode":
            data = json.loads(spec.mcp_config.read_text(encoding="utf-8")) if (spec.mcp_config.is_file() and spec.mcp_config.stat().st_size > 0) else {}
            data.setdefault("mcp", {})[SERVER_NAME] = {
                "type": "local",
                "command": [cmd, *args],
                "enabled": True,
            }
            spec.mcp_config.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        elif spec.config_format == "json_vscode_servers":
            data = json.loads(spec.mcp_config.read_text(encoding="utf-8")) if (spec.mcp_config.is_file() and spec.mcp_config.stat().st_size > 0) else {}
            data.setdefault("servers", {})[SERVER_NAME] = {
                "type": "stdio",
                "command": cmd,
                "args": args,
            }
            spec.mcp_config.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        elif spec.config_format == "json_zed":
            data = json.loads(spec.mcp_config.read_text(encoding="utf-8")) if (spec.mcp_config.is_file() and spec.mcp_config.stat().st_size > 0) else {}
            data.setdefault("context_servers", {})[SERVER_NAME] = {
                "command": {"path": cmd, "args": args, "env": {}},
            }
            spec.mcp_config.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        else:
            data = json.loads(spec.mcp_config.read_text(encoding="utf-8")) if (spec.mcp_config.is_file() and spec.mcp_config.stat().st_size > 0) else {}
            data.setdefault("mcpServers", {})[SERVER_NAME] = {"command": cmd, "args": args}
            spec.mcp_config.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        if install_skill and spec.skill_dir and SKILL_SRC.is_file():
            spec.skill_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(SKILL_SRC, spec.skill_dir / "SKILL.md")

    return {
        "dry_run": dry_run,
        "tool_families": list(tool_families) if tool_families else ["all"],
        "clients": planned,
    }


def uninstall_harnesses(
    clients: Sequence[str],
    *,
    dry_run: bool = False,
    remove_skill: bool = True,
    home_override: Optional[Path] = None,
) -> Dict[str, Any]:
    reg = get_harness_registry(home_override=home_override)
    results: List[Dict[str, Any]] = []
    for cid in clients:
        if cid not in reg:
            raise ValueError(f"Unsupported client '{cid}'. Supported: {', '.join(reg)}")
        spec = reg[cid]
        removed_mcp = False
        removed_skill = False

        if not dry_run:
            if spec.mcp_config.is_file() and spec.mcp_config.stat().st_size > 0:
                if spec.config_format == "toml_codex":
                    raw = spec.mcp_config.read_text(encoding="utf-8")
                    if SERVER_NAME in raw:
                        spec.mcp_config.write_text(_remove_toml_block(raw), encoding="utf-8")
                        removed_mcp = True
                elif spec.config_format == "yaml_dsh_cordis":
                    raw = spec.mcp_config.read_text(encoding="utf-8")
                    if f"mcp-{SERVER_NAME}" in raw or "# BEGIN wecom-agent" in raw:
                        spec.mcp_config.write_text(_remove_dsh_cordis_block(raw), encoding="utf-8")
                        removed_mcp = True
                else:
                    data = json.loads(spec.mcp_config.read_text(encoding="utf-8"))
                    key_map = {
                        "json_opencode": "mcp",
                        "json_vscode_servers": "servers",
                        "json_zed": "context_servers",
                    }
                    key = key_map.get(spec.config_format, "mcpServers")
                    if SERVER_NAME in (data.get(key) or {}):
                        del data[key][SERVER_NAME]
                        spec.mcp_config.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                        removed_mcp = True
            if remove_skill and spec.skill_dir and spec.skill_dir.exists():
                shutil.rmtree(spec.skill_dir)
                removed_skill = True

        results.append(
            {
                "client": cid,
                "mcp_config": str(spec.mcp_config),
                "removed_mcp": removed_mcp,
                "removed_skill": removed_skill,
            }
        )
    return {"dry_run": dry_run, "clients": results}


def run_doctor(
    client_filter: Optional[Sequence[str]] = None,
    daemon_url: str = "http://127.0.0.1:8765",
    home_override: Optional[Path] = None,
) -> Dict[str, Any]:
    """REA-style readiness & environment diagnostic across OS, permissions, daemon, and all harnesses."""
    reg = get_harness_registry(home_override=home_override)
    cmd, args = build_mcp_command()

    os_checks: Dict[str, Any] = {
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "executable": sys.executable,
    }
    if sys.platform == "darwin":
        try:
            import threading
            from ..adapters.wecom_mac import ax

            perm_res: Dict[str, Any] = {}

            def _probe_mac_perms() -> None:
                try:
                    perm_res["accessibility_trusted"] = ax.is_trusted()
                    perm_res["screen_capture_trusted"] = ax.has_screen_capture_permission()
                except Exception as exc:
                    perm_res["accessibility_error"] = str(exc)

            t = threading.Thread(target=_probe_mac_perms, daemon=True)
            t.start()
            t.join(timeout=2.0)
            if t.is_alive():
                os_checks["accessibility_trusted"] = None
                os_checks["screen_capture_trusted"] = None
                os_checks["accessibility_warning"] = "macOS TCC permission check timed out (screen locked or headless session)"
            else:
                os_checks.update(perm_res)
        except Exception as exc:
            os_checks["accessibility_error"] = str(exc)

    # Check if local daemon is running (supports 0600 bearer token auth cleanly)
    daemon_running = False
    daemon_info: Dict[str, Any] = {}
    try:
        from ..transports.http_server import read_daemon_token

        headers = {}
        tok = read_daemon_token()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        req = urllib.request.Request(f"{daemon_url.rstrip('/')}/api/status", headers=headers)
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            daemon_running = bool(body.get("ok"))
            daemon_info = body.get("data") or {}
    except Exception:
        try:
            with urllib.request.urlopen(f"{daemon_url.rstrip('/')}/v1/health", timeout=1.5) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                daemon_running = bool(body.get("ok"))
                daemon_info = body.get("data") or {}
        except Exception:
            daemon_running = False

    targets = [reg[c] for c in client_filter if c in reg] if client_filter else list(reg.values())
    registrations = [_inspect_registration(spec, cmd, args) for spec in targets]

    healthy = bool(
        (os_checks.get("accessibility_trusted", True) is True)
        and (
            not client_filter
            or all(r["state"] == "aligned" for r in registrations)
        )
    )
    return {
        "healthy": healthy,
        "environment": os_checks,
        "daemon": {"url": daemon_url, "running": daemon_running, "status": daemon_info},
        "registrations": registrations,
        "supported_clients": list(reg.keys()),
    }
