"""HTTP/REST + SSE + Media Upload/Streaming + AI Copilot + Web Console server."""

from __future__ import annotations

import hmac
import json
import mimetypes
import os
import queue
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from ..core.bus import CommandBus
from ..harnesses.local_runner import (
    discover_local_harnesses,
    execute_web_ai,
    fetch_openai_models,
    get_harness_install_job,
    load_ai_config,
    public_ai_config,
    save_ai_config,
    start_harness_install,
    test_ai_connection,
)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
SPEC_PATH = Path(__file__).resolve().parent.parent / "spec" / "actions.schema.json"
ASSETS_DIR = Path(__file__).resolve().parent.parent.parent / "assets"
UPLOAD_DIR = Path(tempfile.gettempdir()) / "wecom_agent_uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
_MEDIA_CACHE_LOCK = threading.Lock()
_MEDIA_CACHE: Dict[str, Tuple[float, bytes]] = {}
_MEDIA_CACHE_TTL = 1800.0
_MEDIA_CACHE_MAX = 900
_EXTRACTED_MEDIA_CACHE: Dict[str, Dict[str, Any]] = {}


def _sniff_content_type(path: Path) -> str:
    try:
        with path.open("rb") as fh:
            head = fh.read(32)
    except Exception:
        head = b""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "video/mp4"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    if path.suffix.lower() in (".mov", ".mp4", ".m4v"):
        return "video/mp4"
    return mimetypes.guess_type(str(path))[0] or "application/octet-stream"


def _local_summarize(chat: str, messages: list[dict[str, Any]], prompt: str = "") -> str:
    """Zero-API-key structured local digest fallback."""
    if not messages:
        return f"「{chat}」在所選範圍內沒有可總結的訊息。"
    counts = Counter(m.get("msg_type", "unknown") for m in messages)
    times = [m["time"] for m in messages if m.get("time")]
    span = f"{times[0]} ～ {times[-1]}" if len(times) >= 2 else (times[0] if times else "近期")
    text_msgs = [m for m in messages if m.get("msg_type") == "text" and m.get("content", "").strip()]
    lines = [
        f"### {chat} · 對話速覽",
        f"- **時間範圍**：{span}",
        f"- **訊息統計**：共 {len(messages)} 則（"
        + "、".join(f"{k}: {v}" for k, v in counts.items())
        + "）",
    ]
    if text_msgs:
        lines.append("- **關鍵文字摘錄**：")
        for m in text_msgs[-8:]:
            who = m.get("sender") or ("我" if m.get("is_self") else "對方")
            snippet = m["content"].replace("\n", " ").strip()[:120]
            lines.append(f"  - [{who}] {snippet}")
    if counts.get("voice", 0) > 0:
        lines.append(f"- **提示**：包含 {counts['voice']} 則語音訊息，可點擊「語音轉文字」後重新總結以獲得完整內容。")
    if prompt:
        lines.append(f"\n> 註：目前使用本機快速摘要模式（未設定外部 LLM API Key）；在右上角「AI 設定」填入 OpenAI 相容端點即可啟用大模型深度回答「{prompt[:40]}」。")
    return "\n".join(lines)


def _llm_chat_complete(
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
) -> str:
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url = url + "/chat/completions"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.3,
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=45.0) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"].strip()


_LOOPBACK_HOSTS = frozenset(("127.0.0.1", "localhost", "::1", "[::1]"))


def default_token_path() -> Path:
    return Path.home() / ".wecom-agent" / "daemon.token"


def ensure_daemon_token(token_path: Optional[Path] = None) -> str:
    """Load or generate a 256-bit local daemon bearer token stored with 0600 permissions."""
    env_tok = os.environ.get("WECOM_AGENT_TOKEN", "").strip()
    if env_tok:
        return env_tok
    p = token_path or default_token_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    if p.is_file():
        existing = p.read_text(encoding="utf-8").strip()
        if len(existing) >= 32:
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass
            return existing
    tok = secrets.token_hex(32)
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (tok + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return tok


def read_daemon_token(token_path: Optional[Path] = None) -> Optional[str]:
    """Read local daemon bearer token from WECOM_AGENT_TOKEN env or ~/.wecom-agent/daemon.token."""
    env_tok = os.environ.get("WECOM_AGENT_TOKEN", "").strip()
    if env_tok:
        return env_tok
    p = token_path or default_token_path()
    if p.is_file():
        try:
            tok = p.read_text(encoding="utf-8").strip()
            return tok or None
        except OSError:
            return None
    return None


def make_handler(bus: CommandBus, enable_web_ui: bool = True, auth_token: Optional[str] = None):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _extract_host_name(self, host_hdr: str) -> str:
            h = (host_hdr or "").strip().lower()
            if h.startswith("["):
                return h.split("]", 1)[0] + "]"
            return h.split(":", 1)[0]

        def _extract_token(self, qs: Optional[Dict[str, Any]] = None) -> str:
            auth = (self.headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                return auth[7:].strip()
            x_tok = (self.headers.get("X-WeCom-Token") or "").strip()
            if x_tok:
                return x_tok
            if qs:
                q_tok = (qs.get("token", [""])[0] or "").strip()
                if q_tok:
                    return q_tok
            cookie_hdr = self.headers.get("Cookie") or ""
            if cookie_hdr:
                jar: SimpleCookie = SimpleCookie()
                try:
                    jar.load(cookie_hdr)
                    m = jar.get("wecom_agent_token")
                    if m and m.value:
                        return m.value.strip()
                except Exception:
                    pass
            return ""

        def _guard_request(self, *, is_write: bool, path: str, qs: Optional[Dict[str, Any]] = None) -> bool:
            """Enforce loopback Host (anti-DNS-rebinding), Origin/Sec-Fetch-Site/Content-Type (anti-CSRF), and Bearer token."""
            host_hdr = self.headers.get("Host") or ""
            if host_hdr:
                host_only = self._extract_host_name(host_hdr)
                if host_only not in _LOOPBACK_HOSTS:
                    self._send_json(
                        {"ok": False, "error": {"code": "HOST_NOT_ALLOWED", "message": f"Disallowed Host header: {host_hdr}"}},
                        status=403,
                    )
                    return False

            if is_write:
                sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                if sfs and sfs not in ("same-origin", "none"):
                    self._send_json(
                        {"ok": False, "error": {"code": "CSRF_BLOCKED", "message": f"Cross-site request blocked (Sec-Fetch-Site={sfs})"}},
                        status=403,
                    )
                    return False
                origin = (self.headers.get("Origin") or "").strip()
                if origin:
                    op = urlparse(origin)
                    srv_port = getattr(self.server, "server_port", None)
                    origin_host = (op.hostname or "").lower()
                    if op.scheme != "http" or origin_host not in ("127.0.0.1", "localhost", "::1") or (srv_port and op.port != srv_port):
                        self._send_json(
                            {"ok": False, "error": {"code": "CSRF_BLOCKED", "message": f"Cross-origin request blocked (Origin={origin})"}},
                            status=403,
                        )
                        return False
                    if path != "/api/upload":
                        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                        if ctype != "application/json":
                            self._send_json(
                                {"ok": False, "error": {"code": "UNSUPPORTED_MEDIA_TYPE", "message": "Browser POST requires Content-Type: application/json"}},
                                status=415,
                            )
                            return False

            if auth_token:
                public_get = not is_write and path in ("/", "/index.html", "/assets/logo.svg", "/v1/health", "/healthz", "/api/health")
                if not public_get:
                    supplied = self._extract_token(qs)
                    if not supplied or not hmac.compare_digest(supplied, auth_token):
                        self._send_json(
                            {"ok": False, "error": {"code": "UNAUTHORIZED", "message": "Missing or invalid daemon bearer token"}},
                            status=401,
                        )
                        return False
            return True

        def _send_json(self, data: Any, status: int = 200) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: Path, content_type: str | None = None) -> None:
            if not path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            ctype = content_type or _sniff_content_type(path)
            size = path.stat().st_size
            range_hdr = self.headers.get("Range")
            if range_hdr and range_hdr.startswith("bytes="):
                try:
                    spec = range_hdr.replace("bytes=", "").split(",")[0].strip()
                    start_s, end_s = spec.split("-")
                    start = int(start_s) if start_s else 0
                    end = int(end_s) if end_s else size - 1
                    end = min(end, size - 1)
                    if start <= end < size:
                        length = end - start + 1
                        with path.open("rb") as fh:
                            fh.seek(start)
                            chunk = fh.read(length)
                        self.send_response(HTTPStatus.PARTIAL_CONTENT)
                        self.send_header("Content-Type", ctype)
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                        self.send_header("Content-Length", str(length))
                        self.end_headers()
                        self.wfile.write(chunk)
                        return
                except Exception:
                    pass
            data = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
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

        def _send_web_index(self) -> None:
            idx_path = STATIC_DIR / "index.html"
            if not idx_path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            html_bytes = idx_path.read_bytes()
            if auth_token:
                inject = f"<script>window.__WECOM_AUTH_TOKEN__={json.dumps(auth_token)};</script></head>".encode("utf-8")
                html_bytes = html_bytes.replace(b"</head>", inject, 1)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            if auth_token:
                self.send_header("Set-Cookie", f"wecom_agent_token={auth_token}; HttpOnly; SameSite=Strict; Path=/")
            self.end_headers()
            self.wfile.write(html_bytes)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            if not self._guard_request(is_write=False, path=path, qs=qs):
                return

            if path in ("/", "/index.html"):
                if enable_web_ui:
                    self._send_web_index()
                else:
                    self._send_json(
                        {
                            "ok": True,
                            "mode": "headless_daemon",
                            "adapter": bus.adapter.adapter_id,
                            "auth_required": bool(auth_token),
                            "endpoints": ["/v1/execute", "/v1/schema", "/v1/events/stream", "/api/status"],
                        }
                    )
                return

            if path == "/assets/logo.svg":
                self._send_file(ASSETS_DIR / "logo.svg", "image/svg+xml")
                return

            if path.startswith("/api/uploads/"):
                safe_name = Path(unquote(path[len("/api/uploads/"):])).name
                self._send_file(UPLOAD_DIR / safe_name)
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
                freshness = (qs.get("freshness", ["auto"])[0] or "auto").strip()
                self._respond_action("session.list", {"limit": limit, "offset": offset, "freshness": freshness})
                return

            if path in ("/api/sessions/unread", "/v1/sessions/unread"):
                limit = int(qs.get("limit", ["50"])[0])
                include_muted = qs.get("include_muted", ["true"])[0].lower() != "false"
                self._respond_action("session.unread.list", {"limit": limit, "include_muted": include_muted})
                return

            if path in ("/api/messages", "/v1/messages"):
                target = qs.get("target", [None])[0] or None
                limit = int(qs.get("limit", ["30"])[0])
                freshness = (qs.get("freshness", ["auto"])[0] or "auto").strip()
                self._respond_action("message.list", {"target": target, "limit": limit, "freshness": freshness})
                return

            if path in ("/v1/health", "/healthz", "/api/health"):
                sh_stats = bus.shadow.stats() if bus.shadow else None
                self._send_json(
                    {
                        "ok": True,
                        "data": {
                            "status": "healthy",
                            "adapter": bus.adapter.adapter_id,
                            "platform": bus.adapter.platform_name,
                            "shadow_running": bool(bus.syncer and bus.syncer.running),
                            "store": sh_stats,
                        },
                    }
                )
                return

            if path in ("/api/shadow/stats", "/v1/shadow/stats", "/v1/shadow/status"):
                if bus.syncer:
                    data = bus.syncer.status()
                elif bus.shadow:
                    data = {"running": False, "store": bus.shadow.stats()}
                else:
                    data = {"running": False, "store": None}
                if hasattr(bus.adapter, "plaintext_index_stats"):
                    try:
                        pi = bus.adapter.plaintext_index_stats()
                        if pi:
                            data["plaintext_index"] = pi
                    except Exception:
                        pass
                self._send_json({"ok": True, "data": data})
                return

            if path in ("/api/shadow/index/conversations", "/v1/shadow/index/conversations"):
                q = (qs.get("q", [""])[0] or qs.get("keyword", [""])[0] or "").strip() or None
                limit = max(1, min(500, int(qs.get("limit", ["50"])[0])))
                items = (
                    bus.adapter.search_plaintext_conversations(keyword=q, limit=limit)
                    if hasattr(bus.adapter, "search_plaintext_conversations")
                    else []
                )
                self._send_json(
                    {
                        "ok": True,
                        "data": {
                            "keyword": q or "",
                            "count": len(items),
                            "conversations": items,
                            "source": "plaintext_index",
                        },
                    }
                )
                return

            if path in ("/api/ai/harnesses", "/v1/ai/harnesses"):
                refresh = (qs.get("refresh", ["0"])[0] or "0").strip().lower() in ("1", "true", "yes")
                cfg = load_ai_config()
                disc = discover_local_harnesses(refresh=refresh, ai_config=cfg)
                self._send_json({"ok": True, "data": {**disc, "config": public_ai_config(cfg)}})
                return

            if path.startswith("/api/ai/harnesses/install/") or path.startswith("/v1/ai/harnesses/install/"):
                job_id = path.rsplit("/", 1)[-1].strip()
                job = get_harness_install_job(job_id)
                if not job:
                    self._send_json({"ok": False, "error": {"code": "NOT_FOUND", "message": "Install job not found"}}, status=404)
                    return
                self._send_json({"ok": True, "data": job})
                return

            if path in ("/api/ai/config", "/v1/ai/config"):
                cfg = load_ai_config()
                self._send_json({"ok": True, "data": public_ai_config(cfg)})
                return

            if path in ("/api/shadow/index/media", "/v1/shadow/index/media"):
                filename = (qs.get("filename", [""])[0] or qs.get("q", [""])[0] or "").strip() or None
                ext = (qs.get("ext", [""])[0] or "").strip() or None
                min_size = max(0, int(qs.get("min_size", ["0"])[0]))
                limit = max(1, min(200, int(qs.get("limit", ["30"])[0])))
                items = (
                    bus.adapter.find_cached_media(filename=filename, ext=ext, min_size=min_size, limit=limit)
                    if hasattr(bus.adapter, "find_cached_media")
                    else []
                )
                self._send_json(
                    {
                        "ok": True,
                        "data": {
                            "filename": filename or "",
                            "ext": ext or "",
                            "count": len(items),
                            "media": items,
                            "source": "plaintext_index",
                        },
                    }
                )
                return

            if path in ("/api/shadow/sessions", "/v1/shadow/sessions"):
                limit = int(qs.get("limit", ["60"])[0])
                offset = int(qs.get("offset", ["0"])[0])
                sessions = bus.shadow.list_sessions(limit=limit, offset=offset) if bus.shadow else []
                total = bus.shadow.stats()["sessions"] if bus.shadow else 0
                total_rows = int(getattr(bus.syncer, "_sweep_total_rows", 0) or 0) if bus.syncer else total
                self._send_json(
                    {
                        "ok": True,
                        "data": {
                            "sessions": sessions,
                            "count": len(sessions),
                            "total": total,
                            "total_rows": max(total, total_rows),
                            "source": "shadow",
                        },
                    }
                )
                return

            if path in ("/api/shadow/messages", "/v1/shadow/messages"):
                chat = (qs.get("chat", [""])[0] or qs.get("target", [""])[0] or "").strip()
                limit = int(qs.get("limit", ["35"])[0])
                msgs = bus.shadow.get_messages(chat, limit=limit) if (bus.shadow and chat) else []
                state = bus.shadow.get_session_state(chat) if (bus.shadow and chat) else None
                self._send_json(
                    {
                        "ok": True,
                        "data": {
                            "chat": chat,
                            "messages": msgs,
                            "dirty": bool(state["dirty"]) if state else True,
                            "last_synced_at": state["last_synced_at"] if state else 0.0,
                            "source": "shadow",
                        },
                    }
                )
                return

            if path in ("/api/shadow/search", "/v1/shadow/search"):
                q = (qs.get("q", [""])[0] or "").strip()
                chat = (qs.get("chat", [""])[0] or "").strip() or None
                limit = int(qs.get("limit", ["30"])[0])
                hits = bus.shadow.search_messages(q, chat=chat, limit=limit) if (bus.shadow and q) else []
                self._send_json({"ok": True, "data": {"query": q, "chat": chat, "results": hits, "count": len(hits)}})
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
                self.close_connection = True
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                last_id_raw = (self.headers.get("Last-Event-ID") or qs.get("last_event_id", [""])[0] or "").strip()
                last_seq = int(last_id_raw) if last_id_raw.isdigit() else 0
                sub = bus.events.subscribe()
                try:
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    sent_seq = last_seq
                    if last_seq > 0:
                        for missed in bus.events.since(last_seq):
                            ev_seq = int(missed.get("seq", 0))
                            data = json.dumps(missed, ensure_ascii=False).encode("utf-8")
                            frame = f"id: {ev_seq}\nevent: message\ndata: ".encode("utf-8") + data + b"\n\n"
                            self.wfile.write(frame)
                            if ev_seq > sent_seq:
                                sent_seq = ev_seq
                        self.wfile.flush()
                    while True:
                        try:
                            ev = sub.get(timeout=15.0)
                            ev_seq = int(ev.get("seq", 0))
                            if ev_seq and ev_seq <= sent_seq:
                                continue
                            data = json.dumps(ev, ensure_ascii=False).encode("utf-8")
                            prefix = f"id: {ev_seq}\n" if ev_seq else ""
                            self.wfile.write(f"{prefix}event: message\ndata: ".encode("utf-8") + data + b"\n\n")
                            self.wfile.flush()
                            if ev_seq > sent_seq:
                                sent_seq = ev_seq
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
                cache_key = (qs.get("key", [""])[0] or "").strip()
                force_fresh = (qs.get("fresh", ["0"])[0] or "0").strip() == "1"
                png = None
                if cache_key and not (force_fresh and w > 0 and h > 0):
                    now = time.time()
                    with _MEDIA_CACHE_LOCK:
                        hit = _MEDIA_CACHE.get(cache_key)
                        if hit and (now - hit[0] < _MEDIA_CACHE_TTL):
                            png = hit[1]
                    if png is None and bus.shadow:
                        disk_hit = bus.shadow.get_asset(cache_key)
                        if disk_hit:
                            png = disk_hit[0]
                            with _MEDIA_CACHE_LOCK:
                                if len(_MEDIA_CACHE) >= _MEDIA_CACHE_MAX:
                                    oldest = min(_MEDIA_CACHE.items(), key=lambda kv: kv[1][0])[0]
                                    _MEDIA_CACHE.pop(oldest, None)
                                _MEDIA_CACHE[cache_key] = (now, png)
                if png is None and w > 0 and h > 0:
                    ui_lock = getattr(bus.adapter, "_ui_lock", None)
                    if ui_lock is not None:
                        with ui_lock:
                            png = bus.adapter.capture_media_thumbnail(x, y, w, h)
                    else:
                        png = bus.adapter.capture_media_thumbnail(x, y, w, h)
                    if png and cache_key:
                        with _MEDIA_CACHE_LOCK:
                            if len(_MEDIA_CACHE) >= _MEDIA_CACHE_MAX:
                                oldest = min(_MEDIA_CACHE.items(), key=lambda kv: kv[1][0])[0]
                                _MEDIA_CACHE.pop(oldest, None)
                            _MEDIA_CACHE[cache_key] = (time.time(), png)
                        if bus.shadow:
                            bus.shadow.put_asset(cache_key, png)
                if not png:
                    status_code = HTTPStatus.NOT_FOUND if (cache_key and (w <= 0 or h <= 0)) else HTTPStatus.FORBIDDEN
                    self.send_error(status_code, "Asset not cached yet" if status_code == HTTPStatus.NOT_FOUND else "Screen recording permission required or unsupported")
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png)))
                self.send_header("Cache-Control", "private, max-age=120" if cache_key else "no-store")
                self.end_headers()
                self.wfile.write(png)
                return

            self._send_json({"ok": False, "error": {"code": "NOT_FOUND", "message": path}}, status=404)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            if not self._guard_request(is_write=True, path=path, qs=qs):
                return

            # Silently sync unique speaker avatars AND inline image/sticker/video previews for current chat
            if path == "/api/messages/sync_avatars":
                try:
                    payload = self._read_json()
                except Exception as exc:
                    self._send_json({"ok": False, "error": {"code": "INVALID_JSON", "message": str(exc)}}, status=400)
                    return
                limit = min(80, max(10, int(payload.get("limit", 40))))
                chat_name = str(payload.get("chat", "") or "")
                force_media = bool(payload.get("force_media", False))
                now = time.time()
                media_prefix = f"mthumb:{chat_name}:"
                with _MEDIA_CACHE_LOCK:
                    cached_key_set = {
                        k[4:]
                        for k, (ts, _) in _MEDIA_CACHE.items()
                        if k.startswith("msg:") and (now - ts < _MEDIA_CACHE_TTL)
                    }
                    cached_media_set = set()
                    if chat_name and not force_media:
                        for k, (ts, _) in _MEDIA_CACHE.items():
                            if k.startswith(media_prefix) and (now - ts < _MEDIA_CACHE_TTL):
                                try:
                                    cached_media_set.add(int(k[len(media_prefix):]))
                                except ValueError:
                                    pass
                if bus.shadow:
                    for k in bus.shadow.list_asset_keys("msg:"):
                        cached_key_set.add(k[4:])
                    if chat_name and not force_media:
                        for k in bus.shadow.list_asset_keys(media_prefix):
                            try:
                                cached_media_set.add(int(k[len(media_prefix):]))
                            except ValueError:
                                pass
                cached_keys = list(cached_key_set)
                cached_media_indices = list(cached_media_set)
                try:
                    # Do NOT hold bus._exec_lock: adapter._ui_lock serializes AX safely and yields immediately to foreground requests
                    assets = bus.adapter.capture_message_assets(
                        limit=limit,
                        skip_avatar_keys=cached_keys,
                        skip_media_indices=cached_media_indices,
                    )
                    av_map = assets.get("avatars") or {}
                    med_map = assets.get("media") or {}
                    own_map = assets.get("ownership") or {}
                    ts_now = time.time()
                    with _MEDIA_CACHE_LOCK:
                        for key, png in av_map.items():
                            if len(_MEDIA_CACHE) >= _MEDIA_CACHE_MAX:
                                oldest = min(_MEDIA_CACHE.items(), key=lambda kv: kv[1][0])[0]
                                _MEDIA_CACHE.pop(oldest, None)
                            _MEDIA_CACHE[f"msg:{key}"] = (ts_now, png)
                        for midx, png in med_map.items():
                            if len(_MEDIA_CACHE) >= _MEDIA_CACHE_MAX:
                                oldest = min(_MEDIA_CACHE.items(), key=lambda kv: kv[1][0])[0]
                                _MEDIA_CACHE.pop(oldest, None)
                            _MEDIA_CACHE[f"mthumb:{chat_name}:{midx}"] = (ts_now, png)
                    ownership_updated = 0
                    if bus.shadow:
                        for key, png in av_map.items():
                            bus.shadow.put_asset(f"msg:{key}", png)
                        for midx, png in med_map.items():
                            bus.shadow.put_asset(f"mthumb:{chat_name}:{midx}", png)
                        if chat_name and own_map:
                            ownership_updated = bus.shadow.apply_verified_ownership(chat_name, own_map)
                            if ownership_updated > 0 and getattr(bus, "events", None):
                                bus.events.publish({"type": "chat_synced", "chat": chat_name})
                    self._send_json(
                        {
                            "ok": True,
                            "data": {
                                "synced": len(av_map),
                                "keys": list(av_map.keys()),
                                "media_synced": len(med_map),
                                "media_indices": sorted(med_map.keys()),
                                "ownership_updated": ownership_updated,
                            },
                        }
                    )
                except Exception as exc:
                    self._send_json({"ok": False, "error": {"code": "AVATAR_SYNC_FAILED", "message": str(exc)}}, status=500)
                return

            # Silently sync real WeCom avatars for a paginated slice of sessions into cache
            if path == "/api/sessions/sync_avatars":
                try:
                    payload = self._read_json()
                except Exception as exc:
                    self._send_json({"ok": False, "error": {"code": "INVALID_JSON", "message": str(exc)}}, status=400)
                    return
                offset = max(0, int(payload.get("offset", 0)))
                limit = min(80, max(1, int(payload.get("limit", 40))))
                now = time.time()
                with _MEDIA_CACHE_LOCK:
                    cached_name_set = {
                        k[5:]
                        for k, (ts, _) in _MEDIA_CACHE.items()
                        if k.startswith("sess:") and (now - ts < _MEDIA_CACHE_TTL)
                    }
                if bus.shadow:
                    for k in bus.shadow.list_asset_keys("sess:"):
                        cached_name_set.add(k[5:])
                cached_names = list(cached_name_set)
                try:
                    # Do NOT hold bus._exec_lock: adapter._ui_lock yields immediately when user clicks/switches chat
                    captured = bus.adapter.capture_session_avatars(
                        offset=offset, limit=limit, skip_names=cached_names
                    )
                    ts_now = time.time()
                    with _MEDIA_CACHE_LOCK:
                        for nm, png in captured.items():
                            if len(_MEDIA_CACHE) >= _MEDIA_CACHE_MAX:
                                oldest = min(_MEDIA_CACHE.items(), key=lambda kv: kv[1][0])[0]
                                _MEDIA_CACHE.pop(oldest, None)
                            _MEDIA_CACHE[f"sess:{nm}"] = (ts_now, png)
                    if bus.shadow:
                        for nm, png in captured.items():
                            bus.shadow.put_asset(f"sess:{nm}", png)
                    self._send_json(
                        {"ok": True, "data": {"synced": len(captured), "names": list(captured.keys())}}
                    )
                except Exception as exc:
                    self._send_json({"ok": False, "error": {"code": "AVATAR_SYNC_FAILED", "message": str(exc)}}, status=500)
                return

            # Extract real full-res image / MP4 video / file from a WeCom message for inline Web UI playback
            if path == "/api/media/extract":
                try:
                    payload = self._read_json()
                except Exception as exc:
                    self._send_json({"ok": False, "error": {"code": "INVALID_JSON", "message": str(exc)}}, status=400)
                    return
                msg_index = payload.get("msg_index")
                if msg_index is None:
                    self._send_json({"ok": False, "error": {"code": "INVALID_PARAMS", "message": "msg_index is required"}}, status=400)
                    return
                chat_key = str(payload.get("chat", "") or "")
                force = bool(payload.get("force", False))
                ckey = f"{chat_key}::{int(msg_index)}"
                if not force:
                    with _MEDIA_CACHE_LOCK:
                        cached = _EXTRACTED_MEDIA_CACHE.get(ckey)
                    if cached and (not cached.get("stored_name") or (UPLOAD_DIR / cached["stored_name"]).is_file()):
                        self._send_json({"ok": True, "data": cached})
                        return
                try:
                    with bus._exec_lock:
                        if chat_key and bus.adapter.get_current_chat() != chat_key:
                            bus.adapter.switch_chat(chat_key)
                        info = bus.adapter.extract_message_media(int(msg_index), str(UPLOAD_DIR))
                    res_data = dict(info)
                    if info.get("stored_name"):
                        res_data["url"] = f"/api/uploads/{info['stored_name']}"
                    with _MEDIA_CACHE_LOCK:
                        if len(_EXTRACTED_MEDIA_CACHE) > 200:
                            _EXTRACTED_MEDIA_CACHE.clear()
                        _EXTRACTED_MEDIA_CACHE[ckey] = res_data
                    self._send_json({"ok": True, "data": res_data})
                except Exception as exc:
                    self._send_json({"ok": False, "error": {"code": "MEDIA_EXTRACT_FAILED", "message": str(exc)}}, status=500)
                return

            # Request macOS Screen Recording permission (for 1:1 WeCom avatars & inline media)
            if path == "/api/permissions/screen_capture":
                enabled = False
                opened = False
                if sys.platform == "darwin":
                    try:
                        from ..adapters.wecom_mac import ax as _ax
                        enabled = _ax.has_screen_capture_permission()
                        if not enabled:
                            enabled = _ax.request_screen_capture_permission()
                            subprocess.Popen(
                                ["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                            )
                            opened = True
                    except Exception:
                        pass
                self._send_json(
                    {
                        "ok": True,
                        "data": {
                            "screen_capture_enabled": enabled,
                            "opened_settings": opened,
                        },
                    }
                )
                return

            # Raw binary upload for drag-and-drop / file picker media preview & send
            if path == "/api/upload":
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length <= 0 or length > 50 * 1024 * 1024:
                    self._send_json({"ok": False, "error": {"code": "INVALID_PARAMS", "message": "File size must be 1B..50MB"}}, status=400)
                    return
                orig_name = unquote(self.headers.get("X-Filename", "upload.bin"))
                safe_base = Path(orig_name).name or "upload.bin"
                stored_name = f"{uuid.uuid4().hex[:8]}_{safe_base}"
                dest = UPLOAD_DIR / stored_name
                dest.write_bytes(self.rfile.read(length))
                mime = mimetypes.guess_type(safe_base)[0] or "application/octet-stream"
                kind = "image" if mime.startswith("image/") else ("video" if mime.startswith("video/") else ("audio" if mime.startswith("audio/") else "file"))
                self._send_json(
                    {
                        "ok": True,
                        "data": {
                            "name": safe_base,
                            "path": str(dest),
                            "url": f"/api/uploads/{stored_name}",
                            "mime": mime,
                            "kind": kind,
                            "size": length,
                        },
                    }
                )
                return

            try:
                payload = self._read_json()
            except Exception as exc:
                self._send_json({"ok": False, "error": {"code": "INVALID_JSON", "message": str(exc)}}, status=400)
                return

            if path in ("/api/ai/config", "/v1/ai/config"):
                try:
                    saved = save_ai_config(payload)
                    disc = discover_local_harnesses(ai_config=saved)
                    self._send_json(
                        {
                            "ok": True,
                            "data": {
                                "config": public_ai_config(saved),
                                **disc,
                            },
                        }
                    )
                except Exception as exc:
                    self._send_json({"ok": False, "error": {"code": "AI_CONFIG_ERROR", "message": str(exc)}}, status=400)
                return

            if path in ("/api/ai/harnesses/install", "/v1/ai/harnesses/install"):
                harness_id = str(payload.get("harness_id") or payload.get("id") or "").strip()
                try:
                    job = start_harness_install(harness_id)
                    self._send_json({"ok": True, "data": job})
                except ValueError as exc:
                    self._send_json({"ok": False, "error": {"code": "INVALID_HARNESS", "message": str(exc)}}, status=400)
                except Exception as exc:
                    self._send_json({"ok": False, "error": {"code": "INSTALL_ERROR", "message": str(exc)}}, status=500)
                return

            if path in ("/api/ai/models", "/v1/ai/models"):
                try:
                    data = fetch_openai_models(
                        base_url=str(payload.get("base_url") or ""),
                        api_key=str(payload.get("api_key") or ""),
                        custom_headers=payload.get("custom_headers"),
                        provider_preset=str(payload.get("provider_preset") or ""),
                    )
                    self._send_json({"ok": True, "data": data})
                except Exception as exc:
                    self._send_json({"ok": False, "error": {"code": "MODELS_FETCH_ERROR", "message": str(exc)}}, status=502)
                return

            if path in ("/api/ai/test", "/v1/ai/test"):
                try:
                    data = test_ai_connection(
                        engine=payload.get("engine"),
                        model=payload.get("model"),
                        custom_command=payload.get("custom_command"),
                        llm_override=payload.get("llm") if isinstance(payload.get("llm"), dict) else None,
                    )
                    self._send_json({"ok": True, "data": data})
                except Exception as exc:
                    self._send_json({"ok": False, "error": {"code": "AI_TEST_ERROR", "message": str(exc)}}, status=500)
                return

            # AI Copilot endpoint — Local-Harness-First (Claude Code / Codex / Copilot / Gemini / Ollama / Custom / API / Builtin)
            if path in ("/api/ai/run", "/v1/ai/run"):
                mode = str(payload.get("mode", "summarize")).strip() or "summarize"
                chat = str(payload.get("chat", "") or "")
                messages = list(payload.get("messages") or [])
                prompt = str(payload.get("prompt", "") or "")
                engine = payload.get("engine")
                model = payload.get("model")
                tone = payload.get("tone")
                language = payload.get("language")
                persona = payload.get("persona")
                file_path = str(payload.get("file_path") or "").strip() or None
                if file_path is not None:
                    fp_resolved = Path(file_path).expanduser().resolve()
                    allowed_roots = (Path.home().resolve(), Path(tempfile.gettempdir()).resolve())
                    if not any(fp_resolved == r or r in fp_resolved.parents for r in allowed_roots):
                        self._send_json(
                            {"ok": False, "error": {"code": "FORBIDDEN_PATH", "message": "僅允許分析使用者家目錄或暫存目錄內的檔案"}},
                            status=403,
                        )
                        return
                    file_path = str(fp_resolved)
                llm_override = payload.get("llm") if isinstance(payload.get("llm"), dict) else None
                # In MockAdapter unit/CI tests without an explicit engine or API URL, stay deterministic on builtin
                if engine is None and not (llm_override and str(llm_override.get("base_url") or "").strip()) and bus.adapter.adapter_id == "mock":
                    engine = "builtin"
                target_message = payload.get("target_message") if isinstance(payload.get("target_message"), dict) else None
                unread_chats = payload.get("unread_chats") if isinstance(payload.get("unread_chats"), list) else None
                history = payload.get("history") if isinstance(payload.get("history"), list) else None
                msg_index = payload.get("msg_index")

                # Auto-resolve local media/file/voice for chat-bubble AI actions (zero-mouse cache first!)
                if not file_path and mode in ("analyze_file", "analyze_video", "transcribe_video", "analyze_image"):
                    if mode == "analyze_file":
                        fname_q = str(
                            payload.get("filename")
                            or ((target_message or {}).get("card") or {}).get("title")
                            or (((target_message or {}).get("quote") or {}).get("card") or {}).get("title")
                            or ""
                        ).strip()
                        if fname_q and hasattr(bus.adapter, "find_cached_media"):
                            try:
                                hits = bus.adapter.find_cached_media(filename=fname_q, limit=3)
                                if hits and hits[0].get("path"):
                                    file_path = str(hits[0]["path"])
                            except Exception:
                                pass
                    elif msg_index is not None:
                        kind_hint = "video" if mode in ("analyze_video", "transcribe_video") else "image"
                        ext_resp = bus.execute(
                            "message.media.extract",
                            {
                                "target": chat or None,
                                "msg_index": int(msg_index),
                                "kind_hint": kind_hint,
                                "expected_content": str((target_message or {}).get("content") or "") or None,
                                "restore_chat": True,
                            },
                            source="web_ai",
                        )
                        if ext_resp.get("ok") and isinstance(ext_resp.get("data"), dict):
                            p_cand = str(ext_resp["data"].get("path") or "").strip()
                            if p_cand and Path(p_cand).is_file():
                                file_path = p_cand
                    if not file_path:
                        self._send_json(
                            {
                                "ok": False,
                                "error": {
                                    "code": "MEDIA_NOT_CACHED",
                                    "message": "尚未在本機快取找到該媒體檔案（請先在企業微信點擊載入或下載一次，即可零滑鼠 AI 分析）",
                                },
                            },
                            status=404,
                        )
                        return

                if mode == "analyze_voice" and target_message is not None:
                    has_tx = bool(str(target_message.get("_transcript") or "").strip())
                    if not has_tx and msg_index is not None:
                        tx_resp = bus.execute(
                            "message.voice.transcribe",
                            {"target": chat or None, "msg_index": int(msg_index), "prefer_offline": True},
                            source="web_ai",
                        )
                        if tx_resp.get("ok") and isinstance(tx_resp.get("data"), dict):
                            tx_text = str(tx_resp["data"].get("text") or "").strip()
                            if tx_text:
                                target_message = {**target_message, "_transcript": tx_text}

                # Zero-UI server-side context enrichment (Shadow FTS5 cross-chat recall & local cached media)
                shadow_hits = None
                if mode in ("ask", "cross_chat_qa") and prompt and payload.get("include_shadow_search", True) and bus.shadow is not None:
                    try:
                        q_clean = prompt.strip()[:48]
                        if len(q_clean) >= 2:
                            shadow_hits = bus.shadow.search_messages(q_clean, limit=25 if mode == "cross_chat_qa" else 10)
                    except Exception:
                        shadow_hits = None

                cached_media = None
                want_media = bool(payload.get("include_cached_media", False)) or any(
                    k in prompt for k in ("影片", "视频", "檔案", "文件", "圖片", "图片", "語音", "语音", "media", "video")
                )
                if mode == "ask" and want_media and hasattr(bus.adapter, "find_cached_media"):
                    try:
                        cached_media = bus.adapter.find_cached_media(limit=8)
                    except Exception:
                        cached_media = None

                if mode == "unread_brief" and unread_chats is None:
                    dig_resp = bus.execute(
                        "session.digest",
                        {"max_chats": 8, "messages_per_chat": 6, "include_muted": False, "restore_chat": True},
                        source="web_ai",
                    )
                    if dig_resp.get("ok") and isinstance(dig_resp.get("data"), dict):
                        unread_chats = dig_resp["data"].get("chats") or []

                daily_chats = None
                if mode == "daily_report" and bus.shadow is not None:
                    try:
                        top_sess = bus.shadow.list_sessions(limit=15, offset=0)
                        daily_chats = []
                        for s in top_sess:
                            cname = str(s.get("name") or "").strip()
                            if not cname:
                                continue
                            cmsgs = bus.shadow.get_messages(cname, limit=10)
                            if cmsgs:
                                daily_chats.append({"chat": cname, "messages": cmsgs})
                    except Exception:
                        daily_chats = []

                try:
                    data = execute_web_ai(
                        mode=mode,
                        chat=chat,
                        messages=messages,
                        prompt=prompt,
                        engine=str(engine) if engine is not None else None,
                        model=str(model) if model is not None else None,
                        tone=str(tone) if tone is not None else None,
                        language=str(language) if language is not None else None,
                        persona=str(persona) if persona is not None else None,
                        llm_override=llm_override,
                        target_message=target_message,
                        unread_chats=unread_chats,
                        shadow_hits=shadow_hits,
                        cached_media=cached_media,
                        file_path=file_path,
                        daily_chats=daily_chats,
                        history=history,
                    )
                    self._send_json({"ok": True, "data": data})
                except Exception as exc:
                    self._send_json({"ok": False, "error": {"code": "AI_RUN_ERROR", "message": str(exc)}}, status=502)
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
                "/api/sessions/pin": "session.pin",
                "/v1/sessions/pin": "session.pin",
                "/api/sessions/mute": "session.mute",
                "/v1/sessions/mute": "session.mute",
                "/api/sessions/mark_read": "session.mark_read",
                "/v1/sessions/mark_read": "session.mark_read",
                "/api/sessions/digest": "session.digest",
                "/v1/sessions/digest": "session.digest",
                "/api/messages/send": "message.send",
                "/v1/messages/send": "message.send",
                "/api/messages/send_at": "message.send_at",
                "/v1/messages/send_at": "message.send_at",
                "/api/messages/send_image": "message.send_image",
                "/v1/messages/send_image": "message.send_image",
                "/api/messages/send_files": "message.send_files",
                "/v1/messages/send_files": "message.send_files",
                "/api/messages/draft": "message.draft.set",
                "/v1/messages/draft": "message.draft.set",
                "/api/messages/quote": "message.quote_reply",
                "/v1/messages/quote": "message.quote_reply",
                "/api/messages/forward": "message.forward",
                "/v1/messages/forward": "message.forward",
                "/api/messages/recall": "message.recall",
                "/v1/messages/recall": "message.recall",
                "/api/messages/copy": "message.copy_text",
                "/v1/messages/copy": "message.copy_text",
                "/api/messages/transcribe": "message.voice.transcribe",
                "/v1/messages/transcribe": "message.voice.transcribe",
                "/api/messages/transcribe_batch": "message.voice.transcribe_batch",
                "/v1/messages/transcribe_batch": "message.voice.transcribe_batch",
                "/api/messages/load_more": "message.history.load_more",
                "/v1/messages/load_more": "message.history.load_more",
                "/api/messages/list_since": "message.list_since",
                "/v1/messages/list_since": "message.list_since",
                "/api/messages/filter": "message.filter",
                "/v1/messages/filter": "message.filter",
                "/api/messages/export": "message.export",
                "/v1/messages/export": "message.export",
                "/api/media/open": "message.media.open",
                "/v1/media/open": "message.media.open",
                "/v1/media/extract": "message.media.extract",
                "/api/media/extract_batch": "message.media.extract_batch",
                "/v1/media/extract_batch": "message.media.extract_batch",
                "/api/events/poll": "event.poll",
                "/v1/events/poll": "event.poll",
                "/api/listeners/add": "listener.add",
                "/v1/listeners/add": "listener.add",
                "/api/listeners/remove": "listener.remove",
                "/v1/listeners/remove": "listener.remove",
                "/api/listeners/mode": "listener.mode.set",
                "/v1/listeners/mode": "listener.mode.set",
                "/api/listeners/start": "listener.start",
                "/v1/listeners/start": "listener.start",
                "/api/listeners/stop": "listener.stop",
                "/v1/listeners/stop": "listener.stop",
            }
            if path in route_map:
                action_name = route_map[path]
                # When loading older history, row indices shift by +20 -> purge RAM mthumb cache for this chat!
                if action_name == "message.history.load_more":
                    chat_t = str(payload.get("target") or "")
                    if not chat_t:
                        try:
                            chat_t = bus.adapter.get_current_chat()
                        except Exception:
                            chat_t = ""
                    if chat_t:
                        m_pref = f"mthumb:{chat_t}:"
                        with _MEDIA_CACHE_LOCK:
                            for k in [k for k in _MEDIA_CACHE if k.startswith(m_pref)]:
                                _MEDIA_CACHE.pop(k, None)
                self._respond_action(action_name, payload)
                return

            self._send_json({"ok": False, "error": {"code": "NOT_FOUND", "message": path}}, status=404)

    return Handler


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    # Default socketserver.TCPServer.request_queue_size is 5, which overflows macOS's accept
    # backlog under concurrent bursts (sending TCP RST / Errno 54). Use 128 to match somaxconn.
    request_queue_size = 128

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


def create_http_server(
    bus: CommandBus,
    host: str = "127.0.0.1",
    port: int = 8765,
    enable_web_ui: bool = True,
    auth_token: Optional[str] = None,
) -> ThreadingHTTPServer:
    return ReusableThreadingHTTPServer(
        (host, port),
        make_handler(bus, enable_web_ui=enable_web_ui, auth_token=auth_token),
    )
