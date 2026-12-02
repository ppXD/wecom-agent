"""Single-writer CommandBus + EventBus dispatching all 38 generic IM actions."""

from __future__ import annotations

import queue
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional

from .adapter import BaseIMAdapter
from .models import IMAdapterError, ListenerEvent
from .policy import PolicyEngine


class EventBus:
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
        self._audit: Deque[Dict[str, Any]] = deque(maxlen=150)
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
                if action_id.startswith("message.") and not raw_params.get("target") and not raw_params.get("targets"):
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
                "error": {"code": exc.code, "message": str(exc), "remediation": exc.remediation},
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
                "error": {"code": "INTERNAL_ERROR", "message": str(exc), "remediation": ""},
            }

    def _dispatch(self, action_id: str, p: Dict[str, Any]) -> tuple[Any, str]:
        # --- 1. System ---
        if action_id == "system.status":
            st = self.adapter.status()
            return asdict(st), f"connected={st.connected} chat={st.current_chat!r}"
        if action_id == "system.capabilities":
            cap = self.adapter.capabilities()
            return asdict(cap), f"{len(cap.capabilities)} actions"
        if action_id == "system.window.activate":
            ok = self.adapter.activate_window()
            return {"ok": ok}, f"activated={ok}"
        if action_id == "system.window.minimize":
            ok = self.adapter.minimize_window()
            return {"ok": ok}, f"minimized={ok}"
        if action_id == "system.nav.switch":
            tab = p.get("tab")
            if tab is None:
                raise IMAdapterError("tab is required", code="INVALID_PARAMS")
            ok = self.adapter.switch_nav_tab(tab)
            return {"ok": ok, "tab": tab}, f"nav={tab!r} ok={ok}"

        # --- 2. Sessions ---
        if action_id == "session.current":
            cur = self.adapter.get_current_chat()
            return {"chat_name": cur}, f"chat={cur!r}"
        if action_id == "session.list":
            limit, offset = int(p.get("limit", 30)), int(p.get("offset", 0))
            items = [asdict(s) for s in self.adapter.list_sessions(limit=limit, offset=offset)]
            return items, f"{len(items)} sessions"
        if action_id == "session.unread.list":
            limit = int(p.get("limit", 50))
            include_muted = bool(p.get("include_muted", True))
            items = [asdict(s) for s in self.adapter.list_unread_sessions(limit=limit, include_muted=include_muted)]
            return items, f"{len(items)} unread sessions"
        if action_id == "session.scroll":
            direction = str(p.get("direction", "down"))
            steps = int(p.get("steps", 5))
            ok = self.adapter.scroll_sessions(direction=direction, steps=steps)
            return {"ok": ok, "direction": direction, "steps": steps}, f"scroll {direction} x{steps}"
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
            msgs = [asdict(m) for m in self.adapter.get_messages(limit=limit)] if (ok and include_messages) else []
            return {"switched": ok, "current_chat": cur, "messages": msgs}, f"switched={ok} current={cur!r}"
        if action_id == "session.search":
            keyword = str(p.get("keyword", "")).strip()
            if not keyword:
                raise IMAdapterError("keyword is required", code="INVALID_PARAMS")
            auto_open = bool(p.get("auto_open", False))
            res = self.adapter.search_sessions(keyword=keyword, auto_open=auto_open)
            return {"keyword": keyword, "results": res}, f"{len(res)} results for {keyword!r}"
        if action_id == "session.search.clear":
            ok = self.adapter.clear_search()
            return {"ok": ok}, "search cleared"
        if action_id == "session.pin":
            target = str(p.get("target", "")).strip()
            pinned = bool(p.get("pinned", True))
            ok = self.adapter.pin_session(target=target, pinned=pinned)
            return {"ok": ok, "target": target, "pinned": pinned}, f"pin={pinned} {target!r}"
        if action_id == "session.mute":
            target = str(p.get("target", "")).strip()
            muted = bool(p.get("muted", True))
            ok = self.adapter.mute_session(target=target, muted=muted)
            return {"ok": ok, "target": target, "muted": muted}, f"mute={muted} {target!r}"
        if action_id == "session.mark_read":
            target = str(p.get("target", "")).strip()
            read = bool(p.get("read", True))
            ok = self.adapter.mark_session_read(target=target, read=read)
            return {"ok": ok, "target": target, "read": read}, f"read={read} {target!r}"

        # --- 3. Messages: Read & History ---
        if action_id == "message.list":
            target = p.get("target") or None
            limit = int(p.get("limit", 30))
            msgs = [asdict(m) for m in self.adapter.get_messages(target=target, limit=limit)]
            cur = self.adapter.get_current_chat()
            return {"chat": cur, "messages": msgs}, f"{len(msgs)} msgs from {cur!r}"
        if action_id == "message.history.load_more":
            pages = int(p.get("pages", 1))
            limit = int(p.get("limit", 60))
            msgs = [asdict(m) for m in self.adapter.load_more_history(pages=pages, limit=limit)]
            return {"chat": self.adapter.get_current_chat(), "messages": msgs}, f"loaded {len(msgs)} msgs ({pages}p)"
        if action_id == "message.scroll_bottom":
            ok = self.adapter.scroll_messages_bottom()
            return {"ok": ok}, "scrolled to bottom"
        if action_id == "message.copy_text":
            idx = int(p["msg_index"])
            text = self.adapter.copy_message_text(msg_index=idx)
            return {"msg_index": idx, "text": text}, f"copied {len(text)} chars"
        if action_id == "message.voice.transcribe":
            idx = int(p["msg_index"])
            text = self.adapter.transcribe_voice_message(msg_index=idx)
            return {"msg_index": idx, "text": text}, f"transcribed {len(text)} chars"
        if action_id == "message.media.open":
            idx = int(p["msg_index"])
            ok = self.adapter.open_message_media(msg_index=idx)
            return {"ok": ok, "msg_index": idx}, f"opened media row {idx}"

        # --- 4. Messages: Draft, Send & Rich Media ---
        if action_id == "message.draft.get":
            draft = self.adapter.get_draft(target=p.get("target") or None)
            return {"draft": draft}, f"len={len(draft)}"
        if action_id == "message.draft.set":
            content = str(p.get("content", ""))
            ok = self.adapter.set_draft(content=content, target=p.get("target") or None)
            return {"ok": ok, "draft": content}, f"draft len={len(content)}"
        if action_id == "message.send":
            content = str(p.get("content", ""))
            if not content:
                raise IMAdapterError("content is required", code="INVALID_PARAMS")
            res = self.adapter.send_message(content=content, target=p.get("target") or None, dry_run=bool(p.get("dry_run", False)))
            return asdict(res), f"{'DRY_RUN' if res.dry_run else 'SENT'} -> {res.target!r}"
        if action_id == "message.send_at":
            content = str(p.get("content", ""))
            at_members = list(p.get("at_members") or [])
            if not at_members:
                raise IMAdapterError("at_members is required", code="INVALID_PARAMS")
            res = self.adapter.send_at_message(content=content, at_members=at_members, target=p.get("target") or None, dry_run=bool(p.get("dry_run", False)))
            return asdict(res), f"AT {at_members} -> {res.target!r}"
        if action_id == "message.send_image":
            image_path = str(p.get("image_path", "")).strip()
            if not image_path:
                raise IMAdapterError("image_path is required", code="INVALID_PARAMS")
            res = self.adapter.send_image(image_path=image_path, target=p.get("target") or None, dry_run=bool(p.get("dry_run", False)))
            return asdict(res), f"{'DRY_RUN ' if res.dry_run else ''}IMG -> {res.target!r}"
        if action_id == "message.send_files":
            filepaths = list(p.get("filepaths") or [])
            if not filepaths:
                raise IMAdapterError("filepaths is required", code="INVALID_PARAMS")
            res = self.adapter.send_files(filepaths=filepaths, target=p.get("target") or None, dry_run=bool(p.get("dry_run", False)))
            return asdict(res), f"{'DRY_RUN ' if res.dry_run else ''}FILES({len(filepaths)}) -> {res.target!r}"
        if action_id == "message.quote_reply":
            idx = int(p["msg_index"])
            content = str(p.get("content", ""))
            if not content:
                raise IMAdapterError("content is required", code="INVALID_PARAMS")
            res = self.adapter.quote_reply(msg_index=idx, content=content, dry_run=bool(p.get("dry_run", False)))
            return asdict(res), f"QUOTE[{idx}] -> {res.target!r}"
        if action_id == "message.forward":
            idx = int(p["msg_index"])
            targets = list(p.get("targets") or [])
            if not targets:
                raise IMAdapterError("targets is required", code="INVALID_PARAMS")
            res = self.adapter.forward_message(msg_index=idx, targets=targets, dry_run=bool(p.get("dry_run", False)))
            return asdict(res), f"FORWARD[{idx}] -> {targets}"
        if action_id == "message.recall":
            idx = int(p["msg_index"])
            ok = self.adapter.recall_message(msg_index=idx, confirm=bool(p.get("confirm", False)))
            return {"ok": ok, "msg_index": idx}, f"recalled[{idx}]={ok}"

        # --- 5. Group ---
        if action_id == "group.members.list":
            members = [asdict(m) for m in self.adapter.list_group_members(target=p.get("target") or None, limit=int(p.get("limit", 100)))]
            return {"chat": self.adapter.get_current_chat(), "members": members}, f"{len(members)} members"
        if action_id == "group.announcement.get":
            text = self.adapter.get_group_announcement(target=p.get("target") or None)
            return {"chat": self.adapter.get_current_chat(), "announcement": text}, f"len={len(text)}"

        # --- 6. Listeners ---
        if action_id == "listener.list":
            st = self.adapter.status()
            mode, filter_mute = self.adapter.get_listen_mode()
            return {"listening": st.listening, "mode": mode, "filter_mute": filter_mute, "listeners": st.listeners}, f"listening={st.listening} mode={mode}"
        if action_id == "listener.mode.set":
            mode = str(p.get("mode", "whitelist"))
            filter_mute = bool(p.get("filter_mute", True))
            self.adapter.set_listen_mode(mode=mode, filter_mute=filter_mute)
            return {"mode": mode, "filter_mute": filter_mute}, f"mode={mode} filter_mute={filter_mute}"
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
