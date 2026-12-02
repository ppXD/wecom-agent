#!/usr/bin/env python3
"""Unified CLI entrypoint for `wecom-agent` (web | mcp | setup | exec | actions)."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .adapters import create_adapter
from .core.bus import CommandBus
from .core.policy import PolicyConfig, PolicyEngine
from .transports import MCPStdioServer, create_http_server, setup_harness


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="wecom-agent",
        description="Generic local IM automation core (WeCom macOS/Windows) for Web, CLI, SDK, and AI Harnesses.",
    )
    parser.add_argument("--adapter", default="auto", choices=["auto", "wecom_mac", "wecom_win", "mock"])
    parser.add_argument("--json", action="store_true", dest="as_json", help="Output raw JSON ActionResponse")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # 1. Web Console & Daemon
    p_web = sub.add_parser("web", help="Start local daemon + Web Console (REST + SSE)")
    p_web.add_argument("--host", default="127.0.0.1")
    p_web.add_argument("--port", type=int, default=8765)
    p_web.add_argument("--force-dry-run", action="store_true")

    # 2. MCP Server
    p_mcp = sub.add_parser("mcp", help="Run stdio MCP Server for AI Agent Harnesses")
    p_mcp.add_argument("--daemon-url", default="http://127.0.0.1:8765")
    p_mcp.add_argument("--standalone", action="store_true")

    # 3. Harness Setup
    p_setup = sub.add_parser("setup", help="Register MCP & SKILL.md into an AI Agent Harness")
    p_setup.add_argument("--client", required=True, choices=["antigravity", "claude_code", "cursor"])
    p_setup.add_argument("--dry-run", action="store_true")
    p_setup.add_argument("--no-skill", action="store_true")

    # 4. Generic Action Executor (supports all 38 actions!)
    p_exec = sub.add_parser("exec", help="Execute any generic action by ID with JSON params")
    p_exec.add_argument("action_id", help="e.g. message.send_image, session.unread.list, group.announcement.get")
    p_exec.add_argument("params", nargs="?", default="{}", help="JSON object of parameters")

    # 5. Convenient Shorthand Subcommands
    sub.add_parser("status", help="Show adapter status")
    sub.add_parser("capabilities", help="Show all 38+ capability statuses")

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

    p_at = sub.add_parser("send-at", help="Send a group message mentioning (@) members")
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

    if args.cmd == "setup":
        plan = setup_harness(args.client, dry_run=args.dry_run, install_skill=not args.no_skill)
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "mcp":
        srv = MCPStdioServer(
            adapter_name=args.adapter,
            daemon_url=None if args.standalone else args.daemon_url,
        )
        srv.serve_stdio()
        return 0

    adapter = create_adapter(args.adapter)
    policy = PolicyEngine(PolicyConfig(force_dry_run=getattr(args, "force_dry_run", False)))
    bus = CommandBus(adapter, policy=policy)

    if args.cmd == "web":
        server = create_http_server(bus, host=args.host, port=args.port)
        print(f"wecom-agent ({adapter.adapter_id}) running at http://{args.host}:{args.port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            adapter.stop_listening()
            server.server_close()
        return 0

    if args.cmd == "exec":
        params = json.loads(args.params)
        return _print_result(bus.execute(args.action_id, params, source="cli"), args.as_json)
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
