"""Single-writer CommandBus + EventBus dispatching all 38 generic IM actions."""

from __future__ import annotations

import queue
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, List, Optional

from .adapter import BaseIMAdapter
from .models import IMAdapterError, ListenerEvent
from .policy import PolicyEngine
from .shadow import RealtimeShadowSyncer, ShadowStore
from .timeparse import parse_wecom_timestamp


class EventBus:
    def __init__(self, max_history: int = 250) -> None:
        self._history: Deque[Dict[str, Any]] = deque(maxlen=max_history)
        self._subscribers: List[queue.Queue] = []
        self._lock = threading.Lock()
        self._seq: int = 0

    def publish(self, event: Any) -> Dict[str, Any]:
        payload = dict(event) if isinstance(event, dict) else asdict(event)
        with self._lock:
            self._seq += 1
            payload["seq"] = self._seq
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

    def since(self, last_seq: int, limit: int = 100) -> List[Dict[str, Any]]:
        """Return missed events with seq > last_seq in chronological (oldest -> newest) order."""
        with self._lock:
            missed = [ev for ev in self._history if int(ev.get("seq", 0)) > last_seq]
        missed.reverse()
        return missed[-limit:]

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
        shadow: Optional[ShadowStore] = None,
    ) -> None:
        self.adapter = adapter
        self.policy = policy or PolicyEngine()
        self.events = event_bus or EventBus()
        self.shadow: Optional[ShadowStore] = shadow
        self.syncer: Optional[RealtimeShadowSyncer] = None
        self._exec_lock = threading.RLock()
        self._audit: Deque[Dict[str, Any]] = deque(maxlen=150)
        self._audit_lock = threading.Lock()

    def enable_shadow(
        self,
        db_path: Optional[Any] = None,
        start_syncer: bool = True,
        **syncer_kwargs: Any,
    ) -> ShadowStore:
        if self.shadow is None:
            self.shadow = ShadowStore(db_path=db_path)
        if start_syncer and self.syncer is None:
            self.syncer = RealtimeShadowSyncer(
                adapter=self.adapter,
                store=self.shadow,
                on_event=self.events.publish,
                **syncer_kwargs,
            )
            self.syncer.start()
        return self.shadow

    def close_shadow(self) -> None:
        if self.syncer is not None:
            self.syncer.stop()
            self.syncer = None
        if self.shadow is not None:
            self.shadow.close()
            self.shadow = None

    def _wake_shadow(self, chat: str = "") -> None:
        if self.shadow and chat:
            self.shadow.mark_dirty(chat)
        if self.syncer and self.syncer.running:
            self.syncer.wake()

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
            if self.syncer is not None and action_id not in ("shadow.status", "shadow.search"):
                self.syncer.note_foreground_activity()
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
            freshness = str(p.get("freshness", "auto")).lower()
            if self.shadow and freshness == "cache":
                items = self.shadow.list_sessions(limit=limit, offset=offset)
                return items, f"{len(items)} sessions (cache)"
            if (
                self.shadow
                and freshness == "auto"
                and offset == 0
                and self.syncer
                and self.syncer.running
                and limit <= self.syncer.top_sessions
                and (time.time() - self.syncer.last_sync_at) < 1.5
                and self.syncer.mtime_probe() == self.syncer._last_mtime_ns
            ):
                items = self.shadow.list_sessions(limit=limit, offset=0)
                if items:
                    return items, f"{len(items)} sessions (shadow-fresh)"
            items = [asdict(s) for s in self.adapter.list_sessions(limit=limit, offset=offset)]
            if self.shadow and items:
                self.shadow.upsert_sessions(items, is_top_slice=(offset == 0))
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
            if self.shadow and ok and (cur or target):
                self.shadow.clear_session_unread(cur or target)
            msgs = [asdict(m) for m in self.adapter.get_messages(limit=limit)] if (ok and include_messages) else []
            if self.shadow and ok and include_messages and msgs:
                self.shadow.replace_chat_messages(cur or target, msgs, mark_clean=True)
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
            if ok and self.shadow:
                self.shadow.mark_pinned(target, pinned)
                self._wake_shadow()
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
        if action_id == "session.digest":
            max_chats = int(p.get("max_chats", 8))
            per_chat = int(p.get("messages_per_chat", 10))
            include_muted = bool(p.get("include_muted", False))
            restore_chat = bool(p.get("restore_chat", True))
            original_chat = ""
            try:
                original_chat = self.adapter.get_current_chat()
            except Exception:
                original_chat = ""
            unread = self.adapter.list_unread_sessions(limit=50, include_muted=include_muted)[:max_chats]
            digests = []
            try:
                for s in unread:
                    self.adapter.switch_chat(s.name, exact=True, row_index=s.index)
                    msgs = [asdict(m) for m in self.adapter.get_messages(limit=per_chat)]
                    if self.shadow:
                        self.shadow.replace_chat_messages(s.name, msgs, mark_clean=True)
                    digests.append(
                        {
                            "chat": s.name,
                            "unread": s.unread,
                            "time": s.time,
                            "preview": s.preview,
                            "messages": msgs,
                        }
                    )
            finally:
                if restore_chat and original_chat:
                    try:
                        self.adapter.switch_chat(original_chat, exact=True)
                    except Exception:
                        pass
            return {"unread_count": len(digests), "restored_chat": original_chat if restore_chat else "", "chats": digests}, f"digested {len(digests)} unread chats"

        # --- 3. Messages: Read & History ---
        if action_id == "message.list":
            target = p.get("target") or None
            limit = int(p.get("limit", 30))
            freshness = str(p.get("freshness", "auto")).lower()
            if self.shadow and freshness == "cache":
                chat_name = target or self.adapter.get_current_chat()
                cached = self.shadow.get_messages(chat_name, limit=limit)
                return {"chat": chat_name, "messages": cached, "source": "shadow"}, f"{len(cached)} msgs (cache)"
            if (
                self.shadow
                and freshness == "auto"
                and self.syncer
                and self.syncer.running
                and self.syncer.mtime_probe() == self.syncer._last_mtime_ns
            ):
                chat_name = target or self.adapter.get_current_chat()
                if chat_name and self.shadow.is_chat_fresh(chat_name, max_age_s=18.0):
                    cached = self.shadow.get_messages(chat_name, limit=limit)
                    if cached:
                        return {"chat": chat_name, "messages": cached, "source": "shadow-fresh"}, f"{len(cached)} msgs (shadow-fresh)"
            msgs = [asdict(m) for m in self.adapter.get_messages(target=target, limit=limit)]
            cur = self.adapter.get_current_chat()
            if self.shadow and (cur or target):
                self.shadow.replace_chat_messages(cur or target, msgs, mark_clean=True)
            return {"chat": cur, "messages": msgs}, f"{len(msgs)} msgs from {cur!r}"
        if action_id == "message.list_since":
            target = p.get("target") or None
            days = float(p.get("days", 7.0))
            max_pages = int(p.get("max_pages", 8))
            limit = int(p.get("limit", 200))
            restore_chat = bool(p.get("restore_chat", False))
            original_chat = ""
            if restore_chat:
                try:
                    original_chat = self.adapter.get_current_chat()
                except Exception:
                    original_chat = ""
            now = datetime.now()
            cutoff = now - timedelta(days=days)
            try:
                if target:
                    if not self.adapter.switch_chat(target):
                        raise IMAdapterError(f"無法切換到聊天對象：{target}", code="TARGET_NOT_FOUND")
                cur_chat = self.adapter.get_current_chat()
                msgs = self.adapter.get_messages(limit=limit)
                pages_scrolled = 0
                reached_cutoff = False
                for _ in range(max_pages):
                    parsed_dates = [dt for m in msgs if m.time and (dt := parse_wecom_timestamp(m.time, now=now)) is not None]
                    if parsed_dates and min(parsed_dates) <= cutoff:
                        reached_cutoff = True
                        break
                    prev_count = len(msgs)
                    try:
                        msgs = self.adapter.load_more_history(pages=1, limit=limit)
                    except IMAdapterError:
                        break
                    pages_scrolled += 1
                    if len(msgs) <= prev_count:
                        break
                # Filter messages from the first timestamp >= cutoff onward
                filtered = []
                last_dt: Optional[datetime] = None
                for m in msgs:
                    if m.time:
                        dt = parse_wecom_timestamp(m.time, now=now)
                        if dt is not None:
                            last_dt = dt
                    if last_dt is None or last_dt >= cutoff:
                        filtered.append(asdict(m))
                return {
                    "chat": cur_chat,
                    "days": days,
                    "cutoff_iso": cutoff.isoformat(timespec="seconds"),
                    "pages_scrolled": pages_scrolled,
                    "reached_cutoff": reached_cutoff,
                    "total_scanned": len(msgs),
                    "messages": filtered,
                }, f"{len(filtered)} msgs in last {days}d ({pages_scrolled}p)"
            finally:
                if restore_chat and original_chat:
                    try:
                        self.adapter.switch_chat(original_chat, exact=True)
                    except Exception:
                        pass
        def _ensure_target(t: Optional[str]) -> None:
            if t:
                cur_now = self.adapter.get_current_chat()
                if cur_now != t:
                    if not self.adapter.switch_chat(t):
                        raise IMAdapterError(f"無法切換到聊天對象：{t}", code="TARGET_NOT_FOUND")

        if action_id == "message.history.load_more":
            _ensure_target(p.get("target") or None)
            pages = int(p.get("pages", 1))
            limit = int(p.get("limit", 60))
            msgs = [asdict(m) for m in self.adapter.load_more_history(pages=pages, limit=limit)]
            cur = self.adapter.get_current_chat()
            if self.shadow and cur and msgs:
                self.shadow.replace_chat_messages(cur, msgs, mark_clean=True)
            return {"chat": cur, "messages": msgs}, f"loaded {len(msgs)} msgs ({pages}p)"
        if action_id == "message.scroll_bottom":
            _ensure_target(p.get("target") or None)
            ok = self.adapter.scroll_messages_bottom()
            return {"ok": ok}, "scrolled to bottom"
        if action_id == "message.copy_text":
            _ensure_target(p.get("target") or None)
            idx = int(p["msg_index"])
            text = self.adapter.copy_message_text(msg_index=idx)
            return {"msg_index": idx, "text": text}, f"copied {len(text)} chars"
        if action_id == "message.voice.transcribe":
            _ensure_target(p.get("target") or None)
            idx = int(p["msg_index"])
            text = self.adapter.transcribe_voice_message(msg_index=idx)
            if self.shadow:
                self.shadow.save_transcript(self.adapter.get_current_chat(), idx, text)
            return {"msg_index": idx, "text": text}, f"transcribed {len(text)} chars"
        if action_id == "message.voice.transcribe_batch":
            target = p.get("target") or None
            if target:
                if not self.adapter.switch_chat(target):
                    raise IMAdapterError(f"無法切換到聊天對象：{target}", code="TARGET_NOT_FOUND")
            max_count = int(p.get("max_count", 10))
            explicit_indices = p.get("msg_indices")
            msgs = self.adapter.get_messages(limit=200)
            if explicit_indices is not None:
                indices = [int(i) for i in explicit_indices][:max_count]
            else:
                indices = [m.index for m in msgs if m.msg_type == "voice"][-max_count:]
            results = []
            cur_chat = self.adapter.get_current_chat()
            for idx in indices:
                try:
                    txt = self.adapter.transcribe_voice_message(msg_index=idx)
                    if self.shadow and cur_chat:
                        self.shadow.save_transcript(cur_chat, idx, txt)
                    results.append({"msg_index": idx, "ok": True, "text": txt})
                except Exception as exc:
                    results.append({"msg_index": idx, "ok": False, "error": str(exc)})
            return {"chat": cur_chat, "count": len(results), "results": results}, f"transcribed {len(results)} voices"
        if action_id == "message.wait_reply":
            target = p.get("target") or None
            timeout_s = float(p.get("timeout_seconds", 30.0))
            poll_s = float(p.get("poll_interval", 1.5))
            if target:
                if not self.adapter.switch_chat(target):
                    raise IMAdapterError(f"無法切換到聊天對象：{target}", code="TARGET_NOT_FOUND")
            cur_chat = self.adapter.get_current_chat()
            baseline = self.adapter.get_messages(limit=50)
            base_len = len(baseline)
            base_last = baseline[-1].content if baseline else ""
            deadline = time.perf_counter() + timeout_s
            while time.perf_counter() < deadline:
                cur_msgs = self.adapter.get_messages(limit=50)
                if len(cur_msgs) > base_len or (cur_msgs and cur_msgs[-1].content != base_last):
                    new_msgs = cur_msgs[base_len:] if len(cur_msgs) > base_len else [cur_msgs[-1]]
                    incoming = [asdict(m) for m in new_msgs if m.is_self is not True]
                    if incoming:
                        return {"chat": cur_chat, "timed_out": False, "replies": incoming}, f"received {len(incoming)} replies"
                    base_len = len(cur_msgs)
                    base_last = cur_msgs[-1].content if cur_msgs else ""
                time.sleep(min(poll_s, max(0.05, deadline - time.perf_counter())))
            return {"chat": cur_chat, "timed_out": True, "replies": []}, f"timeout after {timeout_s}s"
        if action_id == "message.media.open":
            target = p.get("target") or None
            if target and self.adapter.get_current_chat() != target:
                self.adapter.switch_chat(target)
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
            if not res.dry_run:
                self._wake_shadow(res.target)
            return asdict(res), f"{'DRY_RUN' if res.dry_run else 'SENT'} -> {res.target!r}"
        if action_id == "message.send_at":
            content = str(p.get("content", ""))
            at_members = list(p.get("at_members") or [])
            if not at_members:
                raise IMAdapterError("at_members is required", code="INVALID_PARAMS")
            res = self.adapter.send_at_message(content=content, at_members=at_members, target=p.get("target") or None, dry_run=bool(p.get("dry_run", False)))
            if not res.dry_run:
                self._wake_shadow(res.target)
            return asdict(res), f"AT {at_members} -> {res.target!r}"
        if action_id == "message.send_image":
            image_path = str(p.get("image_path", "")).strip()
            if not image_path:
                raise IMAdapterError("image_path is required", code="INVALID_PARAMS")
            res = self.adapter.send_image(image_path=image_path, target=p.get("target") or None, dry_run=bool(p.get("dry_run", False)))
            if not res.dry_run:
                self._wake_shadow(res.target)
            return asdict(res), f"{'DRY_RUN ' if res.dry_run else ''}IMG -> {res.target!r}"
        if action_id == "message.send_files":
            filepaths = list(p.get("filepaths") or [])
            if not filepaths:
                raise IMAdapterError("filepaths is required", code="INVALID_PARAMS")
            res = self.adapter.send_files(filepaths=filepaths, target=p.get("target") or None, dry_run=bool(p.get("dry_run", False)))
            if not res.dry_run:
                self._wake_shadow(res.target)
            return asdict(res), f"{'DRY_RUN ' if res.dry_run else ''}FILES({len(filepaths)}) -> {res.target!r}"
        if action_id == "message.quote_reply":
            target = p.get("target") or None
            if target and self.adapter.get_current_chat() != target:
                self.adapter.switch_chat(target)
            idx = int(p["msg_index"])
            content = str(p.get("content", ""))
            if not content:
                raise IMAdapterError("content is required", code="INVALID_PARAMS")
            res = self.adapter.quote_reply(msg_index=idx, content=content, dry_run=bool(p.get("dry_run", False)))
            if not res.dry_run:
                self._wake_shadow(res.target)
            return asdict(res), f"QUOTE[{idx}] -> {res.target!r}"
        if action_id == "message.forward":
            target = p.get("target") or None
            if target and self.adapter.get_current_chat() != target:
                self.adapter.switch_chat(target)
            idx = int(p["msg_index"])
            targets = list(p.get("targets") or [])
            if not targets:
                raise IMAdapterError("targets is required", code="INVALID_PARAMS")
            res = self.adapter.forward_message(msg_index=idx, targets=targets, dry_run=bool(p.get("dry_run", False)))
            return asdict(res), f"FORWARD[{idx}] -> {targets}"
        if action_id == "message.recall":
            target = p.get("target") or None
            if target and self.adapter.get_current_chat() != target:
                self.adapter.switch_chat(target)
            idx = int(p["msg_index"])
            ok = self.adapter.recall_message(msg_index=idx, confirm=bool(p.get("confirm", False)))
            if ok:
                self._wake_shadow(self.adapter.get_current_chat())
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

        # --- 7. CQRS Shadow Read-Model ---
        if action_id == "shadow.status":
            if self.syncer:
                st = self.syncer.status()
            elif self.shadow:
                st = {"running": False, "store": self.shadow.stats()}
            else:
                st = {"running": False, "store": None}
            s_cnt = (st.get("store") or {}).get("sessions", 0)
            m_cnt = (st.get("store") or {}).get("messages", 0)
            return st, f"shadow running={st.get('running')} sessions={s_cnt} msgs={m_cnt}"
        if action_id == "shadow.search":
            q = str(p.get("query", "")).strip()
            if not q:
                raise IMAdapterError("query is required", code="INVALID_PARAMS")
            chat = (p.get("chat") or None)
            limit = int(p.get("limit", 30))
            hydrate_if_empty = bool(p.get("hydrate_if_empty", False))
            hits = self.shadow.search_messages(q, chat=chat, limit=limit) if self.shadow else []
            hydrated = False
            if not hits and hydrate_if_empty and chat and self.shadow:
                orig = ""
                try:
                    orig = self.adapter.get_current_chat()
                except Exception:
                    orig = ""
                try:
                    if self.adapter.switch_chat(chat):
                        live_msgs = [asdict(m) for m in self.adapter.load_more_history(pages=2, limit=120)]
                        cur = self.adapter.get_current_chat() or chat
                        if live_msgs:
                            self.shadow.replace_chat_messages(cur, live_msgs, mark_clean=True)
                            hydrated = True
                            hits = self.shadow.search_messages(q, chat=cur, limit=limit)
                finally:
                    if orig and orig != chat:
                        try:
                            self.adapter.switch_chat(orig, exact=True)
                        except Exception:
                            pass
            return {
                "query": q,
                "chat": chat,
                "hydrated": hydrated,
                "count": len(hits),
                "results": hits,
            }, f"{len(hits)} hits for {q!r}"

        raise IMAdapterError(f"Unknown action: {action_id}", code="UNKNOWN_ACTION")
