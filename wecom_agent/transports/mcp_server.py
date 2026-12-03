"""Zero-dependency JSON-RPC 2.0 stdio MCP Server for wecom-agent.

Architecture:
- Reads tool definitions directly from `wecom_agent/spec/actions.schema.json` (Single Source of Truth).
- If a local `wecom-agent web` / `daemon` is running (default `http://127.0.0.1:8765`), proxies every
  tool call through `/v1/execute` with automatic Bearer token auth (`~/.wecom-agent/daemon.token`)
  so Web, Apps, and multiple AI Harnesses share ONE CommandBus lock!
- If no daemon is running, lazily boots an in-process CommandBus with `PolicyConfig.from_env_and_file()`.
- Strips UI-only screen coordinates (`media_rect`, `avatar_rect`, reaction `rect`) and emits compact
  JSON to minimize LLM token consumption.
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
from ..core.policy import PolicyConfig, PolicyEngine
from ..harnesses.exporter import filter_actions
from .http_server import read_daemon_token

SPEC_PATH = Path(__file__).resolve().parent.parent / "spec" / "actions.schema.json"
_UI_ONLY_KEYS = frozenset(("media_rect", "avatar_rect"))


def _sanitize_for_llm(obj: Any) -> Any:
    """Recursively strip UI-only screen coordinate fields so MCP tool output stays token-lean."""
    if isinstance(obj, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in obj.items():
            if k in _UI_ONLY_KEYS:
                continue
            if k == "reactions" and isinstance(v, list):
                cleaned[k] = [
                    {rk: rv for rk, rv in item.items() if rk != "rect"} if isinstance(item, dict) else item
                    for item in v
                ]
            else:
                cleaned[k] = _sanitize_for_llm(v)
        return cleaned
    if isinstance(obj, list):
        return [_sanitize_for_llm(item) for item in obj]
    return obj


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
        policy: Optional[PolicyEngine] = None,
        auth_token: Optional[str] = None,
    ) -> None:
        self._adapter_name = adapter_name
        self._daemon_url = daemon_url.rstrip("/") if daemon_url else None
        self._bus = bus
        self._policy = policy
        self._auth_token = auth_token
        self._specs = load_action_specs(tool_families=tool_families)
        self._mcp_to_action = {s["mcp_name"]: s["id"] for s in self._specs}

    def _get_local_bus(self) -> CommandBus:
        if self._bus is None:
            adapter = create_adapter(self._adapter_name)
            pol = self._policy or PolicyEngine(PolicyConfig.from_env_and_file())
            self._bus = CommandBus(adapter, policy=pol)
        return self._bus

    def _execute_action(self, action_id: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        # Prefer running daemon so Web + Agents share the single UI lock
        if self._daemon_url and self._bus is None:
            try:
                body = json.dumps(
                    {"action": action_id, "params": arguments, "source": "mcp"},
                    ensure_ascii=False,
                ).encode("utf-8")
                headers = {"Content-Type": "application/json"}
                tok = self._auth_token or read_daemon_token()
                if tok:
                    headers["Authorization"] = f"Bearer {tok}"
                req = urllib.request.Request(
                    f"{self._daemon_url}/v1/execute",
                    data=body,
                    headers=headers,
                    method="POST",
                )
                req_timeout = max(
                    30.0,
                    float(arguments.get("timeout_seconds", 0) or 0) + 10.0,
                    float(arguments.get("wait_seconds", 0) or 0) + float(arguments.get("settle_window_seconds", 0) or 0) + 15.0,
                    float(arguments.get("idle_timeout_seconds", 0) or 0) + 15.0,
                )
                with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as http_err:
                try:
                    raw = http_err.read().decode("utf-8")
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict) and "ok" in parsed:
                        return parsed
                except Exception:
                    pass
                return {
                    "ok": False,
                    "action": action_id,
                    "error": {"code": f"HTTP_{http_err.code}", "message": str(http_err)},
                }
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
                    "instructions": (
                        "WeCom Agent zero-focus operating rules: "
                        "(1) For continuous or burst multi-video/media monitoring (even rapid back-to-back sends or muted background chats), "
                        "first snapshot `cursor_seq = wecom_list_cached_media().latest_cursor_seq` (or `since_seq = wecom_poll_events().current_seq`), "
                        "then loop `wecom_wait_cached_media(media_types=['video'], cursor_seq=..., max_items=20, settle_window_seconds=1.0)` "
                        "or `wecom_poll_events(since_seq=..., event_types=['media.ready','message.created'], wait_seconds=30)` and advance using `next_cursor_seq`/`next_seq` — NEVER advance using wall-clock timestamps. "
                        "(2) To extract multiple videos/files from one chat (including same-duration bursts or forwarded bundles), call `wecom_extract_media_batch` instead of looping `wecom_extract_media`."
                    ),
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
            lean_res = _sanitize_for_llm(res)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(lean_res, ensure_ascii=False, separators=(",", ":")),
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
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
                resp = self.handle_request(req)
                if resp is not None:
                    sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                    sys.stdout.flush()
            except Exception as exc:
                err_resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": str(exc)}}
                sys.stdout.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
