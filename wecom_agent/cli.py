#!/usr/bin/env python3
"""Unified CLI for `wecom-agent` (REA-style setup/doctor/uninstall + daemon/web/mcp/export/scaffold/exec)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, List, Optional

from .adapters import create_adapter, list_registered_adapters
from .core.bus import CommandBus
from .core.policy import PolicyConfig, PolicyEngine
from .harnesses import (
    export_tools,
    get_harness_registry,
    init_plugin,
    run_doctor,
    setup_harnesses,
    uninstall_harnesses,
)
from .transports import MCPStdioServer, create_http_server
from .transports.http_server import ensure_daemon_token


def _print_result(res: dict[str, Any], as_json: bool) -> int:
    if as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if not res.get("ok"):
        err = res.get("error") or {}
        print(f"[ERROR] {err.get('code')}: {err.get('message')}", file=sys.stderr)
        if err.get("remediation"):
            print(f"  Hint: {err['remediation']}", file=sys.stderr)
        return 1
    print(json.dumps(res.get("data"), ensure_ascii=False, indent=2))
    return 0


def _parse_families(raw: Optional[str]) -> Optional[List[str]]:
    if not raw:
        return None
    return [x.strip() for x in raw.split(",") if x.strip()]


def main(argv: list[str] | None = None) -> int:
    supported_clients = list(get_harness_registry().keys())

    parser = argparse.ArgumentParser(
        prog="wecom-agent",
        description="Generic local IM automation core (SDK, headless daemon, optional Web UI, MCP & 10+ AI Harnesses).",
    )
    default_port = int(os.environ.get("WECOM_AGENT_PORT", "8765") or "8765")
    parser.add_argument("--adapter", default="auto", help=f"IM adapter driver (available: {', '.join(list_registered_adapters())})")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Output raw JSON ActionResponse")
    parser.add_argument("--read-only", action="store_true", help="Block all external_write actions via PolicyEngine")
    parser.add_argument("--allow-targets", default=None, help="Comma-separated exact chat whitelist for external_write actions")
    parser.add_argument("--allow-destructive", action="store_true", help="Allow destructive actions such as message.recall")
    parser.add_argument("--policy-file", default=None, help="Optional JSON policy file (defaults to ~/.wecom-agent/policy.json if present)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # 1. Headless Daemon (no Web UI) & Optional Official Web Console
    p_daemon = sub.add_parser("daemon", help="Start headless local API/SSE daemon (no Web UI; for Apps & multi-Harness lock sharing)")
    p_daemon.add_argument("--host", default="127.0.0.1")
    p_daemon.add_argument("--port", type=int, default=default_port)
    p_daemon.add_argument("--force-dry-run", action="store_true")
    p_daemon.add_argument("--no-shadow", action="store_true", help="Disable local Shadow SQLite store and realtime background syncer")
    p_daemon.add_argument("--enable-idle-hydration", action="store_true", help="Opt-in: silently switch into unread chats when idle (marks chats read in WeCom)")
    p_daemon.add_argument("--token", default=None, help="Explicit bearer token (default: auto-generated 0600 ~/.wecom-agent/daemon.token)")
    p_daemon.add_argument("--no-auth", action="store_true", help="Disable bearer token auth on local loopback daemon (NOT recommended)")

    p_web = sub.add_parser("web", help="Start optional official Web Console + local daemon")
    p_web.add_argument("--host", default="127.0.0.1")
    p_web.add_argument("--port", type=int, default=default_port)
    p_web.add_argument("--force-dry-run", action="store_true")
    p_web.add_argument("--no-shadow", action="store_true", help="Disable local Shadow SQLite store and realtime background syncer")
    p_web.add_argument("--enable-idle-hydration", action="store_true", help="Opt-in: silently switch into unread chats when idle (marks chats read in WeCom)")
    p_web.add_argument("--token", default=None, help="Explicit bearer token (default: auto-generated 0600 ~/.wecom-agent/daemon.token)")
    p_web.add_argument("--no-auth", action="store_true", help="Disable bearer token auth on local loopback daemon (NOT recommended)")

    # 2. Universal MCP Server (with optional --tool-families scoping)
    p_mcp = sub.add_parser("mcp", help="Run stdio MCP Server for any AI Agent Harness")
    p_mcp.add_argument("--daemon-url", default="http://127.0.0.1:8765")
    p_mcp.add_argument("--standalone", action="store_true")
    p_mcp.add_argument("--tool-families", default=None, help="Comma-separated filter: all,read,write,system,session,message,group,listener")

    # 3. REA-style Multi-Harness Setup / Doctor / Uninstall
    p_setup = sub.add_parser("setup", help="Register MCP & SKILL.md into one or more AI Agent Harnesses")
    p_setup.add_argument("--client", action="append", choices=supported_clients, default=[], help="Target harness (repeatable)")
    p_setup.add_argument("--all-detected", action="store_true", help="Configure every detected harness on this machine")
    p_setup.add_argument("--tool-families", default=None, help="Limit MCP tool families (e.g. 'read' or 'session,message')")
    p_setup.add_argument("--daemon-url", default="http://127.0.0.1:8765")
    p_setup.add_argument("--standalone", action="store_true")
    p_setup.add_argument("--dry-run", action="store_true")
    p_setup.add_argument("--no-skill", action="store_true")

    p_doc = sub.add_parser("doctor", help="Diagnose OS permissions, daemon health, and all 10 harness registrations")
    p_doc.add_argument("--client", action="append", choices=supported_clients, default=[])
    p_doc.add_argument("--daemon-url", default="http://127.0.0.1:8765")

    p_un = sub.add_parser("uninstall", help="Remove wecom-agent MCP & Skill from selected harnesses")
    p_un.add_argument("--client", required=True, action="append", choices=supported_clients)
    p_un.add_argument("--dry-run", action="store_true")
    p_un.add_argument("--keep-skill", action="store_true")

    # 4. Cross-Framework Exporter & Plugin/Bot Scaffolder
    p_exp = sub.add_parser("export-tools", help="Export 38 generic actions as OpenAI / Gemini / Anthropic / MCP / OpenAPI schema")
    p_exp.add_argument("--format", required=True, choices=["openai", "gemini", "anthropic", "mcp", "openapi"])
    p_exp.add_argument("--tool-families", default=None)
    p_exp.add_argument("--out", default=None, help="Optional output JSON file path")

    p_init = sub.add_parser("init-plugin", help="Scaffold a standalone custom Harness plugin, SDK bot, or custom IM adapter")
    p_init.add_argument(
        "--type",
        required=True,
        choices=[
            "antigravity",
            "claude_code",
            "cursor",
            "codex",
            "gemini_cli",
            "windsurf",
            "opencode",
            "vscode_copilot",
            "zed",
            "deepseek_harness",
            "custom_bot",
            "custom_adapter",
        ],
    )
    p_init.add_argument("--out", required=True, help="Target directory to create")
    p_init.add_argument("--name", default=None)

    # 5. Generic Action Executor & Shorthands
    p_exec = sub.add_parser("exec", help="Execute any generic action by ID with JSON params")
    p_exec.add_argument("action_id")
    p_exec.add_argument("params", nargs="?", default="{}")

    sub.add_parser("status", help="Show adapter status")
    sub.add_parser("capabilities", help="Show all capability statuses")

    p_sess = sub.add_parser("sessions", help="List chat sessions")
    p_sess.add_argument("--limit", type=int, default=20)
    p_sess.add_argument("--offset", type=int, default=0)

    sub.add_parser("unread", help="List unread chat sessions")

    p_sw = sub.add_parser("switch", help="Switch active chat")
    p_sw.add_argument("target")
    p_sw.add_argument("--exact", action="store_true")

    p_msg = sub.add_parser("messages", help="Read recent messages")
    p_msg.add_argument("--who", default=None)
    p_msg.add_argument("--limit", type=int, default=20)

    p_send = sub.add_parser("send", help="Send a text message")
    p_send.add_argument("--who", default=None)
    p_send.add_argument("--msg", required=True)
    p_send.add_argument("--dry-run", action="store_true")

    p_at = sub.add_parser("send-at", help="Send a group @mention message")
    p_at.add_argument("--who", default=None)
    p_at.add_argument("--at", required=True, action="append", dest="at_members")
    p_at.add_argument("--msg", default="")
    p_at.add_argument("--dry-run", action="store_true")

    p_img = sub.add_parser("send-image", help="Send a local image file")
    p_img.add_argument("--who", default=None)
    p_img.add_argument("--path", required=True)
    p_img.add_argument("--dry-run", action="store_true")

    p_files = sub.add_parser("send-files", help="Send one or more local files")
    p_files.add_argument("--who", default=None)
    p_files.add_argument("--path", required=True, action="append", dest="filepaths")
    p_files.add_argument("--dry-run", action="store_true")

    p_grp = sub.add_parser("members", help="List group chat members")
    p_grp.add_argument("--who", default=None)
    p_grp.add_argument("--limit", type=int, default=100)

    p_lst = sub.add_parser("listen", help="Listen for new messages")
    p_lst.add_argument("--who", required=True, action="append")
    p_lst.add_argument("--interval", type=float, default=1.5)

    args = parser.parse_args(argv)

    # Commands that do not require instantiating a live IM adapter
    if args.cmd == "setup":
        res = setup_harnesses(
            args.client,
            all_detected=args.all_detected,
            dry_run=args.dry_run,
            install_skill=not args.no_skill,
            tool_families=_parse_families(args.tool_families),
            adapter=args.adapter,
            daemon_url=args.daemon_url,
            standalone=args.standalone,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "doctor":
        res = run_doctor(client_filter=args.client or None, daemon_url=args.daemon_url)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("healthy") else 1

    if args.cmd == "uninstall":
        res = uninstall_harnesses(args.client, dry_run=args.dry_run, remove_skill=not args.keep_skill)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "export-tools":
        res = export_tools(fmt=args.format, tool_families=_parse_families(args.tool_families))
        rendered = json.dumps(res, ensure_ascii=False, indent=2)
        if args.out:
            from pathlib import Path
            Path(args.out).write_text(rendered + "\n", encoding="utf-8")
            print(f"Exported {args.format} schema to {args.out}")
        else:
            print(rendered)
        return 0

    if args.cmd == "init-plugin":
        res = init_plugin(plugin_type=args.type, out_dir=args.out, name=args.name)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    policy_cfg = PolicyConfig.from_env_and_file(
        policy_file=Path(args.policy_file) if getattr(args, "policy_file", None) else None,
        read_only=True if getattr(args, "read_only", False) else None,
        force_dry_run=True if getattr(args, "force_dry_run", False) else None,
        allow_targets=_parse_families(getattr(args, "allow_targets", None)),
        allow_destructive=True if getattr(args, "allow_destructive", False) else None,
    )
    policy = PolicyEngine(policy_cfg)

    if args.cmd == "mcp":
        srv = MCPStdioServer(
            adapter_name=args.adapter,
            daemon_url=None if args.standalone else args.daemon_url,
            tool_families=_parse_families(args.tool_families),
            policy=policy,
        )
        srv.serve_stdio()
        return 0

    # Live adapter commands
    adapter = create_adapter(args.adapter)
    bus = CommandBus(adapter, policy=policy)

    if args.cmd in ("daemon", "web"):
        enable_ui = args.cmd == "web"
        shadow_enabled = (not getattr(args, "no_shadow", False)) and adapter.adapter_id != "mock"
        if shadow_enabled:
            bus.enable_shadow(
                start_syncer=True,
                enable_idle_hydration=bool(getattr(args, "enable_idle_hydration", False)),
            )
        auth_token = None if getattr(args, "no_auth", False) else (getattr(args, "token", None) or ensure_daemon_token())
        try:
            server = create_http_server(
                bus,
                host=args.host,
                port=args.port,
                enable_web_ui=enable_ui,
                auth_token=auth_token,
            )
        except OSError as exc:
            print(
                f"[ERROR] Failed to bind http://{args.host}:{args.port} ({exc}). "
                f"Note: WeCom 5.x bundles WeComAgentAssistant which may also use port 8765 — pass --port or WECOM_AGENT_PORT.",
                file=sys.stderr,
            )
            bus.close_shadow()
            return 1
        mode = "Web Console + Daemon" if enable_ui else "Headless Daemon (API/SSE only)"
        shadow_info = f" | Shadow DB: {bus.shadow.db_path}" if bus.shadow else ""
        auth_info = " | Auth: bearer(0600)" if auth_token else " | Auth: disabled"
        print(f"wecom-agent ({adapter.adapter_id}) [{mode}] running at http://{args.host}:{args.port}{shadow_info}{auth_info}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            adapter.stop_listening()
            bus.close_shadow()
            server.server_close()
        return 0

    if args.cmd == "exec":
        return _print_result(bus.execute(args.action_id, json.loads(args.params), source="cli"), args.as_json)
    if args.cmd == "status":
        return _print_result(bus.execute("system.status", {}, source="cli"), args.as_json)
    if args.cmd == "capabilities":
        return _print_result(bus.execute("system.capabilities", {}, source="cli"), args.as_json)
    if args.cmd == "sessions":
        return _print_result(bus.execute("session.list", {"limit": args.limit, "offset": args.offset}, source="cli"), args.as_json)
    if args.cmd == "unread":
        return _print_result(bus.execute("session.unread.list", {}, source="cli"), args.as_json)
    if args.cmd == "switch":
        return _print_result(bus.execute("session.switch", {"target": args.target, "exact": args.exact}, source="cli"), args.as_json)
    if args.cmd == "messages":
        return _print_result(bus.execute("message.list", {"target": args.who, "limit": args.limit}, source="cli"), args.as_json)
    if args.cmd == "send":
        return _print_result(bus.execute("message.send", {"content": args.msg, "target": args.who, "dry_run": args.dry_run}, source="cli"), args.as_json)
    if args.cmd == "send-at":
        return _print_result(bus.execute("message.send_at", {"content": args.msg, "at_members": args.at_members, "target": args.who, "dry_run": args.dry_run}, source="cli"), args.as_json)
    if args.cmd == "send-image":
        return _print_result(bus.execute("message.send_image", {"image_path": args.path, "target": args.who, "dry_run": args.dry_run}, source="cli"), args.as_json)
    if args.cmd == "send-files":
        return _print_result(bus.execute("message.send_files", {"filepaths": args.filepaths, "target": args.who, "dry_run": args.dry_run}, source="cli"), args.as_json)
    if args.cmd == "members":
        return _print_result(bus.execute("group.members.list", {"target": args.who, "limit": args.limit}, source="cli"), args.as_json)
    if args.cmd == "listen":
        for who in args.who:
            bus.execute("listener.add", {"target": who}, source="cli")
        bus.execute("listener.start", {"interval": args.interval}, source="cli")
        sub_q = bus.events.subscribe()
        print(f"Listening on {args.who} (Ctrl+C to stop)...", flush=True)
        try:
            while True:
                ev = sub_q.get()
                print(json.dumps(ev, ensure_ascii=False), flush=True)
        except KeyboardInterrupt:
            bus.execute("listener.stop", {}, source="cli")
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
