"""Single-writer CommandBus (Action Handler Registry) + EventBus dispatching all IM actions."""

from __future__ import annotations

import inspect
import json
import queue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional

from .adapter import BaseIMAdapter
from .models import IMAdapterError
from .policy import PolicyEngine
from .shadow import MediaCacheWatcher, RealtimeShadowSyncer, ShadowStore
from .timeparse import parse_wecom_timestamp

ActionHandler = Callable[[Dict[str, Any]], tuple[Any, str]]


def _supports_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        sig = inspect.signature(fn)
        return name in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except Exception:
        return False


class EventBus:
    def __init__(self, max_history: int = 1000) -> None:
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
                    # Evict oldest item and push an explicit resync_required sentinel before pruning
                    # so slow SSE clients know they missed frames instead of silently stalling.
                    try:
                        q.get_nowait()
                        q.put_nowait(
                            {
                                "type": "resync_required",
                                "seq": self._seq,
                                "reason": "subscriber_queue_overflow",
                            }
                        )
                    except Exception:
                        pass
                    dead.append(q)
            for q in dead:
                self._subscribers.remove(q)
        return payload

    def since(self, last_seq: int, limit: int = 200) -> List[Dict[str, Any]]:
        """Return missed events with seq > last_seq in chronological (oldest -> newest) order."""
        with self._lock:
            missed = [ev for ev in self._history if int(ev.get("seq", 0)) > last_seq]
        missed.reverse()
        return missed[-limit:]

    @property
    def current_seq(self) -> int:
        with self._lock:
            return self._seq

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
        self._media_watcher: Optional[MediaCacheWatcher] = None
        self._exec_lock = threading.RLock()
        self._audit: Deque[Dict[str, Any]] = deque(maxlen=150)
        self._audit_lock = threading.Lock()
        self._handlers: Dict[str, ActionHandler] = {}
        self._register_builtin_handlers()

    def register_handler(self, action_id: str, handler: ActionHandler) -> None:
        """Register or override an action handler in the O(1) dispatch table."""
        self._handlers[action_id] = handler

    def enable_shadow(
        self,
        db_path: Optional[Any] = None,
        start_syncer: bool = True,
        **syncer_kwargs: Any,
    ) -> ShadowStore:
        if self.shadow is None:
            self.shadow = ShadowStore(db_path=db_path)
        if start_syncer and self.syncer is None:
            syncer_kwargs.setdefault("bus_lock", self._exec_lock)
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
        self._media_watcher = None
        if self.shadow is not None:
            self.shadow.close()
            self.shadow = None

    def _get_media_watcher(self) -> Optional[MediaCacheWatcher]:
        """Return the shared lock-free MediaCacheWatcher backed by ShadowStore.media_ledger (or None if shadow disabled)."""
        if self.syncer is not None:
            return self.syncer.media_watcher
        if self.shadow is None:
            return None
        if self._media_watcher is None:
            self._media_watcher = MediaCacheWatcher(
                adapter=self.adapter,
                store=self.shadow,
                on_event=self.events.publish,
            )
        return self._media_watcher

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

    def _can_serve_shadow_lockfree(self, action_id: str, raw_params: Dict[str, Any]) -> bool:
        """Return True iff `action_id` can be answered 100% from Shadow SQLite without touching `_exec_lock` or AX."""
        if self.shadow is None:
            return False
        if action_id == "shadow.status":
            return True
        if action_id == "shadow.search" and not raw_params.get("hydrate_if_empty", False):
            return True

        freshness = str(raw_params.get("freshness", "auto")).lower()
        if freshness == "live":
            return False

        if freshness == "cache":
            if action_id in ("session.list", "session.unread.list"):
                return True
            if action_id in ("message.list", "message.filter", "message.export", "message.list_since"):
                return bool(raw_params.get("target") or (self.syncer and self.syncer.last_active_chat))
            return False

        # freshness == "auto": only lock-free when mtime bell proves zero WeCom DB writes since last sync
        if freshness == "auto" and self.syncer is not None and self.syncer.is_mtime_clean():
            max_age = max(18.0, self.syncer.quiet_heartbeat_s + 5.0)
            if action_id == "session.list":
                offset = int(raw_params.get("offset", 0))
                limit = int(raw_params.get("limit", 30))
                return offset == 0 and limit <= self.syncer.top_sessions and self.shadow.has_sessions()
            if action_id == "session.unread.list":
                limit = int(raw_params.get("limit", 50))
                return limit <= self.syncer.top_sessions and self.shadow.has_sessions()
            if action_id in ("message.list", "message.filter", "message.export"):
                chat_name = str(raw_params.get("target") or self.syncer.last_active_chat or "").strip()
                return bool(
                    chat_name
                    and self.shadow.is_chat_fresh(chat_name, max_age_s=max_age)
                    and self.shadow.has_messages(chat_name)
                )
            if action_id == "message.list_since":
                chat_name = str(raw_params.get("target") or self.syncer.last_active_chat or "").strip()
                if not chat_name or not self.shadow.is_chat_fresh(chat_name, max_age_s=max_age):
                    return False
                days = float(raw_params.get("days", 7.0))
                now = datetime.now()
                cutoff = now - timedelta(days=days)
                msgs, covers = self.shadow.get_messages_since(
                    chat_name, cutoff, now=now, limit=int(raw_params.get("limit", 200))
                )
                return bool(msgs and covers)
        return False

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
            # Lock-free actions (pure Shadow SQLite, unencrypted local cache/index, non-blocking waits, webhooks)
            # execute OUTSIDE `_exec_lock` so they NEVER block or starve concurrent HTTP / MCP / Web requests!
            is_lockfree_builtin = action_id in (
                "media.cache.list",
                "media.cache.wait",
                "index.conversations.list",
                "notify.webhook.send",
            )
            is_pure_shadow_read = self._can_serve_shadow_lockfree(action_id, raw_params)

            if self.syncer is not None and not is_pure_shadow_read and not is_lockfree_builtin:
                self.syncer.note_foreground_activity()

            if is_pure_shadow_read or is_lockfree_builtin:
                checked = self.policy.check(action_id, raw_params)
                data, summary = self._dispatch(action_id, checked)
            elif action_id == "message.wait_reply":
                checked = self.policy.check(action_id, raw_params)
                data, summary = self._handle_wait_reply_nonblocking(checked)
            elif action_id == "event.poll":
                checked = self.policy.check(action_id, raw_params)
                data, summary = self._handle_event_poll_nonblocking(checked)
            elif action_id == "message.media.extract_batch":
                checked = self.policy.check(action_id, raw_params)
                data, summary = self._handle_media_extract_batch_nonblocking(checked)
            else:
                # Optional pre-action idle wait runs OUTSIDE `_exec_lock` so other requests aren't stalled
                if (
                    not raw_params.get("dry_run", False)
                    and float(raw_params.get("wait_idle_seconds", 0) or 0) > 0
                ):
                    need_idle = float(raw_params.get("wait_idle_seconds", 0) or 0)
                    idle_timeout = max(1.0, min(120.0, float(raw_params.get("idle_timeout_seconds", 30.0) or 30.0)))
                    deadline = time.perf_counter() + idle_timeout
                    while time.perf_counter() < deadline:
                        try:
                            cur_idle = float(self.adapter.user_idle_seconds())
                        except Exception:
                            break
                        if cur_idle >= need_idle:
                            break
                        time.sleep(min(0.25, max(0.02, deadline - time.perf_counter())))

                has_fg_hooks = hasattr(self.adapter, "begin_foreground_wait") and hasattr(self.adapter, "end_foreground_wait")
                if has_fg_hooks:
                    self.adapter.begin_foreground_wait()  # type: ignore[attr-defined]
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
                finally:
                    if has_fg_hooks:
                        self.adapter.end_foreground_wait()  # type: ignore[attr-defined]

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
        handler = self._handlers.get(action_id)
        if handler is None:
            raise IMAdapterError(f"Unknown action: {action_id}", code="UNKNOWN_ACTION")
        return handler(p)

    # ------------------------------------------------------------------
    # Shared helpers for exact target switching & post-switch whitelist
    # ------------------------------------------------------------------

    def _ensure_target(self, target: Optional[str], exact: bool = False) -> str:
        if target:
            cur_now = self.adapter.get_current_chat()
            if cur_now != target:
                if not self.adapter.switch_chat(target, exact=exact):
                    raise IMAdapterError(f"無法切換到聊天對象：{target}", code="TARGET_NOT_FOUND")
            actual = self.adapter.get_current_chat()
            if exact and actual != target:
                raise IMAdapterError(
                    f"目標核對失敗：預期 '{target}'，實際開啟 '{actual}'，已中止操作。",
                    code="TARGET_MISMATCH",
                )
            return actual
        return self.adapter.get_current_chat()

    def _prepare_write_target(self, action_id: str, target: Optional[str], dry_run: bool) -> str:
        """Strictly switch (exact=True) and verify actual opened chat against policy whitelist BEFORE sending."""
        if target:
            actual = self._ensure_target(target, exact=True)
        else:
            actual = self.adapter.get_current_chat()
        self.policy.verify_resolved_target(action_id, actual, dry_run=dry_run)
        return actual

    # ------------------------------------------------------------------
    # Non-blocking wait_reply & event.poll (never hold _exec_lock while waiting!)
    # ------------------------------------------------------------------

    @staticmethod
    def _msg_matches_filter(
        msg: Dict[str, Any],
        *,
        msg_types: Optional[set[str]] = None,
        file_types: Optional[set[str]] = None,
        sender: Optional[str] = None,
        contains_text: Optional[str] = None,
        is_self: Optional[bool] = None,
    ) -> bool:
        if is_self is not None and msg.get("is_self") is not is_self:
            return False
        if msg_types:
            mt = str(msg.get("msg_type") or "").lower()
            card = msg.get("card") if isinstance(msg.get("card"), dict) else {}
            ftype = str(card.get("file_type") or "").lower()
            # Treat video file cards (.mov/.mp4) as matching "video" filter too!
            if mt not in msg_types and not ("video" in msg_types and mt == "file" and ftype == "video"):
                return False
        if file_types:
            card = msg.get("card") if isinstance(msg.get("card"), dict) else {}
            ftype = str(card.get("file_type") or "").lower()
            if ftype not in file_types:
                return False
        if sender:
            s_val = str(msg.get("sender") or "").lower()
            if sender.lower() not in s_val:
                return False
        if contains_text:
            hay = (
                str(msg.get("content") or "")
                + "\n"
                + str(msg.get("_transcript") or "")
            ).lower()
            if contains_text.lower() not in hay:
                return False
        return True

    def _handle_wait_reply_nonblocking(self, p: Dict[str, Any]) -> tuple[Any, str]:
        target = p.get("target") or None
        timeout_s = float(p.get("timeout_seconds", 30.0))
        poll_s = max(0.05, float(p.get("poll_interval", 1.5)))
        msg_types = {str(x).lower() for x in (p.get("msg_types") or []) if str(x).strip()} or None
        sender_f = str(p.get("sender") or "").strip() or None
        text_f = str(p.get("contains_text") or "").strip() or None
        include_self = bool(p.get("include_self", False))

        def _match(m_dict: Dict[str, Any]) -> bool:
            if not include_self and m_dict.get("is_self") is True:
                return False
            return self._msg_matches_filter(
                m_dict, msg_types=msg_types, sender=sender_f, contains_text=text_f
            )

        with self._exec_lock:
            if target:
                if not self.adapter.switch_chat(target):
                    raise IMAdapterError(f"無法切換到聊天對象：{target}", code="TARGET_NOT_FOUND")
            cur_chat = self.adapter.get_current_chat()
            baseline = self.adapter.get_messages(limit=50)
            base_len = len(baseline)
            base_last = baseline[-1].content if baseline else ""

        deadline = time.perf_counter() + timeout_s
        sub_q = self.events.subscribe()
        try:
            while time.perf_counter() < deadline:
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    break
                wait_slice = min(poll_s, remaining)
                got_event = False
                try:
                    ev = sub_q.get(timeout=wait_slice)
                    if ev.get("type") in ("message.created", "message.received") and ev.get("chat") == cur_chat:
                        msg = ev.get("message")
                        if isinstance(msg, dict) and _match(msg):
                            return {"chat": cur_chat, "timed_out": False, "replies": [msg]}, "received 1 reply (event)"
                        got_event = True
                except queue.Empty:
                    pass

                with self._exec_lock:
                    if self.adapter.get_current_chat() != cur_chat:
                        if self.shadow:
                            cached = self.shadow.get_messages(cur_chat, limit=50)
                            if len(cached) > base_len or (cached and cached[-1].get("content") != base_last):
                                new_c = cached[base_len:] if len(cached) > base_len else [cached[-1]]
                                incoming_c = [m for m in new_c if _match(m)]
                                if incoming_c:
                                    return {"chat": cur_chat, "timed_out": False, "replies": incoming_c}, f"received {len(incoming_c)} replies"
                                base_len = len(cached)
                                base_last = cached[-1].get("content", "") if cached else ""
                        continue
                    cur_msgs = self.adapter.get_messages(limit=50)
                if len(cur_msgs) > base_len or (cur_msgs and cur_msgs[-1].content != base_last):
                    new_msgs = cur_msgs[base_len:] if len(cur_msgs) > base_len else [cur_msgs[-1]]
                    incoming = [asdict(m) for m in new_msgs if _match(asdict(m))]
                    if incoming:
                        return {"chat": cur_chat, "timed_out": False, "replies": incoming}, f"received {len(incoming)} replies"
                    base_len = len(cur_msgs)
                    base_last = cur_msgs[-1].content if cur_msgs else ""
                elif got_event:
                    continue
            return {"chat": cur_chat, "timed_out": True, "replies": []}, f"timeout after {timeout_s}s"
        finally:
            self.events.unsubscribe(sub_q)

    def _handle_event_poll_nonblocking(self, p: Dict[str, Any]) -> tuple[Any, str]:
        """Cursor-based non-blocking event long-polling for stateless Agents & MCP."""
        since_seq = max(0, int(p.get("since_seq", 0)))
        wait_s = max(0.0, min(60.0, float(p.get("wait_seconds", 0.0))))
        limit = max(1, min(200, int(p.get("limit", 50))))
        ev_types = {str(t).strip() for t in (p.get("event_types") or []) if str(t).strip()} or None
        chats = {str(c).strip() for c in (p.get("chats") or []) if str(c).strip()} or None

        def _ev_match(ev: Dict[str, Any]) -> bool:
            if ev_types and str(ev.get("type") or "") not in ev_types:
                return False
            if chats and str(ev.get("chat") or "") not in chats:
                return False
            return True

        # 1. Immediate replay of any already-buffered events after since_seq
        missed = [ev for ev in self.events.since(since_seq, limit=200) if _ev_match(ev)]
        if missed or wait_s <= 0.0:
            batch = missed[:limit]
            cur_seq = self.events.current_seq
            next_seq = int(batch[-1].get("seq", cur_seq)) if batch else max(since_seq, cur_seq)
            return {
                "current_seq": cur_seq,
                "next_seq": next_seq,
                "count": len(batch),
                "events": batch,
            }, f"{len(batch)} events (seq={since_seq}->{next_seq})"

        # 2. Non-blocking long-poll until a matching event arrives or timeout expires
        sub_q = self.events.subscribe()
        collected: List[Dict[str, Any]] = []
        deadline = time.perf_counter() + wait_s
        try:
            # Re-check once after subscribing to close the subscribe/publish race window
            missed_after = [ev for ev in self.events.since(since_seq, limit=200) if _ev_match(ev)]
            if missed_after:
                collected.extend(missed_after[:limit])
            while not collected and time.perf_counter() < deadline:
                rem = deadline - time.perf_counter()
                if rem <= 0:
                    break
                try:
                    ev = sub_q.get(timeout=min(0.5, rem))
                except queue.Empty:
                    continue
                if int(ev.get("seq", 0)) > since_seq and _ev_match(ev):
                    collected.append(ev)
                    # Drain any immediately queued matching bursts
                    while len(collected) < limit:
                        try:
                            ev2 = sub_q.get_nowait()
                            if int(ev2.get("seq", 0)) > since_seq and _ev_match(ev2):
                                collected.append(ev2)
                        except queue.Empty:
                            break
        finally:
            self.events.unsubscribe(sub_q)

        cur_seq = self.events.current_seq
        next_seq = int(collected[-1].get("seq", cur_seq)) if collected else max(since_seq, cur_seq)
        return {
            "current_seq": cur_seq,
            "next_seq": next_seq,
            "count": len(collected),
            "events": collected,
        }, f"{len(collected)} events (seq={since_seq}->{next_seq})"

    def _materialize_media_copy(self, item: Dict[str, Any], out_dir: str, *, source_tag: str = "local_cache_batch") -> Dict[str, Any]:
        """Copy a stabilized local cached media file into `out_dir` and return normalized metadata."""
        import mimetypes
        import shutil

        p_str = str(item.get("path") or "").strip()
        p_obj = Path(p_str) if p_str else None
        out = dict(item)
        if p_obj is not None and p_obj.is_file():
            dest_dir = Path(out_dir).expanduser().resolve()
            dest_dir.mkdir(parents=True, exist_ok=True)
            ext = p_obj.suffix.lower()
            leaf_name = p_obj.name
            if not ext:
                try:
                    from ..adapters.wecom_mac import ax as _mac_ax

                    _, sniff_mime, sniff_ext = _mac_ax.sniff_media_file(p_obj)
                    if sniff_ext:
                        leaf_name = f"{p_obj.name}{sniff_ext}"
                        ext = sniff_ext.lower()
                except Exception:
                    sniff_mime = "application/octet-stream"
            else:
                sniff_mime = "application/octet-stream"
            stored_name = f"batch_{uuid.uuid4().hex[:8]}_{leaf_name}"
            dest_path = dest_dir / stored_name
            shutil.copy2(p_obj, dest_path)
            mime = mimetypes.guess_type(str(dest_path))[0] or sniff_mime or "application/octet-stream"
            sz = dest_path.stat().st_size
            out.update(
                {
                    "source_path": p_str,
                    "path": str(dest_path),
                    "stored_name": stored_name,
                    "name": leaf_name,
                    "filename": leaf_name,
                    "mime": mime,
                    "mime_type": mime,
                    "size": sz,
                    "size_bytes": sz,
                    "source": source_tag,
                    "copied": True,
                }
            )
        else:
            out.setdefault("source_path", p_str)
            out.setdefault("source", source_tag)
            out.setdefault("copied", False)
        return out

    def _handle_media_extract_batch_nonblocking(self, p: Dict[str, Any]) -> tuple[Any, str]:
        """1-to-1 non-colliding batch media extractor for multi-video bursts and forwarded media bundles.

        Acquires `_exec_lock` only for live message reads or explicit `allow_ui_fallback=True`; all disk
        cache scanning, stability waiting, and bijective matching run completely lock-free.
        """
        import re as _re
        from datetime import datetime as _datetime
        from ..adapters.wecom_mac.local_index import (
            has_valid_media_magic,
            match_media_bijective,
            parse_bubble_duration_seconds,
            parse_human_size_bytes,
        )
        from .timeparse import parse_wecom_timestamp

        target = str(p.get("target") or "").strip() or None
        raw_indices = p.get("msg_indices")
        msg_indices = [int(x) for x in raw_indices] if isinstance(raw_indices, list) and raw_indices else None
        since_msg_index = int(p["since_msg_index"]) if p.get("since_msg_index") is not None else None
        raw_types = p.get("msg_types")
        msg_types_set = {str(x).strip().lower() for x in raw_types if str(x).strip()} if isinstance(raw_types, list) and raw_types else {"video", "file", "image", "voice"}
        expand_forward = bool(p.get("expand_forward", True))
        since_ts = float(p["since_ts"]) if p.get("since_ts") is not None else None
        pref_since_ts = float(p["preferred_since_ts"]) if p.get("preferred_since_ts") is not None else None
        causal_skew_raw = p.get("causal_skew_seconds", 120.0)
        causal_skew_s: Optional[float] = float(causal_skew_raw) if causal_skew_raw is not None else None
        cursor_seq = int(p["cursor_seq"]) if p.get("cursor_seq") is not None else None
        wait_s = max(0.0, min(60.0, float(p.get("wait_seconds", 0.0) or 0.0)))
        settle_s = max(0.0, min(wait_s, float(p.get("settle_seconds", 0.0) or 0.0)))
        poll_s = max(0.05, min(5.0, float(p.get("poll_interval", 0.4) or 0.4)))
        stable_s = max(0.0, min(5.0, float(p.get("stable_seconds", 0.6) or 0.6)))
        dur_tol = max(0.5, min(30.0, float(p.get("duration_tolerance", 1.5) or 1.5)))
        allow_ui_fallback = bool(p.get("allow_ui_fallback", False))
        restore_chat = bool(p.get("restore_chat", True))
        freshness = str(p.get("freshness", "auto") or "auto").lower()
        limit = max(1, min(50, int(p.get("limit", 20) or 20)))
        out_dir = str(p.get("out_dir") or (Path.home() / ".wecom-agent" / "extracted_media"))
        excl_paths = [str(x).strip() for x in (p.get("exclude_paths") or []) if str(x).strip()]

        # 1. Fetch candidate messages from chat (lock-free when Shadow cache is clean)
        list_params: Dict[str, Any] = {"target": target, "limit": max(limit * 3, 60), "freshness": freshness}
        if self._can_serve_shadow_lockfree("message.list", list_params):
            msg_data, _ = self._handlers["message.list"](list_params)
        else:
            if pref_since_ts is None and freshness == "live":
                pref_since_ts = time.time() - 1.0
            with self._exec_lock:
                orig_chat = ""
                if restore_chat and target:
                    try:
                        orig_chat = self.adapter.get_current_chat()
                    except Exception:
                        orig_chat = ""
                try:
                    msg_data, _ = self._handlers["message.list"](list_params)
                finally:
                    if restore_chat and orig_chat and target and orig_chat != target:
                        try:
                            self.adapter.switch_chat(orig_chat, exact=True)
                        except Exception:
                            pass

        chat_name = str(msg_data.get("chat") or target or "")
        raw_msgs = list(msg_data.get("messages") or [])
        by_idx = {int(m.get("index", -1)): m for m in raw_msgs}

        # Propagate WeCom cluster timestamps forward across consecutive undated bubbles
        now_local = _datetime.now()
        running_msg_ts: Optional[float] = None
        msg_ts_by_idx: Dict[int, float] = {}
        for m in raw_msgs:
            idx_m = int(m.get("index", -1))
            t_raw = str(m.get("time") or "").strip()
            if t_raw:
                dt_m = parse_wecom_timestamp(t_raw, now=now_local)
                if dt_m is not None:
                    running_msg_ts = dt_m.timestamp()
            if running_msg_ts is not None and idx_m >= 0:
                msg_ts_by_idx[idx_m] = running_msg_ts

        selected_msgs: List[Dict[str, Any]] = []
        if msg_indices is not None:
            for idx in sorted(dict.fromkeys(msg_indices)):
                selected_msgs.append(by_idx.get(idx, {"index": idx, "msg_type": "unknown", "content": ""}))
        else:
            for m in raw_msgs:
                idx = int(m.get("index", -1))
                if since_msg_index is not None and idx <= since_msg_index:
                    continue
                mtype = str(m.get("msg_type") or "").lower()
                card = m.get("card") if isinstance(m.get("card"), dict) else {}
                is_vid_file = mtype == "file" and str(card.get("file_type") or "").lower() == "video"
                if mtype in msg_types_set or ("video" in msg_types_set and is_vid_file):
                    selected_msgs.append(m)
                elif expand_forward and mtype == "forward":
                    lines = " ".join(str(x) for x in (card.get("lines") or []))
                    if _re.search(r"\[(?:影片|视频|圖片|图片|檔案|文件|語音|语音|Video|Image|File)", lines, _re.IGNORECASE) or "forward" in msg_types_set:
                        selected_msgs.append(m)
            selected_msgs = selected_msgs[-limit:]

        # 2. Parse each message into a structured media spec
        spec_entries: List[Dict[str, Any]] = []
        needed_kinds: set[str] = set()
        for m in selected_msgs:
            idx = int(m.get("index", -1))
            mtype = str(m.get("msg_type") or "unknown").lower()
            content = str(m.get("content") or "").strip()
            card = m.get("card") if isinstance(m.get("card"), dict) else {}
            spec: Dict[str, Any] = {
                "msg_index": idx,
                "msg_type": mtype,
                "content": content,
                "is_forward": mtype == "forward",
                "kind": "",
                "duration_seconds": None,
                "filename": None,
                "approx_size_bytes": None,
                "msg_ts": msg_ts_by_idx.get(idx),
            }
            if mtype == "video" or _re.search(r"\[(?:影片|视频|Video)\b", content, _re.IGNORECASE):
                spec["kind"] = "video"
                spec["duration_seconds"] = parse_bubble_duration_seconds(content)
                needed_kinds.add("video")
            elif mtype == "file" or _re.match(r"^\[(?:檔案|文件|附件|File)\]\s+", content):
                spec["kind"] = "file"
                fname = str(card.get("title") or "").strip()
                size_lbl = str(card.get("subtitle") or "").strip()
                if not fname:
                    fm = _re.match(r"^\[(?:檔案|文件|附件|File)\]\s+(.+?)(?:\s+\(([^()]+)\))?$", content)
                    if fm:
                        fname = fm.group(1).strip()
                        size_lbl = (fm.group(2) or "").strip()
                spec["filename"] = fname or None
                spec["approx_size_bytes"] = parse_human_size_bytes(size_lbl) if size_lbl else None
                needed_kinds.add("file")
                if str(card.get("file_type") or "").lower() == "video" or (fname and Path(fname).suffix.lower() in (".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm")):
                    needed_kinds.add("video")
            elif mtype in ("image", "media") or _re.search(r"\[(?:圖片|图片|Image)\b", content, _re.IGNORECASE):
                spec["kind"] = "image"
                needed_kinds.add("image")
            elif mtype == "voice" or _re.search(r"\[(?:語音|语音|Voice)\b", content, _re.IGNORECASE):
                spec["kind"] = "audio"
                needed_kinds.add("audio")
            elif mtype == "forward":
                needed_kinds.update(["video", "image", "file", "audio"])
            spec_entries.append(spec)

        non_fwd_indices = [i for i, s in enumerate(spec_entries) if not s["is_forward"] and s["kind"]]
        non_fwd_specs = [spec_entries[i] for i in non_fwd_indices]

        # Derive a safe causal lower bound from message timestamps when caller did not specify `since_ts`
        eff_since_ts = since_ts
        if (
            eff_since_ts is None
            and causal_skew_s is not None
            and causal_skew_s >= 0.0
            and non_fwd_specs
            and all(s.get("msg_ts") is not None and s.get("kind") in ("video", "image", "audio") for s in non_fwd_specs)
        ):
            min_msg_ts = min(float(s["msg_ts"]) for s in non_fwd_specs)
            if min_msg_ts <= time.time() + 300.0:
                eff_since_ts = max(0.0, min_msg_ts - causal_skew_s)

        # 3. Lock-free disk candidate collection + bijective 1-to-1 matching (optionally waiting for burst downloads)
        watcher = self._get_media_watcher()
        is_mock = str(getattr(self.adapter, "adapter_id", "")) == "mock"
        loop_start = time.perf_counter()
        deadline = loop_start + wait_s
        candidates: List[Dict[str, Any]] = []
        matched_map: Dict[int, Dict[str, Any]] = {}
        inflight_cnt = 0
        kind_list = sorted(needed_kinds) if needed_kinds else ["video", "file", "image", "audio"]

        while True:
            if watcher is not None:
                scan_since = eff_since_ts if eff_since_ts is not None else (0.0 if cursor_seq is None else None)
                scan_res = watcher.scan_once(
                    media_types=kind_list,
                    since_ts=scan_since,
                    stable_seconds=stable_s if wait_s > 0 else 0.0,
                    emit_events=True,
                    limit=120,
                )
                inflight_cnt = int(scan_res.get("inflight_count") or 0)

            if self.shadow is not None and watcher is not None:
                if cursor_seq and int(cursor_seq) > 0:
                    candidates = self.shadow.list_media_ledger(
                        cursor_seq=int(cursor_seq),
                        media_types=kind_list,
                        since_ts=eff_since_ts,
                        exclude_paths=excl_paths,
                        order="asc",
                        only_existing=(not is_mock),
                        limit=120,
                    )
                else:
                    candidates = self.shadow.list_media_ledger(
                        cursor_seq=0,
                        media_types=kind_list,
                        since_ts=eff_since_ts,
                        exclude_paths=excl_paths,
                        order="desc",
                        only_existing=(not is_mock),
                        limit=200,
                    )
                    candidates.sort(key=lambda c: (float(c.get("mtime_ts") or 0.0), int(c.get("cursor_seq") or 0)))
            else:
                raw_cands = list(
                    self.adapter.find_cached_media(
                        media_types=kind_list,
                        since_ts=eff_since_ts,
                        include_duration=True,
                        exclude_paths=excl_paths,
                        order="asc",
                        limit=120,
                    )
                    or []
                )
                candidates = []
                for c in raw_cands:
                    p_str = str(c.get("path") or "")
                    k = str(c.get("kind") or "file")
                    if not is_mock and (not p_str or not Path(p_str).is_file() or not has_valid_media_magic(Path(p_str), k)):
                        continue
                    candidates.append(dict(c))

            matched_map = match_media_bijective(
                non_fwd_specs,
                candidates,
                duration_tolerance=dur_tol,
                causal_skew_seconds=causal_skew_s,
                preferred_since_ts=pref_since_ts,
            )
            all_non_fwd_matched = len(matched_map) >= len(non_fwd_specs)
            has_forward_specs = any(s["is_forward"] for s in spec_entries)
            forward_satisfied = (not has_forward_specs) or (len(candidates) > len(matched_map) and inflight_cnt == 0)
            inflight_satisfied = (inflight_cnt == 0) or (wait_s <= 0.0)
            all_matches_fresh = (
                pref_since_ts is None
                or all(float(c.get("mtime_ts") or 0.0) >= pref_since_ts for c in matched_map.values())
            )
            settle_satisfied = (
                all_matches_fresh
                or settle_s <= 0.0
                or (time.perf_counter() - loop_start) >= settle_s
            )
            rem = deadline - time.perf_counter()
            if (all_non_fwd_matched and forward_satisfied and inflight_satisfied and settle_satisfied) or rem <= 0:
                break
            time.sleep(min(poll_s, rem))

        # 4. Materialize matched items (1-to-1) + expand forward cards + optional UI fallback
        consumed_paths: set[str] = set(excl_paths)
        matched_by_entry: Dict[int, Dict[str, Any]] = {}
        for local_i, cand in matched_map.items():
            entry_idx = non_fwd_indices[local_i]
            matched_by_entry[entry_idx] = cand
            if cand.get("path"):
                consumed_paths.add(str(cand["path"]))

        result_items: List[Dict[str, Any]] = []
        flat_media: List[Dict[str, Any]] = []
        max_cursor_seen = int(cursor_seq or 0)

        for ei, spec in enumerate(spec_entries):
            idx = spec["msg_index"]
            if ei in matched_by_entry:
                cand = matched_by_entry[ei]
                mat = self._materialize_media_copy(cand, out_dir, source_tag="local_cache_batch")
                if int(cand.get("cursor_seq") or 0) > max_cursor_seen:
                    max_cursor_seen = int(cand["cursor_seq"])
                flat_media.append(mat)
                result_items.append(
                    {
                        "msg_index": idx,
                        "msg_type": spec["msg_type"],
                        "content": spec["content"],
                        "status": "matched",
                        "media": mat,
                    }
                )
            elif spec["is_forward"] and expand_forward:
                fwd_media: List[Dict[str, Any]] = []
                for cand in candidates:
                    cpath = str(cand.get("path") or "")
                    if cpath in consumed_paths:
                        continue
                    consumed_paths.add(cpath)
                    mat = self._materialize_media_copy(cand, out_dir, source_tag="local_cache_forward_batch")
                    if int(cand.get("cursor_seq") or 0) > max_cursor_seen:
                        max_cursor_seen = int(cand["cursor_seq"])
                    fwd_media.append(mat)
                    flat_media.append(mat)
                result_items.append(
                    {
                        "msg_index": idx,
                        "msg_type": spec["msg_type"],
                        "content": spec["content"],
                        "status": "matched" if fwd_media else "pending",
                        "media": fwd_media[0] if fwd_media else None,
                        "media_items": fwd_media,
                    }
                )
            elif allow_ui_fallback:
                # Explicit UI fallback for any uncached row
                try:
                    with self._exec_lock:
                        orig_chat = ""
                        if restore_chat and target:
                            try:
                                orig_chat = self.adapter.get_current_chat()
                            except Exception:
                                orig_chat = ""
                        try:
                            self._ensure_target(target)
                            kw: Dict[str, Any] = {
                                "msg_index": idx,
                                "out_dir": out_dir,
                                "expected_content": spec["content"] or None,
                                "allow_ui_fallback": True,
                            }
                            if since_ts is not None and _supports_kwarg(self.adapter.extract_message_media, "since_ts"):
                                kw["since_ts"] = since_ts
                            if _supports_kwarg(self.adapter.extract_message_media, "exclude_paths"):
                                kw["exclude_paths"] = list(consumed_paths)
                            if _supports_kwarg(self.adapter.extract_message_media, "skip_local_index"):
                                kw["skip_local_index"] = True
                            info = self.adapter.extract_message_media(**kw)
                            if info.get("source_path"):
                                consumed_paths.add(str(info["source_path"]))
                            elif info.get("path"):
                                consumed_paths.add(str(info["path"]))
                            flat_media.append(info)
                            result_items.append(
                                {
                                    "msg_index": idx,
                                    "msg_type": spec["msg_type"],
                                    "content": spec["content"],
                                    "status": "ui_fallback",
                                    "media": info,
                                }
                            )
                        finally:
                            if restore_chat and orig_chat and target and orig_chat != target:
                                try:
                                    self.adapter.switch_chat(orig_chat, exact=True)
                                except Exception:
                                    pass
                except Exception as exc:
                    result_items.append(
                        {
                            "msg_index": idx,
                            "msg_type": spec["msg_type"],
                            "content": spec["content"],
                            "status": "error",
                            "error": str(exc),
                            "media": None,
                        }
                    )
            else:
                result_items.append(
                    {
                        "msg_index": idx,
                        "msg_type": spec["msg_type"],
                        "content": spec["content"],
                        "status": "pending",
                        "media": None,
                    }
                )

        matched_cnt = sum(1 for x in result_items if x["status"] in ("matched", "ui_fallback"))
        pending_cnt = sum(1 for x in result_items if x["status"] == "pending")
        latest_cseq = self.shadow.latest_media_seq() if self.shadow is not None else max_cursor_seen
        last_msg_idx = max((int(s["msg_index"]) for s in spec_entries), default=since_msg_index if since_msg_index is not None else -1)

        return {
            "chat": chat_name,
            "count": len(result_items),
            "matched_count": matched_cnt,
            "pending_count": pending_cnt,
            "inflight_count": inflight_cnt,
            "last_msg_index": last_msg_idx,
            "next_cursor_seq": max_cursor_seen if max_cursor_seen > 0 else latest_cseq,
            "latest_cursor_seq": latest_cseq,
            "items": result_items,
            "media_files": flat_media,
            "source": "plaintext_cache_batch",
        }, f"batch extracted {matched_cnt}/{len(result_items)} msgs ({len(flat_media)} files)"

    # ------------------------------------------------------------------
    # Declarative Domain Handler Registration
    # ------------------------------------------------------------------

    def _register_builtin_handlers(self) -> None:
        self._register_system_handlers()
        self._register_session_handlers()
        self._register_message_read_handlers()
        self._register_message_write_handlers()
        self._register_group_handlers()
        self._register_listener_handlers()
        self._register_shadow_handlers()

    def _register_system_handlers(self) -> None:
        def h_status(_p: Dict[str, Any]) -> tuple[Any, str]:
            st = self.adapter.status()
            return asdict(st), f"connected={st.connected} chat={st.current_chat!r}"

        def h_capabilities(_p: Dict[str, Any]) -> tuple[Any, str]:
            cap = self.adapter.capabilities()
            return asdict(cap), f"{len(cap.capabilities)} actions"

        def h_activate(_p: Dict[str, Any]) -> tuple[Any, str]:
            ok = self.adapter.activate_window()
            return {"ok": ok}, f"activated={ok}"

        def h_minimize(_p: Dict[str, Any]) -> tuple[Any, str]:
            ok = self.adapter.minimize_window()
            return {"ok": ok}, f"minimized={ok}"

        def h_nav_switch(p: Dict[str, Any]) -> tuple[Any, str]:
            tab = p.get("tab")
            if tab is None:
                raise IMAdapterError("tab is required", code="INVALID_PARAMS")
            ok = self.adapter.switch_nav_tab(tab)
            return {"ok": ok, "tab": tab}, f"nav={tab!r} ok={ok}"

        self._handlers.update(
            {
                "system.status": h_status,
                "system.capabilities": h_capabilities,
                "system.window.activate": h_activate,
                "system.window.minimize": h_minimize,
                "system.nav.switch": h_nav_switch,
            }
        )

    def _register_session_handlers(self) -> None:
        def h_current(_p: Dict[str, Any]) -> tuple[Any, str]:
            cur = self.adapter.get_current_chat()
            return {"chat_name": cur}, f"chat={cur!r}"

        def h_list(p: Dict[str, Any]) -> tuple[Any, str]:
            limit, offset = int(p.get("limit", 30)), int(p.get("offset", 0))
            freshness = str(p.get("freshness", "auto")).lower()
            if self.shadow and freshness == "cache":
                items = self.shadow.list_sessions(limit=limit, offset=offset)
                self.shadow.record_cache_hit()
                return items, f"{len(items)} sessions (cache)"
            if (
                self.shadow
                and freshness == "auto"
                and offset == 0
                and self.syncer
                and limit <= self.syncer.top_sessions
                and self.syncer.is_mtime_clean()
            ):
                items = self.shadow.list_sessions(limit=limit, offset=0)
                if items:
                    self.shadow.record_cache_hit()
                    return items, f"{len(items)} sessions (shadow-fresh)"
            items = [asdict(s) for s in self.adapter.list_sessions(limit=limit, offset=offset)]
            if self.shadow:
                self.shadow.record_live_fetch()
                if items:
                    self.shadow.upsert_sessions(items, is_top_slice=(offset == 0))
            return items, f"{len(items)} sessions"

        def h_unread_list(p: Dict[str, Any]) -> tuple[Any, str]:
            limit = int(p.get("limit", 50))
            include_muted = bool(p.get("include_muted", True))
            freshness = str(p.get("freshness", "auto")).lower()
            if self.shadow and freshness == "cache":
                items = self.shadow.list_unread_sessions(limit=limit, include_muted=include_muted)
                self.shadow.record_cache_hit()
                return items, f"{len(items)} unread sessions (cache)"
            if (
                self.shadow
                and freshness == "auto"
                and self.syncer
                and limit <= self.syncer.top_sessions
                and self.syncer.is_mtime_clean()
                and self.shadow.has_sessions()
            ):
                items = self.shadow.list_unread_sessions(limit=limit, include_muted=include_muted)
                self.shadow.record_cache_hit()
                return items, f"{len(items)} unread sessions (shadow-fresh)"
            items = [asdict(s) for s in self.adapter.list_unread_sessions(limit=limit, include_muted=include_muted)]
            if self.shadow:
                self.shadow.record_live_fetch()
            return items, f"{len(items)} unread sessions"

        def h_scroll(p: Dict[str, Any]) -> tuple[Any, str]:
            direction = str(p.get("direction", "down"))
            steps = int(p.get("steps", 5))
            ok = self.adapter.scroll_sessions(direction=direction, steps=steps)
            return {"ok": ok, "direction": direction, "steps": steps}, f"scroll {direction} x{steps}"

        def h_switch(p: Dict[str, Any]) -> tuple[Any, str]:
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

        def h_search(p: Dict[str, Any]) -> tuple[Any, str]:
            keyword = str(p.get("keyword", "")).strip()
            if not keyword:
                raise IMAdapterError("keyword is required", code="INVALID_PARAMS")
            auto_open = bool(p.get("auto_open", False))
            res = self.adapter.search_sessions(keyword=keyword, auto_open=auto_open)
            return {"keyword": keyword, "results": res}, f"{len(res)} results for {keyword!r}"

        def h_search_clear(_p: Dict[str, Any]) -> tuple[Any, str]:
            ok = self.adapter.clear_search()
            return {"ok": ok}, "search cleared"

        def h_pin(p: Dict[str, Any]) -> tuple[Any, str]:
            target = str(p.get("target", "")).strip()
            pinned = bool(p.get("pinned", True))
            ok = self.adapter.pin_session(target=target, pinned=pinned)
            if ok and self.shadow:
                self.shadow.mark_pinned(target, pinned)
                self._wake_shadow()
            return {"ok": ok, "target": target, "pinned": pinned}, f"pin={pinned} {target!r}"

        def h_mute(p: Dict[str, Any]) -> tuple[Any, str]:
            target = str(p.get("target", "")).strip()
            muted = bool(p.get("muted", True))
            ok = self.adapter.mute_session(target=target, muted=muted)
            return {"ok": ok, "target": target, "muted": muted}, f"mute={muted} {target!r}"

        def h_mark_read(p: Dict[str, Any]) -> tuple[Any, str]:
            target = str(p.get("target", "")).strip()
            read = bool(p.get("read", True))
            ok = self.adapter.mark_session_read(target=target, read=read)
            return {"ok": ok, "target": target, "read": read}, f"read={read} {target!r}"

        def h_digest(p: Dict[str, Any]) -> tuple[Any, str]:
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
            return {
                "unread_count": len(digests),
                "restored_chat": original_chat if restore_chat else "",
                "chats": digests,
            }, f"digested {len(digests)} unread chats"

        self._handlers.update(
            {
                "session.current": h_current,
                "session.list": h_list,
                "session.unread.list": h_unread_list,
                "session.scroll": h_scroll,
                "session.switch": h_switch,
                "session.search": h_search,
                "session.search.clear": h_search_clear,
                "session.pin": h_pin,
                "session.mute": h_mute,
                "session.mark_read": h_mark_read,
                "session.digest": h_digest,
            }
        )

    def _register_message_read_handlers(self) -> None:
        def h_msg_list(p: Dict[str, Any]) -> tuple[Any, str]:
            target = p.get("target") or None
            limit = int(p.get("limit", 30))
            freshness = str(p.get("freshness", "auto")).lower()
            if self.shadow and freshness == "cache":
                chat_name = target or (self.syncer.last_active_chat if self.syncer else "") or self.adapter.get_current_chat()
                cached = self.shadow.get_messages(chat_name, limit=limit)
                self.shadow.record_cache_hit()
                return {"chat": chat_name, "messages": cached, "source": "shadow"}, f"{len(cached)} msgs (cache)"
            if (
                self.shadow
                and freshness == "auto"
                and self.syncer
                and self.syncer.is_mtime_clean()
            ):
                chat_name = target or self.syncer.last_active_chat or self.adapter.get_current_chat()
                max_age = max(18.0, self.syncer.quiet_heartbeat_s + 5.0)
                if chat_name and self.shadow.is_chat_fresh(chat_name, max_age_s=max_age):
                    cached = self.shadow.get_messages(chat_name, limit=limit)
                    if cached:
                        self.shadow.record_cache_hit()
                        return {"chat": chat_name, "messages": cached, "source": "shadow-fresh"}, f"{len(cached)} msgs (shadow-fresh)"
            msgs = [asdict(m) for m in self.adapter.get_messages(target=target, limit=limit)]
            cur = self.adapter.get_current_chat()
            if self.shadow:
                self.shadow.record_live_fetch()
                if cur or target:
                    self.shadow.replace_chat_messages(cur or target, msgs, mark_clean=True)
            return {"chat": cur, "messages": msgs}, f"{len(msgs)} msgs from {cur!r}"

        def h_msg_list_since(p: Dict[str, Any]) -> tuple[Any, str]:
            target = p.get("target") or None
            days = float(p.get("days", 7.0))
            max_pages = int(p.get("max_pages", 8))
            limit = int(p.get("limit", 200))
            restore_chat = bool(p.get("restore_chat", False))
            freshness = str(p.get("freshness", "auto")).lower()
            now = datetime.now()
            cutoff = now - timedelta(days=days)

            # Fast zero-AX Shadow SQLite path when cached history already covers the requested window
            if self.shadow and freshness == "cache":
                chat_name = target or (self.syncer.last_active_chat if self.syncer else "") or self.adapter.get_current_chat()
                filtered, covers = self.shadow.get_messages_since(chat_name, cutoff, now=now, limit=limit)
                self.shadow.record_cache_hit()
                return {
                    "chat": chat_name,
                    "days": days,
                    "cutoff_iso": cutoff.isoformat(timespec="seconds"),
                    "pages_scrolled": 0,
                    "reached_cutoff": covers,
                    "total_scanned": len(filtered),
                    "source": "shadow",
                    "messages": filtered,
                }, f"{len(filtered)} msgs in last {days}d (cache)"

            if self.shadow and freshness == "auto" and self.syncer and self.syncer.is_mtime_clean():
                chat_name = target or self.syncer.last_active_chat
                max_age = max(18.0, self.syncer.quiet_heartbeat_s + 5.0)
                if chat_name and self.shadow.is_chat_fresh(chat_name, max_age_s=max_age):
                    filtered, covers = self.shadow.get_messages_since(chat_name, cutoff, now=now, limit=limit)
                    if filtered and covers:
                        self.shadow.record_cache_hit()
                        return {
                            "chat": chat_name,
                            "days": days,
                            "cutoff_iso": cutoff.isoformat(timespec="seconds"),
                            "pages_scrolled": 0,
                            "reached_cutoff": True,
                            "total_scanned": len(filtered),
                            "source": "shadow-fresh",
                            "messages": filtered,
                        }, f"{len(filtered)} msgs in last {days}d (shadow-fresh)"

            original_chat = ""
            if restore_chat:
                try:
                    original_chat = self.adapter.get_current_chat()
                except Exception:
                    original_chat = ""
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
                msg_dicts = [asdict(m) for m in msgs]
                if self.shadow:
                    self.shadow.record_live_fetch()
                    if cur_chat and msg_dicts:
                        self.shadow.replace_chat_messages(cur_chat, msg_dicts, mark_clean=True)
                filtered = []
                last_dt: Optional[datetime] = None
                for m_obj, m_dict in zip(msgs, msg_dicts):
                    if m_obj.time:
                        dt = parse_wecom_timestamp(m_obj.time, now=now)
                        if dt is not None:
                            last_dt = dt
                    if last_dt is None or last_dt >= cutoff:
                        filtered.append(m_dict)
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

        def h_load_more(p: Dict[str, Any]) -> tuple[Any, str]:
            self._ensure_target(p.get("target") or None)
            pages = int(p.get("pages", 1))
            limit = int(p.get("limit", 60))
            msgs = [asdict(m) for m in self.adapter.load_more_history(pages=pages, limit=limit)]
            cur = self.adapter.get_current_chat()
            if self.shadow and cur and msgs:
                self.shadow.replace_chat_messages(cur, msgs, mark_clean=True)
            return {"chat": cur, "messages": msgs}, f"loaded {len(msgs)} msgs ({pages}p)"

        def h_scroll_bottom(p: Dict[str, Any]) -> tuple[Any, str]:
            self._ensure_target(p.get("target") or None)
            ok = self.adapter.scroll_messages_bottom()
            return {"ok": ok}, "scrolled to bottom"

        def h_copy_text(p: Dict[str, Any]) -> tuple[Any, str]:
            self._ensure_target(p.get("target") or None)
            idx = int(p["msg_index"])
            text = self.adapter.copy_message_text(msg_index=idx)
            return {"msg_index": idx, "text": text}, f"copied {len(text)} chars"

        def h_voice_transcribe(p: Dict[str, Any]) -> tuple[Any, str]:
            self._ensure_target(p.get("target") or None)
            idx = int(p["msg_index"])
            kwargs: Dict[str, Any] = {"msg_index": idx}
            if p.get("since_ts") is not None and _supports_kwarg(self.adapter.transcribe_voice_message, "since_ts"):
                kwargs["since_ts"] = float(p["since_ts"])
            if p.get("prefer_offline") and _supports_kwarg(self.adapter.transcribe_voice_message, "prefer_offline"):
                kwargs["prefer_offline"] = bool(p["prefer_offline"])
            text = self.adapter.transcribe_voice_message(**kwargs)
            if self.shadow:
                self.shadow.save_transcript(self.adapter.get_current_chat(), idx, text)
            return {"msg_index": idx, "text": text}, f"transcribed {len(text)} chars"

        def h_voice_transcribe_batch(p: Dict[str, Any]) -> tuple[Any, str]:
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

        def h_media_open(p: Dict[str, Any]) -> tuple[Any, str]:
            self._ensure_target(p.get("target") or None)
            idx = int(p["msg_index"])
            ok = self.adapter.open_message_media(msg_index=idx)
            return {"ok": ok, "msg_index": idx}, f"opened media row {idx}"

        def h_media_extract(p: Dict[str, Any]) -> tuple[Any, str]:
            target = p.get("target") or None
            restore_chat = bool(p.get("restore_chat", False))
            allow_ui_fallback = bool(p.get("allow_ui_fallback", True))
            since_ts = float(p["since_ts"]) if p.get("since_ts") is not None else None
            exclude_paths = [str(x).strip() for x in (p.get("exclude_paths") or []) if str(x).strip()] or None
            idx = int(p["msg_index"])
            out_dir = str(p.get("out_dir") or (Path.home() / ".wecom-agent" / "extracted_media"))
            expected = str(p["expected_content"]) if p.get("expected_content") else None

            # Infer expected_content from Shadow SQLite when omitted so we can still hit disk cache without switching chats!
            if not expected and self.shadow is not None:
                lookup_chat = target or (self.syncer.last_active_chat if self.syncer else "")
                if lookup_chat:
                    try:
                        for m in self.shadow.get_messages(lookup_chat, limit=200):
                            if int(m.get("index", -1)) == idx and m.get("content"):
                                expected = str(m["content"])
                                break
                    except Exception:
                        pass

            # Strict silent disk fast path: avoid even switching chats when expected_content resolves on disk
            if expected and hasattr(self.adapter, "_try_extract_from_local_index"):
                try:
                    fast_kw: Dict[str, Any] = {"since_ts": since_ts}
                    if exclude_paths and _supports_kwarg(self.adapter._try_extract_from_local_index, "exclude_paths"):  # type: ignore[attr-defined]
                        fast_kw["exclude_paths"] = exclude_paths
                    fast = self.adapter._try_extract_from_local_index(expected, out_dir, **fast_kw)  # type: ignore[attr-defined]
                    if fast is not None:
                        result = {"chat": target or "", "msg_index": idx, **fast}
                        return result, f"extracted {fast.get('kind', 'media')} (cache) -> {fast.get('filename') or fast.get('path', '')}"
                except Exception:
                    pass

            original_chat = ""
            if restore_chat:
                try:
                    original_chat = self.adapter.get_current_chat()
                except Exception:
                    original_chat = ""
            try:
                cur_chat = target or ""
                if allow_ui_fallback or not expected:
                    cur_chat = self._ensure_target(target)
                kwargs: Dict[str, Any] = {"msg_index": idx, "out_dir": out_dir}
                if expected and _supports_kwarg(self.adapter.extract_message_media, "expected_content"):
                    kwargs["expected_content"] = expected
                if _supports_kwarg(self.adapter.extract_message_media, "allow_ui_fallback"):
                    kwargs["allow_ui_fallback"] = allow_ui_fallback
                if since_ts is not None and _supports_kwarg(self.adapter.extract_message_media, "since_ts"):
                    kwargs["since_ts"] = since_ts
                if exclude_paths and _supports_kwarg(self.adapter.extract_message_media, "exclude_paths"):
                    kwargs["exclude_paths"] = exclude_paths
                info = self.adapter.extract_message_media(**kwargs)
                result = {"chat": cur_chat, "msg_index": idx, **info}
                return result, f"extracted {info.get('kind', 'media')} -> {info.get('filename') or info.get('path', '')}"
            finally:
                if restore_chat and original_chat and original_chat != target:
                    try:
                        self.adapter.switch_chat(original_chat, exact=True)
                    except Exception:
                        pass

        def h_msg_filter(p: Dict[str, Any]) -> tuple[Any, str]:
            limit = int(p.get("limit", 50))
            res_data, _ = h_msg_list(
                {
                    "target": p.get("target"),
                    "limit": max(limit, 120),
                    "freshness": p.get("freshness", "auto"),
                }
            )
            chat_name = res_data.get("chat", "")
            raw_msgs = res_data.get("messages") or []
            msg_types = {str(x).lower() for x in (p.get("msg_types") or []) if str(x).strip()} or None
            file_types = {str(x).lower() for x in (p.get("file_types") or []) if str(x).strip()} or None
            sender_f = str(p.get("sender") or "").strip() or None
            text_f = str(p.get("contains_text") or "").strip() or None
            is_self_f = p.get("is_self")
            matched = [
                m
                for m in raw_msgs
                if self._msg_matches_filter(
                    m,
                    msg_types=msg_types,
                    file_types=file_types,
                    sender=sender_f,
                    contains_text=text_f,
                    is_self=is_self_f,
                )
            ][-limit:]
            return {
                "chat": chat_name,
                "count": len(matched),
                "total_scanned": len(raw_msgs),
                "messages": matched,
            }, f"{len(matched)}/{len(raw_msgs)} matched in {chat_name!r}"

        def h_msg_export(p: Dict[str, Any]) -> tuple[Any, str]:
            fmt = str(p.get("format", "markdown")).lower()
            limit = int(p.get("limit", 100))
            out_path = str(p.get("out_path") or "").strip()
            res_data, _ = h_msg_list(
                {
                    "target": p.get("target"),
                    "limit": limit,
                    "freshness": p.get("freshness", "auto"),
                }
            )
            chat_name = res_data.get("chat", "")
            msgs = res_data.get("messages") or []
            if fmt == "json":
                rendered = json.dumps({"chat": chat_name, "count": len(msgs), "messages": msgs}, ensure_ascii=False, indent=2)
            else:
                lines = [f"# {chat_name}", f"> Exported {len(msgs)} messages", ""]
                for m in msgs:
                    ts = f" ({m['time']})" if m.get("time") else ""
                    if m.get("msg_type") == "system":
                        lines.append(f"- *[系統{ts}]* {m.get('content', '')}")
                        continue
                    who = "我" if m.get("is_self") else (m.get("sender") or chat_name or "對方")
                    body = str(m.get("content") or "")
                    q = m.get("quote")
                    if isinstance(q, dict) and q.get("text"):
                        lines.append(f"- **{who}**{ts} [#{m.get('index')}]:")
                        lines.append(f"  > {q.get('author', '')} {q.get('text', '')}".strip())
                        lines.append(f"  {body}")
                    else:
                        lines.append(f"- **{who}**{ts} [#{m.get('index')}]: {body}")
                    if m.get("_transcript"):
                        lines.append(f"  - 語音轉文字：{m['_transcript']}")
                    rxs = m.get("reactions") or []
                    if rxs:
                        labels = ", ".join(str(r.get("label", "")) for r in rxs if isinstance(r, dict) and r.get("label"))
                        if labels:
                            lines.append(f"  - 回應：{labels}")
                rendered = "\n".join(lines) + "\n"
            saved_path = ""
            if out_path:
                dest = Path(out_path).expanduser().resolve()
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(rendered, encoding="utf-8")
                saved_path = str(dest)
            return {
                "chat": chat_name,
                "format": fmt,
                "count": len(msgs),
                "saved_path": saved_path,
                "content": rendered if not saved_path else rendered[:4000],
            }, f"exported {len(msgs)} msgs ({fmt})"

        self._handlers.update(
            {
                "message.list": h_msg_list,
                "message.filter": h_msg_filter,
                "message.export": h_msg_export,
                "message.list_since": h_msg_list_since,
                "message.history.load_more": h_load_more,
                "message.scroll_bottom": h_scroll_bottom,
                "message.copy_text": h_copy_text,
                "message.voice.transcribe": h_voice_transcribe,
                "message.voice.transcribe_batch": h_voice_transcribe_batch,
                "message.media.open": h_media_open,
                "message.media.extract": h_media_extract,
                "message.media.extract_batch": self._handle_media_extract_batch_nonblocking,
            }
        )

    def _register_message_write_handlers(self) -> None:
        def h_draft_get(p: Dict[str, Any]) -> tuple[Any, str]:
            draft = self.adapter.get_draft(target=p.get("target") or None)
            return {"draft": draft}, f"len={len(draft)}"

        def h_draft_set(p: Dict[str, Any]) -> tuple[Any, str]:
            content = str(p.get("content", ""))
            ok = self.adapter.set_draft(content=content, target=p.get("target") or None)
            return {"ok": ok, "draft": content}, f"draft len={len(content)}"

        def _with_restore_chat(target: Optional[str], restore_chat: bool, fn: Callable[[], tuple[Any, str]]) -> tuple[Any, str]:
            original_chat = ""
            if restore_chat and target:
                try:
                    original_chat = self.adapter.get_current_chat()
                except Exception:
                    original_chat = ""
            try:
                return fn()
            finally:
                if restore_chat and original_chat and original_chat != target:
                    try:
                        self.adapter.switch_chat(original_chat, exact=True)
                    except Exception:
                        pass

        def h_send(p: Dict[str, Any]) -> tuple[Any, str]:
            content = str(p.get("content", ""))
            if not content:
                raise IMAdapterError("content is required", code="INVALID_PARAMS")
            dry_run = bool(p.get("dry_run", False))
            restore_chat = bool(p.get("restore_chat", False))
            target = p.get("target") or None

            def _do() -> tuple[Any, str]:
                actual = self._prepare_write_target("message.send", target, dry_run=dry_run)
                res = self.adapter.send_message(content=content, target=actual, dry_run=dry_run)
                if not res.dry_run:
                    self._wake_shadow(res.target)
                return asdict(res), f"{'DRY_RUN' if res.dry_run else 'SENT'} -> {res.target!r}"

            return _with_restore_chat(target, restore_chat, _do)

        def h_send_at(p: Dict[str, Any]) -> tuple[Any, str]:
            content = str(p.get("content", ""))
            at_members = list(p.get("at_members") or [])
            if not at_members:
                raise IMAdapterError("at_members is required", code="INVALID_PARAMS")
            dry_run = bool(p.get("dry_run", False))
            restore_chat = bool(p.get("restore_chat", False))
            fallback_plain_text = bool(p.get("fallback_plain_text", False))
            target = p.get("target") or None

            def _do() -> tuple[Any, str]:
                actual = self._prepare_write_target("message.send_at", target, dry_run=dry_run)
                kwargs: Dict[str, Any] = {
                    "content": content,
                    "at_members": at_members,
                    "target": actual,
                    "dry_run": dry_run,
                }
                if fallback_plain_text and _supports_kwarg(self.adapter.send_at_message, "fallback_plain_text"):
                    kwargs["fallback_plain_text"] = True
                res = self.adapter.send_at_message(**kwargs)
                if not res.dry_run:
                    self._wake_shadow(res.target)
                return asdict(res), f"AT {at_members} -> {res.target!r}"

            return _with_restore_chat(target, restore_chat, _do)

        def h_send_image(p: Dict[str, Any]) -> tuple[Any, str]:
            image_path = str(p.get("image_path", "")).strip()
            if not image_path:
                raise IMAdapterError("image_path is required", code="INVALID_PARAMS")
            dry_run = bool(p.get("dry_run", False))
            restore_chat = bool(p.get("restore_chat", False))
            target = p.get("target") or None

            def _do() -> tuple[Any, str]:
                actual = self._prepare_write_target("message.send_image", target, dry_run=dry_run)
                res = self.adapter.send_image(image_path=image_path, target=actual, dry_run=dry_run)
                if not res.dry_run:
                    self._wake_shadow(res.target)
                return asdict(res), f"{'DRY_RUN ' if res.dry_run else ''}IMG -> {res.target!r}"

            return _with_restore_chat(target, restore_chat, _do)

        def h_send_files(p: Dict[str, Any]) -> tuple[Any, str]:
            filepaths = list(p.get("filepaths") or [])
            if not filepaths:
                raise IMAdapterError("filepaths is required", code="INVALID_PARAMS")
            dry_run = bool(p.get("dry_run", False))
            restore_chat = bool(p.get("restore_chat", False))
            target = p.get("target") or None

            def _do() -> tuple[Any, str]:
                actual = self._prepare_write_target("message.send_files", target, dry_run=dry_run)
                res = self.adapter.send_files(filepaths=filepaths, target=actual, dry_run=dry_run)
                if not res.dry_run:
                    self._wake_shadow(res.target)
                return asdict(res), f"{'DRY_RUN ' if res.dry_run else ''}FILES({len(filepaths)}) -> {res.target!r}"

            return _with_restore_chat(target, restore_chat, _do)

        def h_quote_reply(p: Dict[str, Any]) -> tuple[Any, str]:
            dry_run = bool(p.get("dry_run", False))
            restore_chat = bool(p.get("restore_chat", False))
            target = p.get("target") or None
            idx = int(p["msg_index"])
            content = str(p.get("content", ""))
            if not content:
                raise IMAdapterError("content is required", code="INVALID_PARAMS")

            def _do() -> tuple[Any, str]:
                self._prepare_write_target("message.quote_reply", target, dry_run=dry_run)
                kwargs: Dict[str, Any] = {"msg_index": idx, "content": content, "dry_run": dry_run}
                if p.get("expected_content") and _supports_kwarg(self.adapter.quote_reply, "expected_content"):
                    kwargs["expected_content"] = str(p["expected_content"])
                res = self.adapter.quote_reply(**kwargs)
                if not res.dry_run:
                    self._wake_shadow(res.target)
                return asdict(res), f"QUOTE[{idx}] -> {res.target!r}"

            return _with_restore_chat(target, restore_chat, _do)

        def h_forward(p: Dict[str, Any]) -> tuple[Any, str]:
            target = p.get("target") or None
            restore_chat = bool(p.get("restore_chat", False))
            idx = int(p["msg_index"])
            targets = list(p.get("targets") or [])
            if not targets:
                raise IMAdapterError("targets is required", code="INVALID_PARAMS")
            dry_run = bool(p.get("dry_run", False))

            def _do() -> tuple[Any, str]:
                if target:
                    self._ensure_target(target, exact=True)
                kwargs: Dict[str, Any] = {"msg_index": idx, "targets": targets, "dry_run": dry_run}
                if p.get("expected_content") and _supports_kwarg(self.adapter.forward_message, "expected_content"):
                    kwargs["expected_content"] = str(p["expected_content"])
                res = self.adapter.forward_message(**kwargs)
                return asdict(res), f"FORWARD[{idx}] -> {targets}"

            return _with_restore_chat(target, restore_chat, _do)

        def h_recall(p: Dict[str, Any]) -> tuple[Any, str]:
            target = p.get("target") or None
            if target:
                self._ensure_target(target, exact=True)
            idx = int(p["msg_index"])
            kwargs: Dict[str, Any] = {"msg_index": idx, "confirm": bool(p.get("confirm", False))}
            if p.get("expected_content") and _supports_kwarg(self.adapter.recall_message, "expected_content"):
                kwargs["expected_content"] = str(p["expected_content"])
            ok = self.adapter.recall_message(**kwargs)
            if ok:
                self._wake_shadow(self.adapter.get_current_chat())
            return {"ok": ok, "msg_index": idx}, f"recalled[{idx}]={ok}"

        self._handlers.update(
            {
                "message.draft.get": h_draft_get,
                "message.draft.set": h_draft_set,
                "message.send": h_send,
                "message.send_at": h_send_at,
                "message.send_image": h_send_image,
                "message.send_files": h_send_files,
                "message.quote_reply": h_quote_reply,
                "message.forward": h_forward,
                "message.recall": h_recall,
            }
        )

    def _register_group_handlers(self) -> None:
        def h_members(p: Dict[str, Any]) -> tuple[Any, str]:
            members = [asdict(m) for m in self.adapter.list_group_members(target=p.get("target") or None, limit=int(p.get("limit", 100)))]
            return {"chat": self.adapter.get_current_chat(), "members": members}, f"{len(members)} members"

        def h_announcement(p: Dict[str, Any]) -> tuple[Any, str]:
            text = self.adapter.get_group_announcement(target=p.get("target") or None)
            return {"chat": self.adapter.get_current_chat(), "announcement": text}, f"len={len(text)}"

        self._handlers.update(
            {
                "group.members.list": h_members,
                "group.announcement.get": h_announcement,
            }
        )

    def _register_listener_handlers(self) -> None:
        def h_list(_p: Dict[str, Any]) -> tuple[Any, str]:
            st = self.adapter.status()
            mode, filter_mute = self.adapter.get_listen_mode()
            return {"listening": st.listening, "mode": mode, "filter_mute": filter_mute, "listeners": st.listeners}, f"listening={st.listening} mode={mode}"

        def h_mode_set(p: Dict[str, Any]) -> tuple[Any, str]:
            mode = str(p.get("mode", "whitelist"))
            filter_mute = bool(p.get("filter_mute", True))
            self.adapter.set_listen_mode(mode=mode, filter_mute=filter_mute)
            return {"mode": mode, "filter_mute": filter_mute}, f"mode={mode} filter_mute={filter_mute}"

        def h_add(p: Dict[str, Any]) -> tuple[Any, str]:
            target = str(p.get("target", "")).strip()
            if not target:
                raise IMAdapterError("target is required", code="INVALID_PARAMS")
            self.adapter.add_listener(target, self.events.publish)
            return {"listeners": self.adapter.list_listeners()}, f"added {target!r}"

        def h_remove(p: Dict[str, Any]) -> tuple[Any, str]:
            target = str(p.get("target", "")).strip()
            self.adapter.remove_listener(target)
            return {"listeners": self.adapter.list_listeners()}, f"removed {target!r}"

        def h_start(p: Dict[str, Any]) -> tuple[Any, str]:
            interval = float(p.get("interval", 1.5))
            self.adapter.start_listening(interval=interval)
            return {"listening": True, "interval": interval}, f"started ({interval}s)"

        def h_stop(_p: Dict[str, Any]) -> tuple[Any, str]:
            self.adapter.stop_listening()
            return {"listening": False}, "stopped"

        self._handlers.update(
            {
                "listener.list": h_list,
                "listener.mode.set": h_mode_set,
                "listener.add": h_add,
                "listener.remove": h_remove,
                "listener.start": h_start,
                "listener.stop": h_stop,
            }
        )

    def _register_shadow_handlers(self) -> None:
        def h_shadow_status(_p: Dict[str, Any]) -> tuple[Any, str]:
            if self.syncer:
                st = self.syncer.status()
            elif self.shadow:
                st = {"running": False, "store": self.shadow.stats()}
            else:
                st = {"running": False, "store": None}
            if hasattr(self.adapter, "plaintext_index_stats"):
                try:
                    pi = self.adapter.plaintext_index_stats()
                    if pi:
                        st["plaintext_index"] = pi
                except Exception:
                    pass
            s_cnt = (st.get("store") or {}).get("sessions", 0)
            m_cnt = (st.get("store") or {}).get("messages", 0)
            return st, f"shadow running={st.get('running')} sessions={s_cnt} msgs={m_cnt}"

        def h_shadow_search(p: Dict[str, Any]) -> tuple[Any, str]:
            q = str(p.get("query", "")).strip()
            if not q:
                raise IMAdapterError("query is required", code="INVALID_PARAMS")
            chat = p.get("chat") or None
            limit = int(p.get("limit", 30))
            hydrate_if_empty = bool(p.get("hydrate_if_empty", False))
            hits = self.shadow.search_messages(q, chat=chat, limit=limit) if self.shadow else []
            if self.shadow:
                self.shadow.record_cache_hit()
            hydrated = False
            if not hits and hydrate_if_empty and chat and self.shadow:
                orig = ""
                try:
                    orig = self.adapter.get_current_chat()
                except Exception:
                    orig = ""
                try:
                    if self.adapter.switch_chat(chat, exact=True):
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
            indexed_convs: List[Dict[str, Any]] = []
            if hasattr(self.adapter, "search_plaintext_conversations"):
                try:
                    indexed_convs = list(self.adapter.search_plaintext_conversations(keyword=q, limit=min(10, limit)) or [])
                except Exception:
                    indexed_convs = []
            payload: Dict[str, Any] = {
                "query": q,
                "chat": chat,
                "hydrated": hydrated,
                "count": len(hits),
                "results": hits,
            }
            if indexed_convs:
                payload["indexed_conversations"] = indexed_convs
            return payload, f"{len(hits)} hits for {q!r}"

        def h_media_cache_list(p: Dict[str, Any]) -> tuple[Any, str]:
            media_types = [str(x).strip().lower() for x in (p.get("media_types") or []) if str(x).strip()] or None
            filename = str(p.get("filename") or "").strip() or None
            ext = str(p.get("ext") or "").strip() or None
            since_ts = float(p["since_ts"]) if p.get("since_ts") is not None else None
            cursor_seq = int(p["cursor_seq"]) if p.get("cursor_seq") is not None else None
            exclude_paths = [str(x).strip() for x in (p.get("exclude_paths") or []) if str(x).strip()] or None
            order = str(p.get("order") or ("asc" if cursor_seq is not None else "desc")).lower()
            min_size = max(0, int(p.get("min_size", 0) or 0))
            max_size = int(p["max_size"]) if p.get("max_size") is not None else None
            include_duration = bool(p.get("include_duration", False))
            limit = max(1, min(200, int(p.get("limit", 20) or 20)))

            watcher = self._get_media_watcher()
            is_mock = str(getattr(self.adapter, "adapter_id", "")) == "mock"
            if watcher is not None:
                try:
                    watcher.scan_once(
                        media_types=media_types,
                        since_ts=since_ts if (cursor_seq is None and since_ts is not None) else 0.0,
                        stable_seconds=0.0,
                        emit_events=False,
                        limit=max(limit * 2, 60),
                    )
                except Exception:
                    pass

            if self.shadow is not None and cursor_seq is not None:
                items = self.shadow.list_media_ledger(
                    cursor_seq=cursor_seq,
                    media_types=media_types,
                    filename=filename,
                    ext=ext,
                    min_size=min_size,
                    max_size=max_size,
                    since_ts=since_ts,
                    exclude_paths=exclude_paths,
                    order=order,
                    only_existing=(not is_mock),
                    limit=limit,
                )
            else:
                find_kw: Dict[str, Any] = {
                    "media_types": media_types,
                    "filename": filename,
                    "ext": ext,
                    "min_size": min_size,
                    "max_size": max_size,
                    "since_ts": since_ts,
                    "include_duration": include_duration,
                    "limit": limit,
                }
                if exclude_paths and _supports_kwarg(self.adapter.find_cached_media, "exclude_paths"):
                    find_kw["exclude_paths"] = exclude_paths
                if _supports_kwarg(self.adapter.find_cached_media, "order"):
                    find_kw["order"] = order
                items = list(self.adapter.find_cached_media(**find_kw) or [])
                if self.shadow is not None:
                    for it in items:
                        if "cursor_seq" not in it:
                            seq, _ = self.shadow.record_media_ready(it)
                            if seq > 0:
                                it["cursor_seq"] = seq

            latest_cseq = self.shadow.latest_media_seq() if self.shadow is not None else 0
            next_cseq = max((int(it.get("cursor_seq") or 0) for it in items), default=int(cursor_seq or latest_cseq))
            return {
                "count": len(items),
                "latest_cursor_seq": latest_cseq,
                "next_cursor_seq": next_cseq,
                "media": items,
                "source": "plaintext_cache",
            }, f"{len(items)} cached media items (seq={latest_cseq})"

        def h_media_cache_wait(p: Dict[str, Any]) -> tuple[Any, str]:
            media_types = [str(x).strip().lower() for x in (p.get("media_types") or []) if str(x).strip()] or None
            filename = str(p.get("filename") or "").strip() or None
            ext = str(p.get("ext") or "").strip() or None
            since_ts = float(p["since_ts"]) if p.get("since_ts") is not None else None
            cursor_seq = int(p["cursor_seq"]) if p.get("cursor_seq") is not None else None
            exclude_paths = [str(x).strip() for x in (p.get("exclude_paths") or []) if str(x).strip()] or None
            duration_s = float(p["duration_seconds"]) if p.get("duration_seconds") is not None else None
            dur_tol = float(p.get("duration_tolerance", 2.5) or 2.5)
            min_size = max(1, int(p.get("min_size", 1) or 1))
            wait_s = max(0.0, min(120.0, float(p.get("wait_seconds", 15.0) or 0.0)))
            poll_s = max(0.05, min(5.0, float(p.get("poll_interval", 0.5) or 0.5)))
            stable_s = max(0.0, min(5.0, float(p.get("stable_seconds", 0.6) or 0.0)))
            max_items = max(1, min(50, int(p.get("max_items", 1) or 1)))
            settle_win_s = max(0.0, min(15.0, float(p.get("settle_window_seconds", 0.0) or 0.0)))
            copy_to_dir = str(p.get("copy_to_dir") or "").strip() or None

            # Ledger-backed FIFO zero-loss queue when ShadowStore is enabled (handles bursts & out-of-order downloads!)
            watcher = self._get_media_watcher()
            if self.shadow is not None and watcher is not None:
                is_mock = str(getattr(self.adapter, "adapter_id", "")) == "mock"
                eff_since = since_ts if since_ts is not None else (None if cursor_seq is not None else (time.time() - 5.0))
                deadline = time.perf_counter() + wait_s
                first_ready_mono: Optional[float] = None
                need_dur = duration_s is not None and duration_s > 0
                inflight_cnt = 0

                def _materialize_list(batch_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
                    if not copy_to_dir:
                        return [dict(x) for x in batch_items]
                    return [self._materialize_media_copy(x, copy_to_dir, source_tag="plaintext_cache") for x in batch_items]

                while True:
                    scan_res = watcher.scan_once(
                        media_types=media_types,
                        since_ts=eff_since if (cursor_seq is None and eff_since is not None) else None,
                        stable_seconds=stable_s,
                        emit_events=True,
                        limit=max(80, max_items * 2),
                    )
                    inflight_cnt = int(scan_res.get("inflight_count") or 0)
                    cands = self.shadow.list_media_ledger(
                        cursor_seq=cursor_seq or 0,
                        media_types=media_types,
                        filename=filename,
                        ext=ext,
                        min_size=min_size,
                        since_ts=eff_since if cursor_seq is None else since_ts,
                        exclude_paths=exclude_paths,
                        order="asc",
                        only_existing=(not is_mock),
                        limit=max(50, max_items * 2),
                    )
                    matched: List[Dict[str, Any]] = []
                    for item in cands:
                        if need_dur:
                            dur = item.get("duration_seconds")
                            if dur is None or abs(float(dur) - float(duration_s)) > dur_tol:
                                continue
                        matched.append(item)

                    now_mono = time.perf_counter()
                    if matched:
                        if first_ready_mono is None:
                            first_ready_mono = now_mono
                        settle_done = (settle_win_s <= 0.0) or ((now_mono - first_ready_mono) >= settle_win_s)
                        if len(matched) >= max_items or settle_done:
                            batch = _materialize_list(matched[:max_items])
                            next_cseq = max(int(x.get("cursor_seq") or 0) for x in batch)
                            latest_cseq = self.shadow.latest_media_seq()
                            fname = str(batch[0].get("filename") or "")
                            return {
                                "found": True,
                                "timed_out": False,
                                "count": len(batch),
                                "media": batch[0],
                                "items": batch,
                                "next_cursor_seq": next_cseq,
                                "latest_cursor_seq": latest_cseq,
                                "inflight_count": inflight_cnt,
                                "remaining_ready_count": max(0, len(matched) - len(batch)),
                                "source": "plaintext_cache",
                            }, (f"matched {len(batch)} cached media (first={fname}, seq->{next_cseq})")

                    rem = deadline - time.perf_counter()
                    if rem <= 0:
                        if matched:
                            batch = _materialize_list(matched[:max_items])
                            next_cseq = max(int(x.get("cursor_seq") or 0) for x in batch)
                            latest_cseq = self.shadow.latest_media_seq()
                            fname = str(batch[0].get("filename") or "")
                            return {
                                "found": True,
                                "timed_out": False,
                                "count": len(batch),
                                "media": batch[0],
                                "items": batch,
                                "next_cursor_seq": next_cseq,
                                "latest_cursor_seq": latest_cseq,
                                "inflight_count": inflight_cnt,
                                "remaining_ready_count": max(0, len(matched) - len(batch)),
                                "source": "plaintext_cache",
                            }, (f"matched {len(batch)} cached media (first={fname}, seq->{next_cseq})")
                        latest_cseq = self.shadow.latest_media_seq()
                        return {
                            "found": False,
                            "timed_out": True,
                            "count": 0,
                            "media": None,
                            "items": [],
                            "next_cursor_seq": int(cursor_seq if cursor_seq is not None else latest_cseq),
                            "latest_cursor_seq": latest_cseq,
                            "inflight_count": inflight_cnt,
                            "remaining_ready_count": 0,
                            "source": "plaintext_cache",
                        }, f"timeout after {wait_s}s"
                    sleep_for = min(poll_s, rem)
                    if first_ready_mono is not None and settle_win_s > 0.0:
                        settle_rem = settle_win_s - (time.perf_counter() - first_ready_mono)
                        if settle_rem > 0:
                            sleep_for = min(sleep_for, settle_rem)
                    time.sleep(max(0.02, sleep_for))

            # Stateless fallback when ShadowStore is disabled
            wait_kw: Dict[str, Any] = {
                "media_types": media_types,
                "filename": filename,
                "ext": ext,
                "since_ts": since_ts,
                "duration_seconds": duration_s,
                "duration_tolerance": dur_tol,
                "min_size": min_size,
                "wait_seconds": wait_s,
                "poll_interval": poll_s,
                "stable_seconds": stable_s,
                "copy_to_dir": copy_to_dir,
            }
            if exclude_paths and _supports_kwarg(self.adapter.wait_for_cached_media, "exclude_paths"):
                wait_kw["exclude_paths"] = exclude_paths
            if _supports_kwarg(self.adapter.wait_for_cached_media, "max_items"):
                wait_kw["max_items"] = max_items
            if _supports_kwarg(self.adapter.wait_for_cached_media, "settle_window_seconds"):
                wait_kw["settle_window_seconds"] = settle_win_s
            res = self.adapter.wait_for_cached_media(**wait_kw)
            found = bool(res.get("found"))
            media = res.get("media") if isinstance(res, dict) else None
            items_out = list(res.get("items") or ([media] if media else [])) if isinstance(res, dict) else []
            fname = (media or {}).get("filename", "") if isinstance(media, dict) else ""
            return {
                "found": found,
                "timed_out": bool(res.get("timed_out", not found)),
                "count": len(items_out),
                "media": media,
                "items": items_out,
                "inflight_count": int(res.get("inflight_count", 0)) if isinstance(res, dict) else 0,
                "remaining_ready_count": int(res.get("remaining_ready_count", 0)) if isinstance(res, dict) else 0,
                "source": "plaintext_cache",
            }, (f"matched {len(items_out)} cached {fname}" if found else f"timeout after {wait_s}s")

        def h_index_conversations(p: Dict[str, Any]) -> tuple[Any, str]:
            keyword = str(p.get("keyword") or "").strip() or None
            limit = max(1, min(500, int(p.get("limit", 50) or 50)))
            items = list(self.adapter.search_plaintext_conversations(keyword=keyword, limit=limit) or [])
            return {
                "keyword": keyword or "",
                "count": len(items),
                "conversations": items,
                "source": "plaintext_index",
            }, f"{len(items)} indexed conversations"

        def h_notify_webhook(p: Dict[str, Any]) -> tuple[Any, str]:
            import base64
            import hashlib

            content = str(p.get("content") or "")
            image_path_raw = str(p.get("image_path") or "").strip()
            file_path_raw = str(p.get("file_path") or "").strip()
            if not content and not image_path_raw and not file_path_raw:
                raise IMAdapterError("content, image_path, or file_path is required", code="INVALID_PARAMS")
            dry_run = bool(p.get("dry_run", False))
            alias = str(p.get("target") or "").strip()
            raw_url = str(p.get("webhook_url") or "").strip()
            if not raw_url:
                wh_map = self.policy.config.webhooks or {}
                if alias and alias in wh_map:
                    raw_url = wh_map[alias]
                elif not alias:
                    raw_url = wh_map.get("self") or wh_map.get("default") or ""
            if not raw_url:
                raise IMAdapterError(
                    "未提供 webhook_url，且未在 policy.json['webhooks'] 或環境變數 WECOM_AGENT_WEBHOOK_URL 找到對應別名。",
                    code="INVALID_PARAMS",
                    remediation="傳入 webhook_url，或在 ~/.wecom-agent/policy.json 設定 webhooks['self']，或設定 WECOM_AGENT_WEBHOOK_URL。",
                )

            parsed = urllib.parse.urlparse(raw_url)
            host = (parsed.hostname or "").lower()
            is_local = host in ("127.0.0.1", "localhost", "::1")
            if parsed.scheme not in ("https", "http") or (parsed.scheme == "http" and not is_local):
                raise IMAdapterError(
                    f"Webhook URL 僅允許 https://（本機測試可允許 http://127.0.0.1 / localhost），收到：{parsed.scheme}://{host}",
                    code="INVALID_PARAMS",
                )
            allowed_hosts = self.policy.config.allowed_webhook_hosts
            if allowed_hosts is not None and host not in allowed_hosts:
                raise IMAdapterError(
                    f"Webhook host '{host}' is not in allowed_webhook_hosts whitelist.",
                    code="POLICY_BLOCKED",
                )

            msg_type = str(p.get("msg_type") or "").strip().lower()
            if file_path_raw:
                msg_type = "file"
            elif image_path_raw:
                msg_type = "image"
            elif msg_type not in ("markdown", "text", "image", "file"):
                msg_type = "markdown"

            fmt = str(p.get("payload_format", "auto")).lower()
            mentioned = [str(m).strip() for m in (p.get("mentioned_list") or []) if str(m).strip()]
            mentioned_mobile = [str(m).strip() for m in (p.get("mentioned_mobile_list") or []) if str(m).strip()]
            use_wecom_fmt = fmt == "wecom" or (fmt == "auto" and ("qyapi.weixin.qq.com" in host or "/webhook/send" in parsed.path))
            masked_endpoint = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

            def _post_json(url: str, payload: Dict[str, Any]) -> tuple[int, Any]:
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json; charset=utf-8"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=20.0) as resp:
                        sc = int(getattr(resp, "status", 200))
                        raw_txt = resp.read().decode("utf-8", errors="replace")
                except urllib.error.HTTPError as http_err:
                    err_body = http_err.read().decode("utf-8", errors="replace")[:300]
                    raise IMAdapterError(f"Webhook HTTP {http_err.code}: {err_body}", code="WEBHOOK_ERROR") from http_err
                except Exception as exc:
                    raise IMAdapterError(f"Webhook 請求失敗：{exc}", code="WEBHOOK_ERROR") from exc
                parsed_resp: Any
                try:
                    parsed_resp = json.loads(raw_txt)
                except Exception:
                    parsed_resp = raw_txt[:300]
                if isinstance(parsed_resp, dict) and "errcode" in parsed_resp and int(parsed_resp.get("errcode", 0)) != 0:
                    raise IMAdapterError(
                        f"WeCom Webhook 回傳錯誤 errcode={parsed_resp.get('errcode')}: {parsed_resp.get('errmsg', '')}",
                        code="WEBHOOK_ERROR",
                    )
                return sc, parsed_resp

            # --- 1. Zero-UI Image Webhook (base64 + md5) ---
            if msg_type == "image":
                if not image_path_raw:
                    raise IMAdapterError("image_path is required for msg_type='image'", code="INVALID_PARAMS")
                img_file = Path(image_path_raw).expanduser().resolve()
                if not img_file.is_file():
                    raise IMAdapterError(f"找不到圖片檔案：{img_file}", code="FILE_NOT_FOUND")
                img_bytes = img_file.read_bytes()
                img_md5 = hashlib.md5(img_bytes).hexdigest()
                if dry_run:
                    return {
                        "ok": True,
                        "dry_run": True,
                        "endpoint": masked_endpoint,
                        "target": alias or masked_endpoint,
                        "msg_type": "image",
                        "payload_format": "wecom" if use_wecom_fmt else "raw",
                        "filename": img_file.name,
                        "size_bytes": len(img_bytes),
                        "md5": img_md5,
                    }, f"DRY_RUN webhook image ({img_file.name}) -> {masked_endpoint}"
                img_b64 = base64.b64encode(img_bytes).decode("ascii")
                if use_wecom_fmt:
                    body_obj: Dict[str, Any] = {"msgtype": "image", "image": {"base64": img_b64, "md5": img_md5}}
                else:
                    body_obj = {"msg_type": "image", "filename": img_file.name, "size_bytes": len(img_bytes), "md5": img_md5, "base64": img_b64}
                status_code, resp_json = _post_json(raw_url, body_obj)
                return {
                    "ok": True,
                    "dry_run": False,
                    "status_code": status_code,
                    "endpoint": masked_endpoint,
                    "target": alias or masked_endpoint,
                    "msg_type": "image",
                    "filename": img_file.name,
                    "size_bytes": len(img_bytes),
                    "md5": img_md5,
                    "response": resp_json,
                }, f"WEBHOOK IMAGE {status_code} ({img_file.name}) -> {masked_endpoint}"

            # --- 2. Zero-UI File Webhook (upload_media -> media_id -> file message) ---
            if msg_type == "file":
                if not file_path_raw:
                    raise IMAdapterError("file_path is required for msg_type='file'", code="INVALID_PARAMS")
                doc_file = Path(file_path_raw).expanduser().resolve()
                if not doc_file.is_file():
                    raise IMAdapterError(f"找不到檔案：{doc_file}", code="FILE_NOT_FOUND")
                doc_bytes = doc_file.read_bytes()
                upload_path = parsed.path.replace("/webhook/send", "/webhook/upload_media") if "/webhook/send" in parsed.path else f"{parsed.path.rstrip('/')}/upload_media"
                q_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
                q_dict = dict(q_pairs)
                q_dict["type"] = "file"
                upload_url = urllib.parse.urlunparse(
                    (parsed.scheme, parsed.netloc, upload_path, "", urllib.parse.urlencode(q_dict), "")
                )
                masked_upload = f"{parsed.scheme}://{parsed.netloc}{upload_path}"
                if dry_run:
                    return {
                        "ok": True,
                        "dry_run": True,
                        "endpoint": masked_endpoint,
                        "upload_endpoint": masked_upload,
                        "target": alias or masked_endpoint,
                        "msg_type": "file",
                        "payload_format": "wecom" if use_wecom_fmt else "raw",
                        "filename": doc_file.name,
                        "size_bytes": len(doc_bytes),
                    }, f"DRY_RUN webhook file ({doc_file.name}) -> {masked_endpoint}"

                if use_wecom_fmt:
                    boundary = f"----WeComAgentBoundary{uuid.uuid4().hex}"
                    safe_fname = doc_file.name.replace('"', "_").replace("\r", "").replace("\n", "")
                    mp_parts = [
                        f"--{boundary}\r\n".encode("utf-8"),
                        f'Content-Disposition: form-data; name="media"; filename="{safe_fname}"; filelength={len(doc_bytes)}\r\n'.encode("utf-8"),
                        b"Content-Type: application/octet-stream\r\n\r\n",
                        doc_bytes,
                        f"\r\n--{boundary}--\r\n".encode("utf-8"),
                    ]
                    mp_body = b"".join(mp_parts)
                    up_req = urllib.request.Request(
                        upload_url,
                        data=mp_body,
                        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(up_req, timeout=45.0) as up_resp:
                            up_raw = up_resp.read().decode("utf-8", errors="replace")
                    except urllib.error.HTTPError as http_err:
                        err_body = http_err.read().decode("utf-8", errors="replace")[:300]
                        raise IMAdapterError(f"Webhook upload_media HTTP {http_err.code}: {err_body}", code="WEBHOOK_ERROR") from http_err
                    except Exception as exc:
                        raise IMAdapterError(f"Webhook upload_media 失敗：{exc}", code="WEBHOOK_ERROR") from exc
                    try:
                        up_json = json.loads(up_raw)
                    except Exception as exc:
                        raise IMAdapterError(f"Webhook upload_media 回傳非 JSON：{up_raw[:200]}", code="WEBHOOK_ERROR") from exc
                    if not isinstance(up_json, dict) or int(up_json.get("errcode", 0)) != 0 or not up_json.get("media_id"):
                        raise IMAdapterError(
                            f"Webhook upload_media 錯誤：{up_json}",
                            code="WEBHOOK_ERROR",
                        )
                    media_id = str(up_json["media_id"])
                    status_code, resp_json = _post_json(raw_url, {"msgtype": "file", "file": {"media_id": media_id}})
                    return {
                        "ok": True,
                        "dry_run": False,
                        "status_code": status_code,
                        "endpoint": masked_endpoint,
                        "target": alias or masked_endpoint,
                        "msg_type": "file",
                        "filename": doc_file.name,
                        "size_bytes": len(doc_bytes),
                        "media_id": media_id,
                        "response": resp_json,
                    }, f"WEBHOOK FILE {status_code} ({doc_file.name}) -> {masked_endpoint}"
                else:
                    body_obj = {
                        "msg_type": "file",
                        "filename": doc_file.name,
                        "size_bytes": len(doc_bytes),
                        "base64": base64.b64encode(doc_bytes).decode("ascii"),
                    }
                    status_code, resp_json = _post_json(raw_url, body_obj)
                    return {
                        "ok": True,
                        "dry_run": False,
                        "status_code": status_code,
                        "endpoint": masked_endpoint,
                        "target": alias or masked_endpoint,
                        "msg_type": "file",
                        "filename": doc_file.name,
                        "size_bytes": len(doc_bytes),
                        "response": resp_json,
                    }, f"WEBHOOK FILE {status_code} ({doc_file.name}) -> {masked_endpoint}"

            # --- 3. Text / Markdown Webhook (with native @mentioned_list / @mentioned_mobile_list) ---
            if not content:
                raise IMAdapterError("content is required for text/markdown webhook", code="INVALID_PARAMS")
            if use_wecom_fmt:
                if msg_type == "text" or mentioned or mentioned_mobile:
                    msg_type = "text"
                    text_obj: Dict[str, Any] = {"content": content}
                    if mentioned:
                        text_obj["mentioned_list"] = mentioned
                    if mentioned_mobile:
                        text_obj["mentioned_mobile_list"] = mentioned_mobile
                    body_obj = {"msgtype": "text", "text": text_obj}
                else:
                    body_obj = {"msgtype": "markdown", "markdown": {"content": content}}
            else:
                body_obj = {"msg_type": msg_type, "content": content}
                if mentioned:
                    body_obj["mentioned_list"] = mentioned
                if mentioned_mobile:
                    body_obj["mentioned_mobile_list"] = mentioned_mobile

            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "endpoint": masked_endpoint,
                    "target": alias or masked_endpoint,
                    "msg_type": msg_type,
                    "payload_format": "wecom" if use_wecom_fmt else "raw",
                    "content": content,
                    "mentioned_list": mentioned,
                    "mentioned_mobile_list": mentioned_mobile,
                }, f"DRY_RUN webhook -> {masked_endpoint}"

            status_code, resp_json = _post_json(raw_url, body_obj)
            return {
                "ok": True,
                "dry_run": False,
                "status_code": status_code,
                "endpoint": masked_endpoint,
                "target": alias or masked_endpoint,
                "msg_type": msg_type,
                "response": resp_json,
            }, f"WEBHOOK {status_code} -> {masked_endpoint}"

        self._handlers.update(
            {
                "shadow.status": h_shadow_status,
                "shadow.search": h_shadow_search,
                "event.poll": self._handle_event_poll_nonblocking,
                "message.wait_reply": self._handle_wait_reply_nonblocking,
                "media.cache.list": h_media_cache_list,
                "media.cache.wait": h_media_cache_wait,
                "index.conversations.list": h_index_conversations,
                "notify.webhook.send": h_notify_webhook,
            }
        )
