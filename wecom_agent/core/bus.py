"""Single-writer CommandBus + EventBus that serializes Web, App, CLI, and Agent calls."""

from __future__ import annotations

import queue
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Callable, Deque, Dict, List, Optional

from .adapter import BaseIMAdapter
from .models import IMAdapterError, ListenerEvent
from .policy import PolicyEngine


class EventBus:
    """In-memory ring buffer + live subscriber queues (for SSE / WebSocket / hooks)."""

    def __init__(self, max_history: int = 100) -> None:
        self._history: Deque[Dict[str, Any]] = deque(maxlen=max_history)
        self._subscribers: List[queue.Queue] = []
        self._lock = threading.Lock()

    def publish(self, event: ListenerEvent) -> Dict[str, Any]:
        payload = asdict(event)
        with self._lock:
            self._history.appendleft(payload)
            dead: List[queue.Queue] = []
            for q in self._subscribers:
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._subscribers.remove(q)
        return payload

    def recent(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._history)[:limit]

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=100)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)


class CommandBus:
    """Unified serialized dispatcher over any BaseIMAdapter.

    All transports (REST, MCP, CLI, SDK) invoke `bus.execute(action_id, params)` so that:
    1. Only one caller touches the underlying desktop UI at a time.
    2. Policy guardrails and audit telemetry are enforced uniformly.
    3. Responses follow a single standard ActionResponse envelope.
    """

    def __init__(
        self,
        adapter: BaseIMAdapter,
        policy: Optional[PolicyEngine] = None,
        event_bus: Optional[EventBus] = None,
    ) -> None:
        self.adapter = adapter
        self.policy = policy or PolicyEngine()
        self.events = event_bus or EventBus()
        self._exec_lock = threading.RLock()
        self._audit: Deque[Dict[str, Any]] = deque(maxlen=120)
        self._audit_lock = threading.Lock()

    def audit_log(self, limit: int = 60) -> List[Dict[str, Any]]:
        with self._audit_lock:
            return list(self._audit)[:limit]

    def _record_audit(
        self,
        request_id: str,
        action_id: str,
        source: str,
        ok: bool,
        elapsed_ms: float,
        summary: str,
    ) -> None:
        with self._audit_lock:
            self._audit.appendleft(
                {
                    "request_id": request_id,
                    "time": datetime.now(timezone.utc).astimezone().strftime("%H:%M:%S"),
                    "action": action_id,
                    "source": source,
                    "ok": ok,
                    "elapsed_ms": round(elapsed_ms, 1),
                    "summary": summary,
                }
            )

    def execute(
        self,
        action_id: str,
        params: Optional[Dict[str, Any]] = None,
        source: str = "sdk",
    ) -> Dict[str, Any]:
        req_id = f"req_{uuid.uuid4().hex[:10]}"
        raw_params = dict(params or {})
        t0 = time.perf_counter()

        try:
            with self._exec_lock:
                resolved_target = None
                if action_id == "message.send" and not raw_params.get("target"):
                    try:
                        resolved_target = self.adapter.get_current_chat()
                    except Exception:
                        resolved_target = None

                checked = self.policy.check(action_id, raw_params, resolved_target=resolved_target)
                data, summary = self._dispatch(action_id, checked)

            elapsed = (time.perf_counter() - t0) * 1000
            self._record_audit(req_id, action_id, source, True, elapsed, summary)
            return {
                "ok": True,
                "action": action_id,
                "adapter": self.adapter.adapter_id,
                "request_id": req_id,
                "elapsed_ms": round(elapsed, 1),
                "data": data,
                "error": None,
            }
        except IMAdapterError as exc:
            elapsed = (time.perf_counter() - t0) * 1000
            self._record_audit(req_id, action_id, source, False, elapsed, f"{exc.code}: {exc}")
            return {
                "ok": False,
                "action": action_id,
                "adapter": self.adapter.adapter_id,
                "request_id": req_id,
                "elapsed_ms": round(elapsed, 1),
                "data": None,
                "error": {
                    "code": exc.code,
                    "message": str(exc),
                    "remediation": exc.remediation,
                },
            }
        except Exception as exc:
            elapsed = (time.perf_counter() - t0) * 1000
            self._record_audit(req_id, action_id, source, False, elapsed, str(exc))
            return {
                "ok": False,
                "action": action_id,
                "adapter": self.adapter.adapter_id,
                "request_id": req_id,
                "elapsed_ms": round(elapsed, 1),
                "data": None,
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": str(exc),
                    "remediation": "",
                },
            }

    def _dispatch(self, action_id: str, p: Dict[str, Any]) -> tuple[Any, str]:
        if action_id == "system.status":
            st = self.adapter.status()
            return asdict(st), f"connected={st.connected} chat={st.current_chat!r}"

        if action_id == "system.capabilities":
            cap = self.adapter.capabilities()
            return asdict(cap), f"{len(cap.capabilities)} actions"

        if action_id == "session.current":
            cur = self.adapter.get_current_chat()
            return {"chat_name": cur}, f"chat={cur!r}"

        if action_id == "session.list":
            limit = int(p.get("limit", 30))
            offset = int(p.get("offset", 0))
            items = [asdict(s) for s in self.adapter.list_sessions(limit=limit, offset=offset)]
            return items, f"{len(items)} sessions"

        if action_id == "session.switch":
            target = str(p.get("target", "")).strip()
            if not target:
                raise IMAdapterError("target is required", code="INVALID_PARAMS")
            exact = bool(p.get("exact", False))
            row_index = int(p["row_index"]) if p.get("row_index") is not None else None
            include_messages = bool(p.get("include_messages", False))
            limit = int(p.get("limit", 30))
            ok = self.adapter.switch_chat(target=target, exact=exact, row_index=row_index)
            cur = self.adapter.get_current_chat()
            msgs = (
                [asdict(m) for m in self.adapter.get_messages(limit=limit)]
                if (ok and include_messages)
                else []
            )
            return (
                {"switched": ok, "current_chat": cur, "messages": msgs},
                f"switched={ok} current={cur!r}",
            )

        if action_id == "message.list":
            target = p.get("target") or None
            limit = int(p.get("limit", 30))
            msgs = [asdict(m) for m in self.adapter.get_messages(target=target, limit=limit)]
            cur = self.adapter.get_current_chat()
            return {"chat": cur, "messages": msgs}, f"{len(msgs)} msgs from {cur!r}"

        if action_id == "message.draft.get":
            target = p.get("target") or None
            draft = self.adapter.get_draft(target=target)
            return {"draft": draft}, f"len={len(draft)}"

        if action_id == "message.draft.set":
            content = str(p.get("content", ""))
            target = p.get("target") or None
            ok = self.adapter.set_draft(content=content, target=target)
            return {"ok": ok, "draft": content}, f"draft len={len(content)}"

        if action_id == "message.send":
            content = str(p.get("content", ""))
            if not content:
                raise IMAdapterError("content is required", code="INVALID_PARAMS")
            target = p.get("target") or None
            dry_run = bool(p.get("dry_run", False))
            res = self.adapter.send_message(content=content, target=target, dry_run=dry_run)
            return asdict(res), f"{'DRY_RUN' if dry_run else 'SENT'} -> {res.target!r}"

        if action_id == "group.members.list":
            target = p.get("target") or None
            limit = int(p.get("limit", 100))
            members = [asdict(m) for m in self.adapter.list_group_members(target=target, limit=limit)]
            return {"chat": self.adapter.get_current_chat(), "members": members}, f"{len(members)} members"

        if action_id == "listener.list":
            st = self.adapter.status()
            return {"listening": st.listening, "listeners": st.listeners}, f"listening={st.listening} count={len(st.listeners)}"

        if action_id == "listener.add":
            target = str(p.get("target", "")).strip()
            if not target:
                raise IMAdapterError("target is required", code="INVALID_PARAMS")
            self.adapter.add_listener(target, self.events.publish)
            return {"listeners": self.adapter.list_listeners()}, f"added {target!r}"

        if action_id == "listener.remove":
            target = str(p.get("target", "")).strip()
            self.adapter.remove_listener(target)
            return {"listeners": self.adapter.list_listeners()}, f"removed {target!r}"

        if action_id == "listener.start":
            interval = float(p.get("interval", 1.5))
            self.adapter.start_listening(interval=interval)
            return {"listening": True, "interval": interval}, f"started ({interval}s)"

        if action_id == "listener.stop":
            self.adapter.stop_listening()
            return {"listening": False}, "stopped"

        raise IMAdapterError(f"Unknown action: {action_id}", code="UNKNOWN_ACTION")
