"""Zero-dependency JSON-RPC 2.0 stdio MCP Server for wecom-agent.

Architecture:
- Reads tool definitions directly from `wecom_agent/spec/actions.schema.json` (Single Source of Truth).
- If a local `wecom-agent web` daemon is running (default `http://127.0.0.1:8765`), proxies every
  tool call through `/v1/execute` so Web, Apps, and multiple AI Harnesses share ONE CommandBus lock!
- If no daemon is running, lazily boots an in-process CommandBus with `create_adapter()`.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .. import __version__
from ..adapters import create_adapter
from ..core.bus import CommandBus
from ..harnesses.exporter import filter_actions

SPEC_PATH = Path(__file__).resolve().parent.parent / "spec" / "actions.schema.json"


def load_action_specs(tool_families: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    data = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
    return filter_actions(list(data.get("actions", [])), tool_families=tool_families)


class MCPStdioServer:
    def __init__(
        self,
        adapter_name: str = "auto",
        daemon_url: Optional[str] = "http://127.0.0.1:8765",
        bus: Optional[CommandBus] = None,
        tool_families: Optional[Sequence[str]] = None,
    ) -> None:
        self._adapter_name = adapter_name
        self._daemon_url = daemon_url.rstrip("/") if daemon_url else None
        self._bus = bus
        self._specs = load_action_specs(tool_families=tool_families)
        self._mcp_to_action = {s["mcp_name"]: s["id"] for s in self._specs}

    def _get_local_bus(self) -> CommandBus:
        if self._bus is None:
            adapter = create_adapter(self._adapter_name)
            self._bus = CommandBus(adapter)
        return self._bus

    def _execute_action(self, action_id: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        # Prefer running daemon so Web + Agents share the single UI lock
        if self._daemon_url and self._bus is None:
            try:
                body = json.dumps(
                    {"action": action_id, "params": arguments, "source": "mcp"},
                    ensure_ascii=False,
                ).encode("utf-8")
                req = urllib.request.Request(
                    f"{self._daemon_url}/v1/execute",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                req_timeout = max(30.0, float(arguments.get("timeout_seconds", 0) or 0) + 10.0)
                with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                pass
        return self._get_local_bus().execute(action_id, arguments, source="mcp")

    def handle_request(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        req_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}

        if method == "notifications/initialized":
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "wecom-agent", "version": __version__},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            tools = []
            for spec in self._specs:
                risk = spec.get("risk", "read")
                tools.append(
                    {
                        "name": spec["mcp_name"],
                        "description": spec["description"],
                        "inputSchema": spec["input_schema"],
                        "annotations": {
                            "readOnlyHint": risk == "read",
                            "destructiveHint": risk == "destructive",
                            "openWorldHint": risk == "external_write",
                        },
                    }
                )
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}

        if method == "tools/call":
            tool_name = params.get("name", "")
            arguments = params.get("arguments") or {}
            action_id = self._mcp_to_action.get(tool_name)
            if not action_id:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                }
            res = self._execute_action(action_id, arguments)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(res, ensure_ascii=False, indent=2),
                        }
                    ],
                    "isError": not res.get("ok", False),
                },
            }

        if req_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve_stdio(self) -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            resp = self.handle_request(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
