"""HTTP/REST + SSE + Generic /v1/execute + /v1/schema Daemon & Web Console server."""

from __future__ import annotations

import json
import queue
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict
from urllib.parse import parse_qs, urlparse

from ..core.bus import CommandBus

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
SPEC_PATH = Path(__file__).resolve().parent.parent / "spec" / "actions.schema.json"


def make_handler(bus: CommandBus, enable_web_ui: bool = True):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, data: Any, status: int = 200) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: Path, content_type: str) -> None:
            if not path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            data = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def _respond_action(self, action_id: str, params: Dict[str, Any], source: str = "http") -> None:
            res = bus.execute(action_id, params, source=source)
            err_code = (res.get("error") or {}).get("code", "")
            status = 200 if res["ok"] else (400 if err_code == "INVALID_PARAMS" else (403 if err_code == "POLICY_BLOCKED" else 500))
            self._send_json(res, status=status)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                if enable_web_ui:
                    self._send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
                else:
                    self._send_json(
                        {
                            "ok": True,
                            "mode": "headless_daemon",
                            "adapter": bus.adapter.adapter_id,
                            "endpoints": ["/v1/execute", "/v1/schema", "/v1/events/stream", "/api/status"],
                        }
                    )
                return

            if path in ("/api/schema", "/v1/schema"):
                self._send_file(SPEC_PATH, "application/json; charset=utf-8")
                return

            if path in ("/api/status", "/v1/system/status"):
                self._respond_action("system.status", {})
                return

            if path in ("/api/capabilities", "/v1/system/capabilities"):
                self._respond_action("system.capabilities", {})
                return

            if path in ("/api/sessions", "/v1/sessions"):
                limit = int(qs.get("limit", ["30"])[0])
                offset = int(qs.get("offset", ["0"])[0])
                self._respond_action("session.list", {"limit": limit, "offset": offset})
                return

            if path in ("/api/sessions/unread", "/v1/sessions/unread"):
                limit = int(qs.get("limit", ["50"])[0])
                include_muted = qs.get("include_muted", ["true"])[0].lower() != "false"
                self._respond_action("session.unread.list", {"limit": limit, "include_muted": include_muted})
                return

            if path in ("/api/messages", "/v1/messages"):
                target = qs.get("target", [None])[0] or None
                limit = int(qs.get("limit", ["30"])[0])
                self._respond_action("message.list", {"target": target, "limit": limit})
                return

            if path in ("/api/group/members", "/v1/group/members"):
                target = qs.get("target", [None])[0] or None
                limit = int(qs.get("limit", ["100"])[0])
                self._respond_action("group.members.list", {"target": target, "limit": limit})
                return

            if path in ("/api/group/announcement", "/v1/group/announcement"):
                target = qs.get("target", [None])[0] or None
                self._respond_action("group.announcement.get", {"target": target})
                return

            if path in ("/api/listeners", "/v1/listeners"):
                self._respond_action("listener.list", {})
                return

            if path in ("/api/events", "/v1/events"):
                self._send_json(
                    {
                        "ok": True,
                        "data": {
                            "events": bus.events.recent(50),
                            "calls": bus.audit_log(60),
                        },
                    }
                )
                return

            if path in ("/api/events/stream", "/v1/events/stream"):
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                sub = bus.events.subscribe()
                try:
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    while True:
                        try:
                            ev = sub.get(timeout=15.0)
                            data = json.dumps(ev, ensure_ascii=False).encode("utf-8")
                            self.wfile.write(b"event: message\ndata: " + data + b"\n\n")
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b": heartbeat\n\n")
                            self.wfile.flush()
                except Exception:
                    pass
                finally:
                    bus.events.unsubscribe(sub)
                return

            if path in ("/api/media/crop", "/v1/media/crop"):
                x = float(qs.get("x", ["0"])[0])
                y = float(qs.get("y", ["0"])[0])
                w = float(qs.get("w", ["0"])[0])
                h = float(qs.get("h", ["0"])[0])
                png = bus.adapter.capture_media_thumbnail(x, y, w, h)
                if not png:
                    self.send_error(HTTPStatus.FORBIDDEN, "Screen recording permission required or unsupported")
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(png)
                return

            self._send_json({"ok": False, "error": {"code": "NOT_FOUND", "message": path}}, status=404)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                payload = self._read_json()
            except Exception as exc:
                self._send_json({"ok": False, "error": {"code": "INVALID_JSON", "message": str(exc)}}, status=400)
                return

            if path == "/v1/execute":
                action_id = str(payload.get("action", "")).strip()
                params = payload.get("params") or {}
                source = str(payload.get("source", "daemon_client"))
                if not action_id:
                    self._send_json({"ok": False, "error": {"code": "INVALID_PARAMS", "message": "action is required"}}, status=400)
                    return
                self._respond_action(action_id, params, source=source)
                return

            route_map = {
                "/api/chat/switch": "session.switch",
                "/v1/sessions/switch": "session.switch",
                "/api/messages/send": "message.send",
                "/v1/messages/send": "message.send",
                "/api/messages/send_at": "message.send_at",
                "/api/messages/send_image": "message.send_image",
                "/api/messages/send_files": "message.send_files",
                "/api/messages/draft": "message.draft.set",
                "/api/messages/quote": "message.quote_reply",
                "/api/messages/forward": "message.forward",
                "/api/messages/recall": "message.recall",
                "/api/messages/copy": "message.copy_text",
                "/api/messages/transcribe": "message.voice.transcribe",
                "/api/messages/load_more": "message.history.load_more",
                "/api/listeners/add": "listener.add",
                "/api/listeners/remove": "listener.remove",
                "/api/listeners/mode": "listener.mode.set",
                "/api/listeners/start": "listener.start",
                "/api/listeners/stop": "listener.stop",
            }
            if path in route_map:
                self._respond_action(route_map[path], payload)
                return

            self._send_json({"ok": False, "error": {"code": "NOT_FOUND", "message": path}}, status=404)

    return Handler


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def create_http_server(
    bus: CommandBus,
    host: str = "127.0.0.1",
    port: int = 8765,
    enable_web_ui: bool = True,
) -> ThreadingHTTPServer:
    return ReusableThreadingHTTPServer((host, port), make_handler(bus, enable_web_ui=enable_web_ui))
