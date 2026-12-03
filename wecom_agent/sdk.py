"""High-level ergonomic Python SDK (completely decoupled from Web UI / HTTP).

Designed for developers building custom bots, SaaS integrations, or custom Agent Harnesses:
    from wecom_agent import WeComAgent

    agent = WeComAgent(adapter="auto", allowed_write_targets={"文件传输助手"})

    @agent.middleware
    def audit_logger(action_id, params, next_fn):
        res = next_fn(action_id, params)
        print(action_id, res["ok"])
        return res

    @agent.on("message.received")
    def handle_msg(event):
        if "ping" in event["message"]["content"]:
            agent.send("pong", target=event["chat"])
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Union

from .adapters import create_adapter
from .core.adapter import BaseIMAdapter
from .core.bus import CommandBus
from .core.policy import PolicyConfig, PolicyEngine

MiddlewareFn = Callable[[str, Dict[str, Any], Callable[[str, Dict[str, Any]], Dict[str, Any]]], Dict[str, Any]]
EventHandler = Callable[[Dict[str, Any]], None]


class WeComAgent:
    """Zero-web-dependency fluent SDK with middleware hooks and event subscriptions."""

    def __init__(
        self,
        adapter: Union[str, BaseIMAdapter] = "auto",
        *,
        pid: Optional[int] = None,
        policy: Optional[PolicyEngine] = None,
        allowed_write_targets: Optional[Iterable[str]] = None,
        force_dry_run: bool = False,
        allow_external_write: bool = True,
        allow_destructive: bool = False,
        source: str = "sdk",
    ) -> None:
        self.adapter: BaseIMAdapter = (
            adapter if isinstance(adapter, BaseIMAdapter) else create_adapter(adapter, pid=pid)
        )
        if policy is None:
            targets: Optional[Set[str]] = set(allowed_write_targets) if allowed_write_targets is not None else None
            policy = PolicyEngine(
                PolicyConfig(
                    allowed_write_targets=targets,
                    force_dry_run=force_dry_run,
                    allow_external_write=allow_external_write,
                    allow_destructive=allow_destructive,
                )
            )
        self.bus = CommandBus(self.adapter, policy=policy)
        self.source = source
        self._middlewares: List[MiddlewareFn] = []
        self._event_handlers: Dict[str, List[EventHandler]] = {}
        self._dispatch_thread: Optional[threading.Thread] = None
        self._stop_dispatch = threading.Event()

    # --- Extensibility: Middleware & Events ---

    def use(self, fn: MiddlewareFn) -> "WeComAgent":
        """Register a middleware `(action_id, params, next_fn) -> ActionResponse`."""
        self._middlewares.append(fn)
        return self

    def middleware(self, fn: MiddlewareFn) -> MiddlewareFn:
        """Decorator form of `use()`."""
        self.use(fn)
        return fn

    def on(self, event_type: str = "*") -> Callable[[EventHandler], EventHandler]:
        """Decorator to subscribe to EventBus events (e.g. 'message.received' or '*')."""
        def _decorator(fn: EventHandler) -> EventHandler:
            self._event_handlers.setdefault(event_type, []).append(fn)
            self._ensure_event_dispatcher()
            return fn
        return _decorator

    def _ensure_event_dispatcher(self) -> None:
        if self._dispatch_thread and self._dispatch_thread.is_alive():
            return
        self._stop_dispatch.clear()
        sub_q = self.bus.events.subscribe()

        def _worker() -> None:
            while not self._stop_dispatch.is_set():
                try:
                    ev = sub_q.get(timeout=0.5)
                except Exception:
                    continue
                ev_type = ev.get("type", "")
                handlers = list(self._event_handlers.get(ev_type, [])) + list(self._event_handlers.get("*", []))
                for h in handlers:
                    try:
                        h(ev)
                    except Exception:
                        pass
            self.bus.events.unsubscribe(sub_q)

        self._dispatch_thread = threading.Thread(target=_worker, daemon=True, name="wecom-agent-sdk-events")
        self._dispatch_thread.start()

    # --- Generic Action Execution ---

    def call(self, action_id: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Execute any of the 38 generic actions through the middleware chain & CommandBus."""
        raw_params = dict(params or {})

        def _invoke(index: int, act: str, p: Dict[str, Any]) -> Dict[str, Any]:
            if index >= len(self._middlewares):
                return self.bus.execute(act, p, source=self.source)
            mw = self._middlewares[index]
            return mw(act, p, lambda a2, p2: _invoke(index + 1, a2, p2))

        return _invoke(0, action_id, raw_params)

    # --- Ergonomic Fluent Shorthands ---

    def status(self) -> Dict[str, Any]:
        return self.call("system.status")

    def capabilities(self) -> Dict[str, Any]:
        return self.call("system.capabilities")

    def sessions(self, limit: int = 30, offset: int = 0, freshness: str = "auto") -> Dict[str, Any]:
        return self.call("session.list", {"limit": limit, "offset": offset, "freshness": freshness})

    def unread_sessions(self, limit: int = 50, include_muted: bool = True, freshness: str = "auto") -> Dict[str, Any]:
        return self.call("session.unread.list", {"limit": limit, "include_muted": include_muted, "freshness": freshness})

    def switch(self, target: str, exact: bool = False, row_index: Optional[int] = None) -> Dict[str, Any]:
        return self.call("session.switch", {"target": target, "exact": exact, "row_index": row_index})

    def messages(self, target: Optional[str] = None, limit: int = 30, freshness: str = "auto") -> Dict[str, Any]:
        return self.call("message.list", {"target": target, "limit": limit, "freshness": freshness})

    def filter_messages(
        self,
        target: Optional[str] = None,
        *,
        msg_types: Optional[Sequence[str]] = None,
        file_types: Optional[Sequence[str]] = None,
        sender: Optional[str] = None,
        contains_text: Optional[str] = None,
        is_self: Optional[bool] = None,
        limit: int = 50,
        freshness: str = "auto",
    ) -> Dict[str, Any]:
        return self.call(
            "message.filter",
            {
                "target": target,
                "msg_types": list(msg_types) if msg_types is not None else None,
                "file_types": list(file_types) if file_types is not None else None,
                "sender": sender,
                "contains_text": contains_text,
                "is_self": is_self,
                "limit": limit,
                "freshness": freshness,
            },
        )

    def export_chat(
        self,
        target: Optional[str] = None,
        *,
        fmt: str = "markdown",
        limit: int = 100,
        out_path: Optional[str] = None,
        freshness: str = "auto",
    ) -> Dict[str, Any]:
        return self.call(
            "message.export",
            {"target": target, "format": fmt, "limit": limit, "out_path": out_path, "freshness": freshness},
        )

    def extract_media(
        self,
        msg_index: int,
        *,
        target: Optional[str] = None,
        out_dir: Optional[str] = None,
        expected_content: Optional[str] = None,
        restore_chat: bool = False,
        allow_ui_fallback: bool = True,
        since_ts: Optional[float] = None,
        exclude_paths: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        return self.call(
            "message.media.extract",
            {
                "target": target,
                "msg_index": msg_index,
                "out_dir": out_dir,
                "expected_content": expected_content,
                "restore_chat": restore_chat,
                "allow_ui_fallback": allow_ui_fallback,
                "since_ts": since_ts,
                "exclude_paths": list(exclude_paths) if exclude_paths is not None else None,
            },
        )

    def extract_media_batch(
        self,
        *,
        target: Optional[str] = None,
        msg_indices: Optional[Sequence[int]] = None,
        since_msg_index: Optional[int] = None,
        msg_types: Optional[Sequence[str]] = None,
        expand_forward: bool = True,
        since_ts: Optional[float] = None,
        cursor_seq: Optional[int] = None,
        wait_seconds: float = 0.0,
        poll_interval: float = 0.4,
        stable_seconds: float = 0.6,
        duration_tolerance: float = 3.0,
        exclude_paths: Optional[Sequence[str]] = None,
        allow_ui_fallback: bool = False,
        restore_chat: bool = True,
        out_dir: Optional[str] = None,
        freshness: str = "auto",
        limit: int = 20,
    ) -> Dict[str, Any]:
        """Execute generic `message.media.extract_batch` for 1-to-1 non-colliding multi-video/file extraction."""
        return self.call(
            "message.media.extract_batch",
            {
                "target": target,
                "msg_indices": list(msg_indices) if msg_indices is not None else None,
                "since_msg_index": since_msg_index,
                "msg_types": list(msg_types) if msg_types is not None else None,
                "expand_forward": expand_forward,
                "since_ts": since_ts,
                "cursor_seq": cursor_seq,
                "wait_seconds": wait_seconds,
                "poll_interval": poll_interval,
                "stable_seconds": stable_seconds,
                "duration_tolerance": duration_tolerance,
                "exclude_paths": list(exclude_paths) if exclude_paths is not None else None,
                "allow_ui_fallback": allow_ui_fallback,
                "restore_chat": restore_chat,
                "out_dir": out_dir,
                "freshness": freshness,
                "limit": limit,
            },
        )

    def poll_events(
        self,
        *,
        since_seq: int = 0,
        event_types: Optional[Sequence[str]] = None,
        chats: Optional[Sequence[str]] = None,
        wait_seconds: float = 0.0,
        limit: int = 50,
    ) -> Dict[str, Any]:
        return self.call(
            "event.poll",
            {
                "since_seq": since_seq,
                "event_types": list(event_types) if event_types is not None else None,
                "chats": list(chats) if chats is not None else None,
                "wait_seconds": wait_seconds,
                "limit": limit,
            },
        )

    def load_more_history(self, pages: int = 1, limit: int = 60) -> Dict[str, Any]:
        return self.call("message.history.load_more", {"pages": pages, "limit": limit})

    def messages_since(
        self,
        target: Optional[str] = None,
        days: float = 7.0,
        max_pages: int = 8,
        limit: int = 200,
        restore_chat: bool = False,
        freshness: str = "auto",
    ) -> Dict[str, Any]:
        return self.call(
            "message.list_since",
            {
                "target": target,
                "days": days,
                "max_pages": max_pages,
                "limit": limit,
                "restore_chat": restore_chat,
                "freshness": freshness,
            },
        )

    def shadow_status(self) -> Dict[str, Any]:
        return self.call("shadow.status")

    def search_history(
        self, query: str, chat: Optional[str] = None, limit: int = 30, hydrate_if_empty: bool = False
    ) -> Dict[str, Any]:
        return self.call(
            "shadow.search",
            {"query": query, "chat": chat, "limit": limit, "hydrate_if_empty": hydrate_if_empty},
        )

    def local_conversations(self, keyword: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        """Read-only lookup over unencrypted native WeCom conversation metadata index (zero UI touch)."""
        return self.adapter.search_plaintext_conversations(keyword=keyword, limit=limit)

    def local_media(
        self,
        *,
        filename: Optional[str] = None,
        ext: Optional[str] = None,
        min_size: int = 0,
        max_size: Optional[int] = None,
        limit: int = 30,
    ) -> List[Dict[str, Any]]:
        """Read-only lookup over unencrypted native WeCom `local_storage_index.db` (zero UI touch)."""
        return self.adapter.find_cached_media(
            filename=filename, ext=ext, min_size=min_size, max_size=max_size, limit=limit
        )

    def unread_digest(self, max_chats: int = 8, messages_per_chat: int = 10, include_muted: bool = False, restore_chat: bool = True) -> Dict[str, Any]:
        return self.call("session.digest", {"max_chats": max_chats, "messages_per_chat": messages_per_chat, "include_muted": include_muted, "restore_chat": restore_chat})

    def transcribe_voices(self, target: Optional[str] = None, msg_indices: Optional[Sequence[int]] = None, max_count: int = 10) -> Dict[str, Any]:
        return self.call("message.voice.transcribe_batch", {"target": target, "msg_indices": list(msg_indices) if msg_indices is not None else None, "max_count": max_count})

    def wait_reply(self, target: Optional[str] = None, timeout_seconds: float = 30.0, poll_interval: float = 1.5) -> Dict[str, Any]:
        return self.call("message.wait_reply", {"target": target, "timeout_seconds": timeout_seconds, "poll_interval": poll_interval})

    def draft(self, content: Optional[str] = None, target: Optional[str] = None) -> Dict[str, Any]:
        if content is None:
            return self.call("message.draft.get", {"target": target})
        return self.call("message.draft.set", {"content": content, "target": target})

    def send(
        self,
        content: str,
        target: Optional[str] = None,
        dry_run: bool = False,
        *,
        restore_chat: bool = False,
        wait_idle_seconds: float = 0.0,
        idle_timeout_seconds: float = 30.0,
    ) -> Dict[str, Any]:
        return self.call(
            "message.send",
            {
                "content": content,
                "target": target,
                "dry_run": dry_run,
                "restore_chat": restore_chat,
                "wait_idle_seconds": wait_idle_seconds,
                "idle_timeout_seconds": idle_timeout_seconds,
            },
        )

    def send_webhook(
        self,
        content: str = "",
        *,
        image_path: Optional[str] = None,
        file_path: Optional[str] = None,
        webhook_url: Optional[str] = None,
        target: Optional[str] = None,
        msg_type: str = "markdown",
        mentioned_list: Optional[Sequence[str]] = None,
        mentioned_mobile_list: Optional[Sequence[str]] = None,
        payload_format: str = "auto",
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Deliver a zero-UI background notification (text/markdown/@mentions/image/file) via HTTPS Webhook."""
        return self.call(
            "notify.webhook.send",
            {
                "content": content,
                "image_path": image_path,
                "file_path": file_path,
                "webhook_url": webhook_url,
                "target": target,
                "msg_type": msg_type,
                "mentioned_list": list(mentioned_list) if mentioned_list is not None else None,
                "mentioned_mobile_list": list(mentioned_mobile_list) if mentioned_mobile_list is not None else None,
                "payload_format": payload_format,
                "dry_run": dry_run,
            },
        )

    def list_cached_media(
        self,
        *,
        media_types: Optional[Sequence[str]] = None,
        filename: Optional[str] = None,
        ext: Optional[str] = None,
        since_ts: Optional[float] = None,
        cursor_seq: Optional[int] = None,
        exclude_paths: Optional[Sequence[str]] = None,
        order: Optional[str] = None,
        min_size: int = 0,
        max_size: Optional[int] = None,
        include_duration: bool = False,
        limit: int = 20,
    ) -> Dict[str, Any]:
        """Execute generic `media.cache.list` action (zero UI / zero mouse)."""
        return self.call(
            "media.cache.list",
            {
                "media_types": list(media_types) if media_types is not None else None,
                "filename": filename,
                "ext": ext,
                "since_ts": since_ts,
                "cursor_seq": cursor_seq,
                "exclude_paths": list(exclude_paths) if exclude_paths is not None else None,
                "order": order,
                "min_size": min_size,
                "max_size": max_size,
                "include_duration": include_duration,
                "limit": limit,
            },
        )

    def wait_cached_media(
        self,
        *,
        media_types: Optional[Sequence[str]] = None,
        filename: Optional[str] = None,
        ext: Optional[str] = None,
        since_ts: Optional[float] = None,
        cursor_seq: Optional[int] = None,
        exclude_paths: Optional[Sequence[str]] = None,
        duration_seconds: Optional[float] = None,
        duration_tolerance: float = 2.5,
        min_size: int = 1,
        wait_seconds: float = 15.0,
        poll_interval: float = 0.5,
        stable_seconds: float = 0.6,
        max_items: int = 1,
        settle_window_seconds: float = 0.0,
        copy_to_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Execute generic `media.cache.wait` action (non-blocking FIFO, zero UI / zero mouse)."""
        return self.call(
            "media.cache.wait",
            {
                "media_types": list(media_types) if media_types is not None else None,
                "filename": filename,
                "ext": ext,
                "since_ts": since_ts,
                "cursor_seq": cursor_seq,
                "exclude_paths": list(exclude_paths) if exclude_paths is not None else None,
                "duration_seconds": duration_seconds,
                "duration_tolerance": duration_tolerance,
                "min_size": min_size,
                "wait_seconds": wait_seconds,
                "poll_interval": poll_interval,
                "stable_seconds": stable_seconds,
                "max_items": max_items,
                "settle_window_seconds": settle_window_seconds,
                "copy_to_dir": copy_to_dir,
            },
        )

    def list_indexed_conversations(self, keyword: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
        """Execute generic `index.conversations.list` action (zero UI / zero mouse)."""
        return self.call("index.conversations.list", {"keyword": keyword, "limit": limit})

    def send_at(
        self,
        content: str,
        at_members: Sequence[str],
        target: Optional[str] = None,
        dry_run: bool = False,
        *,
        fallback_plain_text: bool = False,
        restore_chat: bool = False,
        wait_idle_seconds: float = 0.0,
    ) -> Dict[str, Any]:
        return self.call(
            "message.send_at",
            {
                "content": content,
                "at_members": list(at_members),
                "target": target,
                "dry_run": dry_run,
                "fallback_plain_text": fallback_plain_text,
                "restore_chat": restore_chat,
                "wait_idle_seconds": wait_idle_seconds,
            },
        )

    def send_image(
        self,
        image_path: str,
        target: Optional[str] = None,
        dry_run: bool = False,
        *,
        restore_chat: bool = False,
        wait_idle_seconds: float = 0.0,
    ) -> Dict[str, Any]:
        return self.call(
            "message.send_image",
            {
                "image_path": image_path,
                "target": target,
                "dry_run": dry_run,
                "restore_chat": restore_chat,
                "wait_idle_seconds": wait_idle_seconds,
            },
        )

    def send_files(
        self,
        filepaths: Sequence[str],
        target: Optional[str] = None,
        dry_run: bool = False,
        *,
        restore_chat: bool = False,
        wait_idle_seconds: float = 0.0,
    ) -> Dict[str, Any]:
        return self.call(
            "message.send_files",
            {
                "filepaths": list(filepaths),
                "target": target,
                "dry_run": dry_run,
                "restore_chat": restore_chat,
                "wait_idle_seconds": wait_idle_seconds,
            },
        )

    def quote_reply(
        self,
        msg_index: int,
        content: str,
        dry_run: bool = False,
        *,
        target: Optional[str] = None,
        expected_content: Optional[str] = None,
        restore_chat: bool = False,
        wait_idle_seconds: float = 0.0,
    ) -> Dict[str, Any]:
        return self.call(
            "message.quote_reply",
            {
                "target": target,
                "msg_index": msg_index,
                "content": content,
                "expected_content": expected_content,
                "dry_run": dry_run,
                "restore_chat": restore_chat,
                "wait_idle_seconds": wait_idle_seconds,
            },
        )

    def forward(
        self,
        msg_index: int,
        targets: Sequence[str],
        dry_run: bool = False,
        *,
        target: Optional[str] = None,
        expected_content: Optional[str] = None,
        restore_chat: bool = False,
        wait_idle_seconds: float = 0.0,
    ) -> Dict[str, Any]:
        return self.call(
            "message.forward",
            {
                "target": target,
                "msg_index": msg_index,
                "targets": list(targets),
                "expected_content": expected_content,
                "dry_run": dry_run,
                "restore_chat": restore_chat,
                "wait_idle_seconds": wait_idle_seconds,
            },
        )

    def group_members(self, target: Optional[str] = None, limit: int = 100) -> Dict[str, Any]:
        return self.call("group.members.list", {"target": target, "limit": limit})

    def listen(self, targets: Sequence[str], interval: float = 1.5, mode: str = "whitelist", filter_mute: bool = True) -> Dict[str, Any]:
        self.call("listener.mode.set", {"mode": mode, "filter_mute": filter_mute})
        for t in targets:
            self.call("listener.add", {"target": t})
        return self.call("listener.start", {"interval": interval})

    def stop(self) -> None:
        self._stop_dispatch.set()
        self.call("listener.stop")
