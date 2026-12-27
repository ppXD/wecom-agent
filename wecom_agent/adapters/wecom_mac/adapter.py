"""Full-featured macOS WeCom (企业微信 / com.tencent.WeWorkMac) adapter via AXUIElement."""

from __future__ import annotations

import re
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple, Union

from ...core.adapter import BaseIMAdapter
from ...core.models import (
    AdapterStatus,
    CapabilityEntry,
    CapabilityManifest,
    ChatMessage,
    ChatSession,
    IMAdapterError,
    ListenerEvent,
    MemberInfo,
    SendResult,
)
from ...core.timeparse import is_timestamp_text
from . import ax

NAV_TAB_INDEX = {
    "chat": 0,
    "message": 0,
    "messages": 0,
    "mail": 1,
    "docs": 2,
    "calendar": 3,
    "meeting": 4,
    "contacts": 5,
    "workbench": 6,
}


class WeComMacAdapter(BaseIMAdapter):
    """Production macOS Accessibility adapter implementing all 38 generic IM actions."""

    def __init__(self, pid: Optional[int] = None) -> None:
        if not ax.is_trusted():
            raise IMAdapterError(
                "macOS 輔助使用（Accessibility）權限未開啟。",
                code="PERMISSION_DENIED_ACCESSIBILITY",
                remediation="請至「系統設定 → 隱私權與安全性 → 輔助使用」允許目前終端機或 Antigravity。",
            )
        self.pid = pid or self._find_wecom_pid()
        self._app = ax.create_app_element(self.pid)
        self._ui_lock = threading.RLock()
        self._fg_waiting = 0
        self._fg_counter_lock = threading.Lock()
        self._listeners: Dict[str, Callable[[ListenerEvent], None]] = {}
        self._global_callback: Optional[Callable[[ListenerEvent], None]] = None
        self._listen_mode: str = "whitelist"
        self._filter_mute: bool = True
        self._last_seen: Dict[str, Tuple[str, str, str]] = {}
        self._last_chat_tail: Dict[str, Tuple[int, List[str]]] = {}
        self._stop_event = threading.Event()
        self._listen_thread: Optional[threading.Thread] = None
        self._listening = False
        self._panes_cache: Optional[Dict[str, int]] = None
        self._panes_cache_ts: float = 0.0
        self._local_index: Optional[Any] = None

    def _get_local_index(self) -> Any:
        if self._local_index is None:
            from .local_index import WeComPlaintextIndex

            self._local_index = WeComPlaintextIndex()
        return self._local_index

    def plaintext_index_stats(self) -> Dict[str, Any]:
        return self._get_local_index().stats()

    def search_plaintext_conversations(self, keyword: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        return self._get_local_index().list_conversations(keyword=keyword, limit=limit)

    def find_cached_media(
        self,
        *,
        media_types: Optional[Sequence[str]] = None,
        filename: Optional[str] = None,
        ext: Optional[str] = None,
        min_size: int = 0,
        max_size: Optional[int] = None,
        since_ts: Optional[float] = None,
        include_duration: bool = False,
        exclude_paths: Optional[Sequence[str]] = None,
        order: str = "desc",
        limit: int = 30,
    ) -> List[Dict[str, Any]]:
        return self._get_local_index().find_cached_media(
            media_types=media_types,
            filename=filename,
            ext=ext,
            min_size=min_size,
            max_size=max_size,
            since_ts=since_ts,
            include_duration=include_duration,
            exclude_paths=exclude_paths,
            order=order,
            limit=limit,
        )

    def wait_for_cached_media(
        self,
        *,
        media_types: Optional[Sequence[str]] = None,
        filename: Optional[str] = None,
        ext: Optional[str] = None,
        since_ts: Optional[float] = None,
        duration_seconds: Optional[float] = None,
        duration_tolerance: float = 2.5,
        min_size: int = 1,
        wait_seconds: float = 15.0,
        poll_interval: float = 0.5,
        stable_seconds: float = 0.6,
        copy_to_dir: Optional[str] = None,
        exclude_paths: Optional[Sequence[str]] = None,
        max_items: int = 1,
        settle_window_seconds: float = 0.0,
    ) -> Dict[str, Any]:
        return self._get_local_index().wait_for_cached_media(
            media_types=media_types,
            filename=filename,
            ext=ext,
            since_ts=since_ts,
            duration_seconds=duration_seconds,
            duration_tolerance=duration_tolerance,
            min_size=min_size,
            wait_seconds=wait_seconds,
            poll_interval=poll_interval,
            stable_seconds=stable_seconds,
            copy_to_dir=copy_to_dir,
            exclude_paths=exclude_paths,
            max_items=max_items,
            settle_window_seconds=settle_window_seconds,
        )

    @property
    def adapter_id(self) -> str:
        return "wecom_mac"

    @property
    def adapter_name(self) -> str:
        return "WeComMacAdapter (macOS AXUIElement)"

    @property
    def platform_name(self) -> str:
        return "darwin"

    @contextmanager
    def _fg_lock(self):
        """High-priority foreground UI lock that immediately preempts background avatar/media sync loops."""
        with self._fg_counter_lock:
            self._fg_waiting += 1
        try:
            with self._ui_lock:
                yield
        finally:
            with self._fg_counter_lock:
                self._fg_waiting = max(0, self._fg_waiting - 1)

    @staticmethod
    def _find_wecom_pid() -> int:
        try:
            out = subprocess.check_output(["pgrep", "-x", "企业微信"]).decode().strip()
            return int(out.splitlines()[0])
        except Exception as exc:
            raise IMAdapterError(
                "找不到執行中的「企业微信」進程。",
                code="ADAPTER_DISCONNECTED",
                remediation="請先啟動 /Applications/企业微信.app 並登入。",
            ) from exc

    def _main_window(self) -> int:
        wins = ax.get_array(self._app, "AXWindows")
        if not wins:
            raise IMAdapterError(
                "無法取得企業微信主視窗。",
                code="ADAPTER_DISCONNECTED",
                remediation="請確認企業微信主視窗未完全關閉。",
            )
        for w in wins:
            if ax.get_str(w, "AXTitle") == "企业微信":
                return w
        return wins[0]

    def _invalidate_panes_cache(self) -> None:
        self._panes_cache = None
        self._panes_cache_ts = 0.0

    def _locate_panes(self, force_refresh: bool = False) -> Dict[str, int]:
        now = time.monotonic()
        if not force_refresh and self._panes_cache is not None and (now - self._panes_cache_ts) < 4.0:
            st = self._panes_cache.get("session_table")
            mt = self._panes_cache.get("msg_table")
            if st and mt and ax.get_str(st, "AXRole") == "AXTable" and ax.get_str(mt, "AXRole") == "AXTable":
                return self._panes_cache
        win = self._main_window()
        win_children = ax.get_children(win)
        panes: Dict[str, int] = {"window": win}

        for ch in win_children:
            sr = ax.get_str(ch, "AXSubrole")
            if sr == "AXMinimizeButton":
                panes["minimize_btn"] = ch

        root_splits = [c for c in win_children if ax.get_str(c, "AXRole") == "AXSplitGroup"]
        if not root_splits:
            raise IMAdapterError("找不到主視窗 AXSplitGroup。", code="UI_STRUCTURE_CHANGED")
        root_children = ax.get_children(root_splits[0])

        # Left navigation rail table
        nav_scrolls = [c for c in root_children if ax.get_str(c, "AXRole") == "AXScrollArea"]
        if nav_scrolls:
            nav_tables = [c for c in ax.get_children(nav_scrolls[0]) if ax.get_str(c, "AXRole") == "AXTable"]
            if nav_tables:
                panes["nav_table"] = nav_tables[0]

        mid_splits = [c for c in root_children if ax.get_str(c, "AXRole") == "AXSplitGroup"]
        if not mid_splits:
            raise IMAdapterError("找不到中間會話/聊天 AXSplitGroup。", code="UI_STRUCTURE_CHANGED")
        mid_right = mid_splits[0]
        mr_children = ax.get_children(mid_right)
        panes["mid_right"] = mid_right

        text_fields = [c for c in mr_children if ax.get_str(c, "AXRole") == "AXTextField"]
        scroll_areas = [c for c in mr_children if ax.get_str(c, "AXRole") == "AXScrollArea"]
        chat_splits = [c for c in mr_children if ax.get_str(c, "AXRole") == "AXSplitGroup"]

        if len(text_fields) >= 1:
            panes["search_field"] = text_fields[0]
        if len(text_fields) >= 2:
            panes["chat_title_field"] = text_fields[1]
        else:
            # 1-on-1 personal chats render the title as a tall (>=21px) AXStaticText in mid_right
            title_cands = []
            for ch in mr_children:
                if ax.get_str(ch, "AXRole") == "AXStaticText":
                    sz = ax.get_size(ch)
                    pt = ax.get_point(ch)
                    if sz and pt and sz[1] >= 21:
                        title_cands.append((pt[0], ch))
            if title_cands:
                title_cands.sort(key=lambda item: item[0])
                panes["chat_title_field"] = title_cands[0][1]
        if scroll_areas:
            panes["session_scroll"] = scroll_areas[0]
            for ch in ax.get_children(scroll_areas[0]):
                r = ax.get_str(ch, "AXRole")
                if r == "AXTable":
                    panes["session_table"] = ch
                elif r == "AXScrollBar":
                    panes["session_scrollbar"] = ch

        if chat_splits:
            outer_children = ax.get_children(chat_splits[0])
            inner_splits = [c for c in outer_children if ax.get_str(c, "AXRole") == "AXSplitGroup"]
            side_scrolls = [c for c in outer_children if ax.get_str(c, "AXRole") == "AXScrollArea"]
            if side_scrolls:
                side_tables = [c for c in ax.get_children(side_scrolls[0]) if ax.get_str(c, "AXRole") == "AXTable"]
                if side_tables:
                    panes["member_table"] = side_tables[0]

            chat_inner = inner_splits[0] if inner_splits else chat_splits[0]
            ci_scrolls = [c for c in ax.get_children(chat_inner) if ax.get_str(c, "AXRole") == "AXScrollArea"]
            if len(ci_scrolls) >= 1:
                panes["msg_scroll"] = ci_scrolls[0]
                for ch in ax.get_children(ci_scrolls[0]):
                    r = ax.get_str(ch, "AXRole")
                    if r == "AXTable":
                        panes["msg_table"] = ch
                    elif r == "AXScrollBar":
                        panes["msg_scrollbar"] = ch
            if len(ci_scrolls) >= 2:
                text_areas = [c for c in ax.get_children(ci_scrolls[1]) if ax.get_str(c, "AXRole") == "AXTextArea"]
                if text_areas:
                    panes["input_area"] = text_areas[0]

        self._panes_cache = panes
        self._panes_cache_ts = time.monotonic()
        return panes

    def _find_session_row(self, target: str, exact: bool = False, row_index: Optional[int] = None) -> Optional[int]:
        panes = self._locate_panes()
        table = panes.get("session_table")
        if not table:
            return None
        rows = ax.get_rows(table)
        total = len(rows)

        def _row_matches(r: int) -> bool:
            cells = ax.get_children(r)
            if not cells:
                return False
            for ch in ax.get_children(cells[0]):
                if ax.get_str(ch, "AXRole") == "AXStaticText":
                    name = (ax.get_str(ch, "AXValue") or "").strip()
                    return bool(name) and ((exact and name == target) or (not exact and (name == target or target in name)))
            return False

        # 1. Exact index hit + tight ±4 neighborhood (handles 1-4 row shift in <15ms!)
        checked: set[int] = set()
        if row_index is not None and 0 <= row_index < total:
            for d in (0, -1, 1, -2, 2, -3, 3, -4, 4):
                idx = row_index + d
                if 0 <= idx < total and idx not in checked:
                    checked.add(idx)
                    if _row_matches(rows[idx]):
                        return rows[idx]
        # 2. Fallback linear scan (scan full session_table up to 1000 rows so deep chats avoid search_field focus!)
        for idx in range(min(total, 1000)):
            if idx in checked:
                continue
            if _row_matches(rows[idx]):
                return rows[idx]
        return None

    def _get_msg_row(self, msg_index: int) -> int:
        panes = self._locate_panes()
        table = panes.get("msg_table")
        if not table:
            raise IMAdapterError("找不到訊息列表 AXTable。", code="UI_STRUCTURE_CHANGED")
        rows = ax.get_rows(table)
        if not (0 <= msg_index < len(rows)):
            raise IMAdapterError(f"msg_index {msg_index} 超出範圍 (0..{len(rows)-1})。", code="INVALID_PARAMS")
        return rows[msg_index]

    def _ensure_msg_row_visible(self, msg_index: int) -> tuple[int, Optional[float]]:
        """Scroll msg_table so `msg_index` is inside the visible viewport; return (row, mid_x)."""
        panes = self._locate_panes()
        scroll = panes.get("msg_scroll")
        sb = panes.get("msg_scrollbar")
        table = panes.get("msg_table")
        if not table:
            raise IMAdapterError("找不到訊息列表 AXTable。", code="UI_STRUCTURE_CHANGED")

        s_pt = ax.get_point(scroll) if scroll else ax.get_point(table)
        s_sz = ax.get_size(scroll) if scroll else ax.get_size(table)
        top_y = (s_pt[1] + 12) if s_pt else 80.0
        bot_y = (s_pt[1] + s_sz[1] - 12) if (s_pt and s_sz) else 900.0
        mid_x = (s_pt[0] + s_sz[0] / 2.0) if (s_pt and s_sz) else None

        rows = ax.get_rows(table)
        if not (0 <= msg_index < len(rows)):
            raise IMAdapterError(f"msg_index {msg_index} 超出範圍 (0..{len(rows)-1})。", code="INVALID_PARAMS")

        row = rows[msg_index]
        r_pt = ax.get_point(row)
        r_sz = ax.get_size(row)
        if r_pt and r_sz:
            cy = r_pt[1] + min(r_sz[1] / 2.0, 80.0)
            if top_y <= cy <= bot_y:
                return row, mid_x

        if sb and len(rows) > 1:
            # Scroll proportionally and refine up to 4 steps until row center lands in viewport
            ratio = max(0.0, min(1.0, msg_index / max(1, len(rows) - 1)))
            for _ in range(5):
                ax.set_float(sb, "AXValue", ratio)
                time.sleep(0.18)
                rows = ax.get_rows(table)
                if msg_index >= len(rows):
                    break
                row = rows[msg_index]
                r_pt, r_sz = ax.get_point(row), ax.get_size(row)
                if not (r_pt and r_sz):
                    break
                cy = r_pt[1] + min(r_sz[1] / 2.0, 80.0)
                if top_y <= cy <= bot_y:
                    break
                step = 0.08 if cy > bot_y else -0.08
                ratio = max(0.0, min(1.0, ratio + step))
        return row, mid_x

    def _find_row_bubble_point(self, row: int, mid_x: Optional[float]) -> Optional[Tuple[float, float]]:
        """Find an accurate on-screen click point on the actual message bubble inside `row`."""
        cells = ax.get_children(row)
        if not cells:
            return None
        children = ax.get_children(cells[0])

        voice_pt = None
        media_pt = None
        text_pt = None
        avatar_pt = None
        avatar_sz = None

        for ch in children:
            role = ax.get_str(ch, "AXRole")
            pt = ax.get_point(ch)
            sz = ax.get_size(ch)
            if not (pt and sz):
                continue
            if role == "AXImage":
                d = (ax.get_str(ch, "AXDescription") or "").lower()
                if "voice" in d or "play action" in d:
                    voice_pt = (pt[0] + max(sz[0], 16) / 2.0, pt[1] + max(sz[1], 16) / 2.0)
                elif (sz[0] > 45 or sz[1] > 45) and pt[1] > 0:
                    media_pt = (pt[0] + sz[0] / 2.0, pt[1] + sz[1] / 2.0)
                elif 20 <= sz[0] <= 42 and 20 <= sz[1] <= 42 and not d and avatar_pt is None:
                    avatar_pt, avatar_sz = pt, sz
            elif role == "AXTextArea" and sz[0] > 4 and sz[1] > 4 and pt[1] > 0:
                text_pt = (pt[0] + min(sz[0], 180) / 2.0, pt[1] + min(sz[1], 60) / 2.0)

        for candidate in (voice_pt, media_pt, text_pt):
            if candidate and candidate[1] > 0:
                return candidate

        # Custom-drawn media/video/attachment bubble next to the 30x30 avatar
        if avatar_pt and avatar_sz and avatar_pt[1] > 0:
            is_right = (mid_x is not None and avatar_pt[0] > mid_x)
            bx = (avatar_pt[0] - 80.0) if is_right else (avatar_pt[0] + avatar_sz[0] + 80.0)
            by = avatar_pt[1] + 35.0
            return (bx, by)

        r_pt, r_sz = ax.get_point(row), ax.get_size(row)
        if r_pt and r_sz and r_pt[1] > 0:
            return (r_pt[0] + r_sz[0] / 2.0, r_pt[1] + min(r_sz[1] / 2.0, 60.0))
        return None

    def _commit_send(self, input_area: int, expected_clear_text: Optional[str] = None) -> None:
        ax.send_key_to_pid(self.pid, ax.KEYCODE_RETURN)
        time.sleep(0.18)
        if expected_clear_text is not None:
            remaining = (ax.get_str(input_area, "AXValue") or "").strip()
            if remaining == expected_clear_text.strip():
                ax.send_key_to_pid(self.pid, ax.KEYCODE_RETURN, flags=ax.FLAG_COMMAND)
                time.sleep(0.15)

    # --- 1. System & Window ---

    def status(self) -> AdapterStatus:
        cur = ""
        connected = True
        try:
            cur = self.get_current_chat()
        except Exception:
            connected = False
        caps = [c.action for c in self.capabilities().capabilities if c.status == "available"]
        return AdapterStatus(
            adapter=self.adapter_name,
            platform=self.platform_name,
            connected=connected,
            pid=self.pid,
            current_chat=cur,
            listening=self._listening,
            listeners=self.list_listeners(),
            capabilities=caps,
            extra={
                "bundle_id": "com.tencent.WeWorkMac",
                "screen_capture_enabled": ax.has_screen_capture_permission(),
                "listen_mode": self._listen_mode,
                "filter_mute": self._filter_mute,
            },
        )

    def capabilities(self) -> CapabilityManifest:
        has_sc = ax.has_screen_capture_permission()
        available = [
            ("system.status", "read"),
            ("system.capabilities", "read"),
            ("system.window.activate", "mutate_local"),
            ("system.window.minimize", "mutate_local"),
            ("system.nav.switch", "mutate_local"),
            ("session.list", "read"),
            ("session.unread.list", "read"),
            ("session.scroll", "mutate_local"),
            ("session.current", "read"),
            ("session.switch", "mutate_local"),
            ("session.search", "mutate_local"),
            ("session.search.clear", "mutate_local"),
            ("session.pin", "mutate_local"),
            ("session.mute", "mutate_local"),
            ("session.mark_read", "mutate_local"),
            ("session.digest", "mutate_local"),
            ("message.list", "read"),
            ("message.filter", "read"),
            ("message.export", "read"),
            ("message.list_since", "mutate_local"),
            ("message.history.load_more", "mutate_local"),
            ("message.scroll_bottom", "mutate_local"),
            ("message.copy_text", "mutate_local"),
            ("message.voice.transcribe", "mutate_local"),
            ("message.voice.transcribe_batch", "mutate_local"),
            ("message.wait_reply", "read"),
            ("message.media.open", "mutate_local"),
            ("message.media.extract", "mutate_local"),
            ("message.media.extract_batch", "mutate_local"),
            ("message.draft.get", "read"),
            ("message.draft.set", "mutate_local"),
            ("message.send", "external_write"),
            ("message.send_at", "external_write"),
            ("message.send_image", "external_write"),
            ("message.send_files", "external_write"),
            ("message.quote_reply", "external_write"),
            ("message.forward", "external_write"),
            ("message.recall", "destructive"),
            ("group.members.list", "read"),
            ("group.announcement.get", "read"),
            ("listener.list", "read"),
            ("listener.mode.set", "mutate_local"),
            ("listener.add", "mutate_local"),
            ("listener.remove", "mutate_local"),
            ("listener.start", "mutate_local"),
            ("listener.stop", "mutate_local"),
            ("shadow.search", "read"),
            ("shadow.status", "read"),
            ("event.poll", "read"),
        ]
        entries = [CapabilityEntry(a, "available", r) for a, r in available]
        entries.append(
            CapabilityEntry(
                "message.media.thumbnail",
                "available" if has_sc else "degraded",
                "read",
                reason="" if has_sc else "Screen Recording permission not granted",
                remediation="" if has_sc else "系統設定 → 隱私權與安全性 → 螢幕與系統音訊錄製",
            )
        )
        return CapabilityManifest(adapter=self.adapter_id, platform=self.platform_name, capabilities=entries)

    @staticmethod
    def _no_focus_steal() -> bool:
        import os

        return os.environ.get("WECOM_AGENT_NO_FOCUS_STEAL", "").strip().lower() in ("1", "true", "yes", "on")

    def _is_user_actively_in_wecom(self, idle_threshold_s: float = 3.0) -> bool:
        """Return True iff WeCom is currently frontmost AND user had keyboard/mouse activity within `idle_threshold_s`."""
        front_fn = getattr(ax, "get_frontmost_pid", None)
        idle_fn = getattr(ax, "get_user_idle_seconds", None)
        if front_fn is None or idle_fn is None:
            return False
        try:
            return int(front_fn() or 0) == self.pid and float(idle_fn()) < float(idle_threshold_s)
        except Exception:
            return False

    def _is_wecom_frontmost(self) -> bool:
        front_fn = getattr(ax, "get_frontmost_pid", None)
        if front_fn is None:
            return False
        try:
            return int(front_fn() or 0) == self.pid
        except Exception:
            return False

    def _user_context(
        self,
        *,
        restore_focus: bool = True,
        restore_mouse: bool = True,
        restore_clipboard: bool = False,
    ) -> Any:
        fn = getattr(ax, "preserve_user_context", None)
        if fn is None:
            return nullcontext()
        return fn(
            self.pid,
            restore_focus=restore_focus,
            restore_mouse=restore_mouse,
            restore_clipboard_flag=restore_clipboard,
        )

    def _brief_activate_if_allowed(self, action_name: str = "UI operation") -> None:
        if self._no_focus_steal():
            raise IMAdapterError(
                f"「{action_name}」在當前模式需要短暫喚起企業微信視窗，但已啟用 WECOM_AGENT_NO_FOCUS_STEAL=1。",
                code="FOCUS_STEAL_BLOCKED",
                remediation="改用純背景 Action（如 media.cache.wait / notify.webhook.send / message.send），或關閉 WECOM_AGENT_NO_FOCUS_STEAL。",
            )
        self.activate_window()

    def _open_row_context_menu(
        self, row: int, mid_x: Optional[float], keywords: Sequence[str]
    ) -> Optional[str]:
        """Try zero-mouse AXShowMenu on row's AXTextArea first, falling back to cursor-restoring right-click."""
        click_el_fn = getattr(ax, "click_context_menu_item", None)
        get_acts_fn = getattr(ax, "get_action_names", None)
        if click_el_fn is not None and get_acts_fn is not None:
            for cell in ax.get_children(row):
                for ch in ax.get_children(cell):
                    if ax.get_str(ch, "AXRole") == "AXTextArea" and "AXShowMenu" in get_acts_fn(ch):
                        chosen = click_el_fn(self._app, ch, keywords, pid=self.pid)
                        if chosen:
                            return chosen
                        break
        pt = self._find_row_bubble_point(row, mid_x)
        if not pt:
            return None
        return ax.click_context_menu_at(self._app, pt[0], pt[1], keywords, pid=self.pid)

    def activate_window(self) -> bool:
        with self._ui_lock:
            act_fn = getattr(ax, "activate_pid", None)
            activated = bool(act_fn(self.pid)) if act_fn is not None else False
            if not activated:
                subprocess.run(
                    ["osascript", "-e", 'tell application id "com.tencent.WeWorkMac" to activate'],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            win = self._main_window()
            ax.set_bool(self._app, "AXFrontmost", True)
            ax.perform_action(win, "AXRaise")
            time.sleep(0.06 if activated else 0.12)
            return True

    def minimize_window(self) -> bool:
        with self._ui_lock:
            panes = self._locate_panes()
            btn = panes.get("minimize_btn")
            if not btn:
                return False
            return ax.perform_action(btn, "AXPress") == 0

    def switch_nav_tab(self, tab: Union[str, int]) -> bool:
        with self._ui_lock:
            panes = self._locate_panes()
            table = panes.get("nav_table")
            if not table:
                raise IMAdapterError("找不到左側導覽列 AXTable。", code="UI_STRUCTURE_CHANGED")
            idx = tab if isinstance(tab, int) else NAV_TAB_INDEX.get(str(tab).lower())
            if idx is None:
                raise IMAdapterError(f"不支援的導覽列名稱：{tab}", code="INVALID_PARAMS")
            rows = ax.get_rows(table)
            if not (0 <= idx < len(rows)):
                raise IMAdapterError(f"導覽列索引超出範圍：{idx}", code="INVALID_PARAMS")
            err = ax.set_bool(rows[idx], "AXSelected", True)
            if err != 0:
                cells = ax.get_children(rows[idx])
                if cells:
                    for ch in ax.get_children(cells[0]):
                        if ax.get_str(ch, "AXRole") == "AXButton":
                            ax.perform_action(ch, "AXPress")
                            return True
            return err == 0

    # --- 2. Sessions & Navigation ---

    def get_current_chat(self) -> str:
        with self._ui_lock:
            panes = self._locate_panes()
            tf = panes.get("chat_title_field")
            title = (ax.get_str(tf, "AXValue") or "").strip() if tf else ""
            if title:
                return title
            # Fallback to AXSelectedRows of session_table (works for 1-on-1, group, and app chats)
            st = panes.get("session_table")
            if st:
                sel = ax.get_array(st, "AXSelectedRows")
                if sel:
                    cells = ax.get_children(sel[0])
                    if cells:
                        for ch in ax.get_children(cells[0]):
                            if ax.get_str(ch, "AXRole") == "AXStaticText":
                                v = (ax.get_str(ch, "AXValue") or "").strip()
                                if v:
                                    return v
            return ""

    @staticmethod
    def _table_viewport_y(table: int, window: Optional[int]) -> Optional[Tuple[float, float]]:
        """Return visible vertical (top, bottom) bounds of table's enclosing AXScrollArea."""
        err, parent_raw = ax.get_attr_raw(table, "AXParent")
        if err == 0 and parent_raw:
            parent = ax.AXRef(parent_raw, retain=False)
            pt = ax.get_point(parent)
            sz = ax.get_size(parent)
            if pt and sz and sz[1] > 40:
                return (pt[1], pt[1] + sz[1])
        if window:
            pt = ax.get_point(window)
            sz = ax.get_size(window)
            if pt and sz and sz[1] > 40:
                return (pt[1], pt[1] + sz[1])
        return None

    def has_foreground_waiters(self) -> bool:
        return self._fg_waiting > 0

    def begin_foreground_wait(self) -> None:
        with self._fg_counter_lock:
            self._fg_waiting += 1

    def end_foreground_wait(self) -> None:
        with self._fg_counter_lock:
            self._fg_waiting = max(0, self._fg_waiting - 1)

    def list_sessions_background(self, limit: int = 30, offset: int = 0) -> List[ChatSession]:
        return self.list_sessions(limit=limit, offset=offset, _bg=True)

    def get_messages_background(self, limit: int = 30) -> List[ChatMessage]:
        return self.get_messages(limit=limit, _bg=True)

    def list_sessions(self, limit: int = 30, offset: int = 0, _bg: bool = False) -> List[ChatSession]:
        lock_ctx = self._ui_lock if _bg else self._fg_lock()
        with lock_ctx:
            panes = self._locate_panes()
            table = panes.get("session_table")
            if not table:
                raise IMAdapterError("找不到左側會話列表 AXTable。", code="UI_STRUCTURE_CHANGED")
            vp_y = self._table_viewport_y(table, panes.get("window"))
            for attempt in range(2):
                rows = ax.get_rows(table)
                results: List[ChatSession] = []
                for idx, row in enumerate(rows[offset:], start=offset):
                    if _bg and self._fg_waiting > 0:
                        return []
                    if len(results) >= limit:
                        break
                    cells = ax.get_children(row)
                    if not cells:
                        continue
                    texts: List[str] = []
                    unread = ""
                    avatar_rect: Optional[Dict[str, int]] = None
                    for ch in ax.get_children(cells[0]):
                        attrs = ax.get_multi_attrs(ch, ("AXRole", "AXValue", "AXTitle"))
                        role = attrs.get("AXRole")
                        if role == "AXStaticText":
                            texts.append(str(attrs.get("AXValue") or "").strip())
                        elif role == "AXButton":
                            t = str(attrs.get("AXTitle") or "").strip()
                            if t:
                                unread = t
                        elif role == "AXImage" and not _bg and avatar_rect is None:
                            g = ax.get_multi_attrs(ch, ("AXSize", "AXPosition"))
                            sz = g.get("AXSize")
                            if sz and 32 <= sz[0] <= 54 and 32 <= sz[1] <= 54:
                                pt = g.get("AXPosition")
                                in_vp = (
                                    pt is not None
                                    and (
                                        (vp_y[0] <= pt[1] and pt[1] + sz[1] <= vp_y[1])
                                        if vp_y
                                        else pt[1] >= 0
                                    )
                                )
                                if in_vp and pt:
                                    avatar_rect = {
                                        "x": int(round(pt[0])),
                                        "y": int(round(pt[1])),
                                        "w": int(round(sz[0])),
                                        "h": int(round(sz[1])),
                                    }
                    if not texts or not texts[0]:
                        continue
                    preview_txt = texts[1] if len(texts) > 1 else ""
                    if not unread and re.match(r"^\[(?:\d+[条條]|有人@我|有[全全体體]消息)\]", preview_txt):
                        unread = "•"
                    results.append(
                        ChatSession(
                            index=idx,
                            name=texts[0],
                            preview=preview_txt,
                            time=texts[2] if len(texts) > 2 else "",
                            unread=unread,
                            avatar_rect=avatar_rect,
                        )
                    )
                if len(results) >= min(limit, max(1, len(rows) - offset - 2)) or attempt == 1:
                    if offset == 0 and len(results) >= 2:
                        self._mark_pinned_prefix(results)
                    return results
                time.sleep(0.12)
            if offset == 0 and len(results) >= 2:
                self._mark_pinned_prefix(results)
            return results

    @staticmethod
    def _mark_pinned_prefix(sessions: List[ChatSession]) -> None:
        """Detect WeCom's pinned-chats prefix via the timestamp monotonicity break (pinned desc | unpinned desc)."""
        from ...core.timeparse import parse_wecom_timestamp
        from datetime import datetime, timedelta

        now = datetime.now()
        parsed = [parse_wecom_timestamp(s.time, now=now) for s in sessions]
        split_idx = -1
        for i in range(1, len(parsed)):
            cur_dt = parsed[i]
            prev_dt = parsed[i - 1]
            if cur_dt is not None and prev_dt is not None:
                if cur_dt > prev_dt + timedelta(minutes=2):
                    split_idx = i
                    break
        if split_idx > 0:
            for i in range(split_idx):
                sessions[i].pinned = True

    def activity_fingerprint(self) -> int:
        return ax.probe_wecom_activity_mtime_ns()

    def session_total_count(self) -> int:
        return self.get_session_total_count()

    def user_idle_seconds(self) -> float:
        return ax.get_user_idle_seconds()

    def get_session_total_count(self) -> int:
        """Fast count of total rows in WeCom's session_table without scrolling."""
        with self._ui_lock:
            panes = self._locate_panes()
            table = panes.get("session_table")
            if not table:
                return 0
            return len(ax.get_rows(table))

    def get_user_idle_seconds(self) -> float:
        return ax.get_user_idle_seconds()

    def list_unread_sessions(self, limit: int = 50, include_muted: bool = True) -> List[ChatSession]:
        with self._ui_lock:
            panes = self._locate_panes()
            table = panes.get("session_table")
            if not table:
                return []
            rows = ax.get_rows(table)
            results: List[ChatSession] = []
            for idx, row in enumerate(rows[:limit]):
                cells = ax.get_children(row)
                if not cells:
                    continue
                texts: List[str] = []
                unread = ""
                muted = False
                for ch in ax.get_children(cells[0]):
                    role = ax.get_str(ch, "AXRole")
                    if role == "AXStaticText":
                        texts.append((ax.get_str(ch, "AXValue") or "").strip())
                    elif role == "AXButton":
                        t = (ax.get_str(ch, "AXTitle") or "").strip()
                        if t:
                            unread = t
                    elif role == "AXImage":
                        d = (ax.get_str(ch, "AXDescription") or "").lower()
                        if "mute" in d or "disturb" in d or "silent" in d:
                            muted = True
                preview_txt = texts[1] if len(texts) > 1 else ""
                if not unread and include_muted and re.match(r"^\[(?:\d+[条條]|有人@我|有[全全体體]消息)\]", preview_txt):
                    unread = "•"
                    muted = True
                if unread and (include_muted or not muted) and texts and texts[0]:
                    results.append(
                        ChatSession(
                            index=idx,
                            name=texts[0],
                            preview=preview_txt,
                            time=texts[2] if len(texts) > 2 else "",
                            unread=unread,
                        )
                    )
            return results

    def scroll_sessions(self, direction: str = "down", steps: int = 5) -> bool:
        with self._ui_lock:
            panes = self._locate_panes()
            sb = panes.get("session_scrollbar")
            if not sb:
                return False
            cur = ax.get_float(sb, "AXValue") or 0.0
            delta = 0.03 * steps
            nxt = max(0.0, min(1.0, cur + delta if direction == "down" else cur - delta))
            return ax.set_float(sb, "AXValue", nxt) == 0

    def switch_chat(
        self, target: str, exact: bool = False, row_index: Optional[int] = None
    ) -> bool:
        with self._fg_lock():
            panes = self._locate_panes()
            title_field = panes.get("chat_title_field")
            # Ultra-fast no-op if already on the exact requested chat
            if title_field:
                cur_fast = (ax.get_str(title_field, "AXValue") or "").strip()
                if cur_fast and ((exact and cur_fast == target) or (not exact and cur_fast == target)):
                    return True
            target_row = self._find_session_row(target, exact=exact, row_index=row_index)
            if target_row is not None:
                err = ax.set_bool(target_row, "AXSelected", True)
                if err == 0:
                    matched = False
                    sess_table = panes.get("session_table")
                    # Poll lightweight title_field + AXSelectedRows directly (~1-2ms) without re-walking the window tree!
                    for _ in range(10):
                        time.sleep(0.025)
                        cur = (ax.get_str(title_field, "AXValue") or "").strip() if title_field else ""
                        if not cur and sess_table:
                            sel = ax.get_array(sess_table, "AXSelectedRows")
                            if sel:
                                scells = ax.get_children(sel[0])
                                if scells:
                                    for sch in ax.get_children(scells[0]):
                                        if ax.get_str(sch, "AXRole") == "AXStaticText":
                                            cur = (ax.get_str(sch, "AXValue") or "").strip()
                                            if cur:
                                                break
                        if cur and ((exact and cur == target) or (not exact and (cur == target or target in cur))):
                            matched = True
                            break
                    if exact and not matched:
                        self._invalidate_panes_cache()
                        cur = (self.get_current_chat() or "").strip()
                        if cur != target:
                            return False
                    # Anchor switched chat at bottom (latest messages) using existing msg_scrollbar ref when valid
                    sb_after = panes.get("msg_scrollbar")
                    if not sb_after:
                        panes_after = self._locate_panes(force_refresh=True)
                        sb_after = panes_after.get("msg_scrollbar")
                    if sb_after:
                        cur_sb = ax.get_float(sb_after, "AXValue")
                        if cur_sb is None or cur_sb < 0.99:
                            ax.set_float(sb_after, "AXValue", 1.0)
                            time.sleep(0.03)
                    return True

            sf = panes.get("search_field")
            if not sf:
                return False
            ax.set_bool(sf, "AXFocused", True)
            time.sleep(0.06)
            ax.set_str(sf, "AXValue", target)
            time.sleep(0.45)
            ax.send_key_to_pid(self.pid, ax.KEYCODE_RETURN)
            time.sleep(0.28)
            # Clean up search field and restore composer focus so intra-WeCom typing isn't stuck in search bar
            try:
                if (ax.get_str(sf, "AXValue") or "").strip():
                    ax.set_str(sf, "AXValue", "")
            except Exception:
                pass
            self._invalidate_panes_cache()
            cur_after = (self.get_current_chat() or "").strip()
            ok_switch = (cur_after == target) if exact else (bool(cur_after) and target in cur_after)
            if ok_switch:
                inp = self._locate_panes().get("input_area")
                if inp:
                    ax.set_bool(inp, "AXFocused", True)
            return ok_switch

    def search_sessions(self, keyword: str, auto_open: bool = False) -> List[str]:
        with self._ui_lock:
            panes = self._locate_panes()
            sf = panes.get("search_field")
            if not sf:
                raise IMAdapterError("找不到頂部搜尋框。", code="UI_STRUCTURE_CHANGED")
            ax.set_bool(sf, "AXFocused", True)
            time.sleep(0.08)
            ax.set_str(sf, "AXValue", keyword)
            time.sleep(0.45)
            if auto_open:
                ax.send_key_to_pid(self.pid, ax.KEYCODE_RETURN)
                time.sleep(0.3)
                return [self.get_current_chat()]
            # Return matching sessions currently visible
            matches = [s.name for s in self.list_sessions(limit=50) if keyword.lower() in s.name.lower()]
            return matches

    def clear_search(self) -> bool:
        with self._ui_lock:
            panes = self._locate_panes()
            sf = panes.get("search_field")
            if sf:
                ax.set_str(sf, "AXValue", "")
            ax.send_key_to_pid(self.pid, ax.KEYCODE_ESCAPE)
            return True

    def _session_context_action(self, target: str, keywords: Sequence[str]) -> bool:
        with self._ui_lock:
            row = self._find_session_row(target)
            if not row:
                raise IMAdapterError(f"找不到會話：{target}", code="TARGET_NOT_FOUND")
            with self._user_context(restore_focus=True, restore_mouse=True):
                self._brief_activate_if_allowed("session context menu")
                chosen = ax.click_context_menu_item(self._app, row, keywords, pid=self.pid)
                return chosen is not None

    def pin_session(self, target: str, pinned: bool = True) -> bool:
        kws = ["置顶", "置頂", "Pin"] if pinned else ["取消置顶", "取消置頂", "Unpin"]
        return self._session_context_action(target, kws)

    def mute_session(self, target: str, muted: bool = True) -> bool:
        kws = ["消息免打扰", "訊息免打擾", "Mute"] if muted else ["开启新消息提醒", "取消免打扰", "Unmute"]
        return self._session_context_action(target, kws)

    def mark_session_read(self, target: str, read: bool = True) -> bool:
        if read:
            # Zero-focus fast path: selecting the chat via AXSelected=True clears its unread badge
            # completely in the background without activating WeCom or opening a context menu!
            with self._fg_lock():
                orig_chat = ""
                try:
                    orig_chat = self.get_current_chat()
                except Exception:
                    orig_chat = ""
                try:
                    if self.switch_chat(target, exact=True):
                        time.sleep(0.15)
                        return True
                finally:
                    if orig_chat and orig_chat != target:
                        try:
                            self.switch_chat(orig_chat, exact=True)
                        except Exception:
                            pass
        kws = ["标为已读", "標為已讀", "Mark as Read"] if read else ["标为未读", "標為未讀", "Mark as Unread"]
        return self._session_context_action(target, kws)

    # --- 3. Messages: Read & History & Media ---

    def get_messages(
        self, target: Optional[str] = None, limit: int = 30, _bg: bool = False
    ) -> List[ChatMessage]:
        lock_ctx = self._ui_lock if _bg else self._fg_lock()
        with lock_ctx:
            if target:
                cur_chat = self.get_current_chat()
                if cur_chat != target:
                    self.switch_chat(target)
            panes = self._locate_panes()
            table = panes.get("msg_table")
            if not table:
                raise IMAdapterError("找不到訊息列表 AXTable。", code="UI_STRUCTURE_CHANGED")
            table_pos = ax.get_point(table)
            table_size = ax.get_size(table)
            mid_x = (table_pos[0] + table_size[0] / 2.0) if (table_pos and table_size) else None
            msg_vp_y = self._table_viewport_y(table, panes.get("window"))
            has_member_table = "member_table" in panes

            rows = ax.get_rows(table)
            # AppKit AXRows is strictly ordered 0..N-1 (oldest -> newest); NEVER re-sort by Y
            # because unmaterialized offscreen rows can return None point and invert past newest rows!
            sliced = rows[-limit:] if limit > 0 else rows
            start_idx = max(0, len(rows) - len(sliced))

            _NON_SENDER_BTN_TITLES = frozenset(
                (
                    "按钮",
                    "按鈕",
                    "Button",
                    "转发",
                    "轉發",
                    "下载",
                    "下載",
                    "更多",
                    "播放",
                    "暂停",
                    "暫停",
                    "重新编辑",
                    "重新編輯",
                    "打开",
                    "打開",
                    "保存",
                    "查看",
                )
            )

            # Pass 1: collect raw AX signals and message classification for every row
            parsed_rows: List[Dict[str, Any]] = []
            for offset, row in enumerate(sliced):
                if _bg and self._fg_waiting > 0:
                    return []
                orig_idx = start_idx + offset
                cells = ax.get_children(row)
                if not cells:
                    continue
                children = ax.get_children(cells[0])

                raw_text_areas: List[Tuple[str, Optional[Tuple[float, float]], Optional[Tuple[float, float]]]] = []
                static_texts: List[str] = []
                img_descs: List[str] = []
                avatar_x: Optional[float] = None
                avatar_y: Optional[float] = None
                large_img_rect: Optional[Dict[str, int]] = None
                has_button = False
                sender_btn_title = ""
                small_icon_btns: List[Tuple[Tuple[float, float], Tuple[float, float]]] = []
                empty_btns_all: List[Tuple[Optional[Tuple[float, float]], Optional[Tuple[float, float]]]] = []
                static_text_entries: List[Tuple[str, Optional[Tuple[float, float]]]] = []
                play_icon_y: Optional[float] = None
                has_any_2x2_btn = False
                quote_btn_bottom: Optional[float] = None
                extra_img_count = 0

                for ch in children:
                    attrs = ax.get_multi_attrs(
                        ch, ("AXRole", "AXValue", "AXTitle", "AXDescription", "AXPosition", "AXSize")
                    )
                    role = attrs.get("AXRole")
                    if role == "AXTextArea":
                        v = str(attrs.get("AXValue") or "").strip()
                        if v:
                            raw_text_areas.append((v, attrs.get("AXPosition"), attrs.get("AXSize")))
                    elif role == "AXStaticText":
                        v = str(attrs.get("AXValue") or "").strip()
                        if v:
                            static_texts.append(v)
                            static_text_entries.append((v, attrs.get("AXPosition")))
                    elif role == "AXImage":
                        d = str(attrs.get("AXDescription") or "").strip()
                        if d:
                            img_descs.append(d)
                            if "play action" in d.lower() and attrs.get("AXPosition") and play_icon_y is None:
                                play_icon_y = float(attrs["AXPosition"][1])
                        sz = attrs.get("AXSize")
                        if sz:
                            w, h = sz
                            pt = attrs.get("AXPosition")
                            if avatar_x is None and 20 <= w <= 42 and 20 <= h <= 42 and not d:
                                if pt:
                                    avatar_x, avatar_y = pt[0], pt[1]
                            else:
                                extra_img_count += 1
                                if (w > 45 or h > 45) and large_img_rect is None and pt:
                                    large_img_rect = {
                                        "x": int(round(pt[0])),
                                        "y": int(round(pt[1])),
                                        "w": int(round(w)),
                                        "h": int(round(h)),
                                    }
                        else:
                            extra_img_count += 1
                    elif role == "AXButton":
                        has_button = True
                        bt = str(attrs.get("AXTitle") or "").strip()
                        bsz = attrs.get("AXSize")
                        bpt = attrs.get("AXPosition")
                        if bsz and bsz[0] <= 4 and bsz[1] <= 4:
                            has_any_2x2_btn = True
                        if not bt:
                            empty_btns_all.append((bpt, bsz))
                            if bsz and 14 <= bsz[0] <= 26 and 14 <= bsz[1] <= 26 and bpt:
                                small_icon_btns.append((bpt, bsz))
                        elif bt in ("按钮", "按鈕", "Button"):
                            if bsz and bsz[1] > 4 and bpt and quote_btn_bottom is None:
                                quote_btn_bottom = bpt[1] + bsz[1]
                        elif not sender_btn_title and bt not in _NON_SENDER_BTN_TITLES:
                            # Accept BOTH laid-out (12..28px) AND unmaterialized (2x2) group sender buttons!
                            if bsz is None or bsz[1] <= 30:
                                sender_btn_title = bt

                # Separate WeCom emoji reaction pills ([20x20 emoji AXButton] + [h<=20 AXTextArea reactor names])
                # so reactions never hijack image/media rows or count as self read-receipt buttons!
                body_text_entries: List[Tuple[str, Optional[Tuple[float, float]], Optional[Tuple[float, float]]]] = []
                reactions: List[Dict[str, Any]] = []
                reaction_top_y: Optional[float] = None
                matched_react_pts: set = set()
                for v, pt, sz in raw_text_areas:
                    matched_btn = None
                    if pt and sz and sz[1] <= 20.5 and small_icon_btns:
                        for bpt, bsz in small_icon_btns:
                            if (
                                abs(pt[1] - bpt[1]) <= 8.0
                                and pt[0] >= bpt[0] - 4.0
                                and (avatar_y is None or bpt[1] >= avatar_y + 18.0)
                            ):
                                matched_btn = (bpt, bsz)
                                break
                    if matched_btn is not None:
                        bpt, bsz = matched_btn
                        matched_react_pts.add((round(bpt[0], 1), round(bpt[1], 1)))
                        if reaction_top_y is None or bpt[1] < reaction_top_y:
                            reaction_top_y = bpt[1]
                        in_vp = (msg_vp_y[0] <= bpt[1] and bpt[1] + bsz[1] <= msg_vp_y[1]) if msg_vp_y else (bpt[1] >= 0)
                        reactions.append(
                            {
                                "label": v,
                                "rect": (
                                    {
                                        "x": int(round(bpt[0])),
                                        "y": int(round(bpt[1])),
                                        "w": int(round(bsz[0])),
                                        "h": int(round(bsz[1])),
                                    }
                                    if in_vp
                                    else None
                                ),
                            }
                        )
                    else:
                        body_text_entries.append((v, pt, sz))
                text_areas = [e[0] for e in body_text_entries]

                # Classify remaining non-reaction empty-title AXButtons strictly by pixel geometry:
                #   (15, 15)        -> 1-on-1 SELF read-receipt checkmark (never on other's messages)
                #   (17..22, 14..19)-> Group SELF read-receipt pill (in 1-on-1, 18x18 on file is download button!)
                #   (<=4, <=4)      -> Unmaterialized read-receipt (or download on file)
                has_btn_15 = False
                has_btn_group_receipt = False
                has_btn_unmat_2x2 = False
                receipt_btn_x: Optional[float] = None
                for bpt, bsz in empty_btns_all:
                    if bpt and (round(bpt[0], 1), round(bpt[1], 1)) in matched_react_pts:
                        continue
                    if not bsz:
                        continue
                    bw, bh = bsz
                    if 13 <= bw <= 17 and 13 <= bh <= 17:
                        has_btn_15 = True
                        if bpt and receipt_btn_x is None:
                            receipt_btn_x = bpt[0]
                    elif 17 <= bw <= 22 and 14 <= bh <= 19:
                        has_btn_group_receipt = True
                        if bpt and receipt_btn_x is None:
                            receipt_btn_x = bpt[0]
                    elif bw <= 4 and bh <= 4:
                        has_btn_unmat_2x2 = True

                # Avatar X is ONLY trustworthy when the row is genuinely laid out ON-SCREEN!
                # Offscreen AppKit NSTableCellViews reuse stale left/right coordinates without layoutSubviews().
                av_in_vp = bool(
                    avatar_x is not None
                    and avatar_y is not None
                    and not has_any_2x2_btn
                    and (
                        (msg_vp_y[0] - 4.0 <= avatar_y <= msg_vp_y[1] - 24.0)
                        if msg_vp_y
                        else (avatar_y >= 0)
                    )
                )

                # Separate timestamps from card titles / file sizes / quoted authors / durations
                ts_candidates = [t for t in static_texts if is_timestamp_text(t)]
                non_ts_texts = [t for t in static_texts if not is_timestamp_text(t)]
                ts = ts_candidates[0] if ts_candidates else ""

                def _classify_file_type(fname: str, desc: str = "") -> str:
                    ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
                    dl = desc.lower()
                    if "video" in dl or ext in ("mov", "mp4", "mkv", "avi", "webm", "m4v"):
                        return "video"
                    if "pdf" in dl or ext == "pdf":
                        return "pdf"
                    if "ppt" in dl or "powerpoint" in dl or ext in ("ppt", "pptx", "key"):
                        return "ppt"
                    if "excel" in dl or "sheet" in dl or ext in ("xls", "xlsx", "csv", "numbers"):
                        return "sheet"
                    if "word" in dl or "doc" in dl or ext in ("doc", "docx", "txt", "md", "pages", "rtf"):
                        return "doc"
                    if "zip" in dl or ext in ("zip", "rar", "7z", "tar", "gz"):
                        return "zip"
                    if ext in ("py", "js", "ts", "tsx", "jsx", "go", "rs", "java", "json", "yaml", "yml", "sql", "sh", "html", "css"):
                        return "code"
                    return "file"

                _file_size_re = re.compile(r"^\d+(?:\.\d+)?\s*[KMGT]?B?$", re.I)
                _file_ext_re = re.compile(
                    r"\.(?:pptx?|docx?|xlsx?|csv|pdf|zip|rar|7z|tar|gz|mp4|mov|mkv|avi|webm|txt|md|json|yaml|yml|log|key|pages|numbers|png|jpe?g|gif|webp|dmg|pkg|apk|ipa)$",
                    re.I,
                )

                quote_labels = [t for t in non_ts_texts if t.endswith((":", "："))]
                has_quoted_reply = bool(quote_labels and text_areas)

                file_img_desc = next((d.lower() for d in img_descs if d.lower().startswith("file")), "")
                is_file_size_card = (
                    not text_areas
                    and len(non_ts_texts) >= 2
                    and bool(_file_size_re.match(non_ts_texts[1]))
                )
                is_forward_card = (
                    not text_areas
                    and len(non_ts_texts) >= 1
                    and (
                        non_ts_texts[0].endswith(("聊天记录", "聊天記錄", "Chat History"))
                        or (len(non_ts_texts) >= 2 and "\n" in non_ts_texts[1])
                    )
                )

                msg_type = "unknown"
                content = ""
                quote_obj: Optional[Dict[str, Any]] = None
                card_obj: Optional[Dict[str, Any]] = None
                voice_side: Optional[bool] = None
                row_pt: Optional[Tuple[float, float]] = None
                row_sz: Optional[Tuple[float, float]] = None

                # Check quoted rich-media/file replies FIRST so reply text in text_areas is never lost!
                if has_quoted_reply and (
                    file_img_desc
                    or any(
                        _file_size_re.match(t.strip()) or _file_ext_re.search(t.strip())
                        for t in non_ts_texts[non_ts_texts.index(quote_labels[0]) + 1 :]
                    )
                ):
                    q_author_raw = quote_labels[0].strip()
                    q_idx = non_ts_texts.index(quote_labels[0])
                    q_after = [t.strip() for t in non_ts_texts[q_idx + 1 :] if t.strip() and t.strip() != q_author_raw]
                    q_fname = q_after[0] if q_after else "[檔案]"
                    q_fsize = q_after[1] if len(q_after) > 1 and _file_size_re.match(q_after[1]) else ""
                    if not q_fsize and len(q_after) > 1:
                        q_fsize = next((t for t in q_after[1:] if _file_size_re.match(t)), "")
                    reply_areas = list(text_areas)
                    if _file_size_re.match(q_fname) and len(reply_areas) >= 2:
                        q_fsize = q_fname
                        q_fname = reply_areas[0].strip()
                        reply_areas = reply_areas[1:]
                    elif len(reply_areas) >= 2 and reply_areas[0].strip() == q_fname:
                        reply_areas = reply_areas[1:]
                    q_ftype = _classify_file_type(q_fname, file_img_desc)
                    msg_type = "text"
                    quote_obj = {
                        "author": q_author_raw,
                        "text": f"[檔案] {q_fname}" + (f" ({q_fsize})" if q_fsize else ""),
                        "card": {"kind": "file", "title": q_fname, "subtitle": q_fsize, "file_type": q_ftype},
                    }
                    reply_body = "\n".join(
                        t.replace("\ufffc", "[表情]").strip() for t in reply_areas if t.strip()
                    ).strip()
                    content = reply_body or quote_obj["text"]
                elif has_quoted_reply and any("play action" in d.lower() for d in img_descs):
                    q_author_raw = quote_labels[0].strip()
                    dur_cands = [t for t in non_ts_texts if re.match(r"^\d+:\d+$", t)]
                    dur = dur_cands[-1] if dur_cands else ""
                    msg_type = "text"
                    quote_obj = {"author": q_author_raw, "text": f"[影片 {dur}]".strip(), "media_kind": "video"}
                    content = "\n".join(t.replace("\ufffc", "[表情]").strip() for t in text_areas if t.strip()).strip()
                elif has_quoted_reply and large_img_rect is not None:
                    q_author_raw = quote_labels[0].strip()
                    msg_type = "text"
                    quote_obj = {"author": q_author_raw, "text": "[圖片]", "media_kind": "image"}
                    content = "\n".join(t.replace("\ufffc", "[表情]").strip() for t in text_areas if t.strip()).strip()
                elif any("voice" in d.lower() for d in img_descs) and not has_quoted_reply:
                    msg_type = "voice"
                    dur_candidates = [t for t in non_ts_texts if t.endswith(('"', "”", "'")) or re.match(r"^\d+$", t)]
                    dur = dur_candidates[-1] if dur_candidates else (non_ts_texts[-1] if non_ts_texts else "")
                    existing_tx = "\n".join(
                        t for t in text_areas if t and t not in ("转换完成", "轉換完成")
                    ).strip()
                    content = f"[語音 {dur}]\n{existing_tx}" if existing_tx else f"[語音 {dur}]".strip()
                    if any("right" in d.lower() for d in img_descs):
                        voice_side = True
                    elif any("left" in d.lower() for d in img_descs):
                        voice_side = False
                elif any("play action" in d.lower() for d in img_descs):
                    msg_type = "video"
                    _dur_re = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?$")
                    # On macOS WeCom, the time divider sits ABOVE the play icon while the video duration badge sits BELOW it.
                    # Same-minute burst videos have NO time divider, so their only `MM:SS` text is the duration badge!
                    dur_below_play = [
                        t
                        for t, pt in static_text_entries
                        if _dur_re.match(t) and pt is not None and play_icon_y is not None and pt[1] > play_icon_y
                    ]
                    divider_above_play = [
                        t
                        for t, pt in static_text_entries
                        if is_timestamp_text(t) and (pt is None or play_icon_y is None or pt[1] < play_icon_y)
                    ]
                    if dur_below_play:
                        dur = dur_below_play[-1]
                        ts = divider_above_play[0] if divider_above_play else ""
                    else:
                        dur_candidates = [t for t in non_ts_texts if _dur_re.match(t)]
                        if not dur_candidates and len(ts_candidates) >= 2 and _dur_re.match(ts_candidates[-1]):
                            dur_candidates = [ts_candidates[-1]]
                        elif not dur_candidates and len(ts_candidates) == 1 and _dur_re.match(ts_candidates[0]):
                            # Every WeCom video bubble has a duration badge (`MM:SS` / `HH:MM:SS`).
                            # On offscreen rows with no time divider, a lone `10:21` / `00:03` text is
                            # the video duration badge, NEVER a "today HH:MM" chat timestamp!
                            dur_candidates = [ts_candidates[0]]
                            ts = ""
                        dur = dur_candidates[-1] if dur_candidates else (non_ts_texts[-1] if non_ts_texts else "")
                    content = f"[影片 {dur}]".strip()
                    row_pt = ax.get_point(row)
                    row_sz = ax.get_size(row)
                elif file_img_desc or is_file_size_card:
                    msg_type = "file"
                    fname = non_ts_texts[0] if non_ts_texts else "[檔案]"
                    fsize = non_ts_texts[1] if len(non_ts_texts) > 1 else ""
                    ftype = _classify_file_type(fname, file_img_desc)
                    card_obj = {"kind": "file", "title": fname, "subtitle": fsize, "file_type": ftype}
                    content = f"[檔案] {fname}" + (f" ({fsize})" if fsize else "")
                elif is_forward_card:
                    msg_type = "forward"
                    ftitle = non_ts_texts[0]
                    flines = [ln.strip() for ln in "\n".join(non_ts_texts[1:]).splitlines() if ln.strip()][:6]
                    card_obj = {"kind": "forward", "title": ftitle, "lines": flines}
                    content = f"[聊天記錄] {ftitle}"
                elif large_img_rect is not None:
                    msg_type = "image"
                    content = f"[圖片 {large_img_rect['w']}×{large_img_rect['h']}]"
                elif text_areas:
                    joined_text = "\n".join(text_areas)
                    cleaned_text = joined_text.replace("\ufffc", "").strip()
                    quote_labels = [t for t in non_ts_texts if t.endswith((":", "："))]
                    is_rich_form_card = (
                        avatar_x is not None
                        and not quote_labels
                        and len(text_areas) >= 3
                        and (
                            extra_img_count > 0
                            or any(
                                k in joined_text
                                for k in (
                                    "邀请大家参与收集",
                                    "邀請大家參與收集",
                                    "收集表",
                                    "在线表格",
                                    "在線表格",
                                    "智能表格",
                                    "微盘",
                                    "微盤",
                                )
                            )
                        )
                    )
                    if (
                        avatar_x is None
                        and extra_img_count == 0
                        and not sender_btn_title
                        and not has_button
                        and len(text_areas) == 1
                        and "\ufffc" not in joined_text
                    ):
                        # Centered system / recall / group-event notices in WeCom have ZERO AXImages & ZERO buttons
                        msg_type = "system"
                        content = cleaned_text or joined_text
                    elif not cleaned_text and "\ufffc" in joined_text:
                        msg_type = "attachment"
                        content = "[表情]"
                    elif is_rich_form_card:
                        msg_type = "card"
                        c_title = text_areas[0]
                        c_sub = text_areas[1]
                        rest = text_areas[2:]
                        c_items: List[str] = []
                        ri = 0
                        while ri < len(rest):
                            if re.match(r"^\d+$", rest[ri]) and ri + 1 < len(rest):
                                c_items.append(f"{rest[ri]}  {rest[ri + 1]}")
                                ri += 2
                            else:
                                c_items.append(rest[ri])
                                ri += 1
                        c_kind = (
                            "form"
                            if any(k in joined_text for k in ("收集", "表單", "表单", "問卷", "问卷"))
                            else ("sheet" if any(k in joined_text for k in ("表格", "sheet")) else "doc")
                        )
                        card_obj = {"kind": c_kind, "title": c_title, "subtitle": c_sub, "items": c_items[:6]}
                        content = f"[{c_title}] {c_sub}" + (f" · {c_items[0]}" if c_items else "")
                    else:
                        msg_type = "text"
                        if quote_labels and len(text_areas) >= 2:
                            q_author_raw = quote_labels[0].strip()
                            q_author_clean = q_author_raw.rstrip(":：").strip()
                            if quote_btn_bottom is not None and all(e[1] is not None for e in body_text_entries):
                                q_parts = [
                                    e[0].replace("\ufffc", "[表情]").strip()
                                    for e in body_text_entries
                                    if e[1][1] < quote_btn_bottom + 4.0 and e[0].strip().rstrip(":：").strip() != q_author_clean
                                ]
                                reply_parts = [
                                    e[0].replace("\ufffc", "[表情]").strip()
                                    for e in body_text_entries
                                    if e[1][1] >= quote_btn_bottom + 4.0 and e[0].strip()
                                ]
                                reply_body = "\n".join(reply_parts).strip() or text_areas[-1].replace("\ufffc", "[表情]").strip()
                            else:
                                reply_body = text_areas[-1].replace("\ufffc", "[表情]").strip()
                                q_parts = [
                                    t.replace("\ufffc", "[表情]").strip()
                                    for t in text_areas[:-1]
                                    if t.strip() and t.strip().rstrip(":：").strip() != q_author_clean
                                ]
                            if not q_parts:
                                q_idx = non_ts_texts.index(quote_labels[0])
                                extra_q = [t for t in non_ts_texts[q_idx + 1 :] if t.strip() and t.strip() != q_author_raw]
                                if extra_q:
                                    q_parts = extra_q
                            q_body = "\n".join(q_parts).strip() or text_areas[0].replace("\ufffc", "[表情]").strip()
                            quote_obj = {"author": q_author_raw, "text": q_body}
                            content = reply_body or q_body
                        elif quote_labels and len(text_areas) == 1:
                            q_author_raw = quote_labels[0].strip()
                            q_idx = non_ts_texts.index(quote_labels[0])
                            extra_q = [t for t in non_ts_texts[q_idx + 1 :] if t.strip() and t.strip() != q_author_raw]
                            if extra_q:
                                quote_obj = {"author": q_author_raw, "text": "\n".join(extra_q).strip()}
                            content = text_areas[0].replace("\ufffc", "[表情]").strip()
                        else:
                            content = joined_text.replace("\ufffc", "[表情]").strip()
                elif avatar_x is not None:
                    msg_type = "media"
                    content = "[圖片 / 媒體卡片]" if (has_button or reactions) else "[貼圖 / 媒體卡片]"
                    row_pt = ax.get_point(row)
                    row_sz = ax.get_size(row)
                elif non_ts_texts:
                    msg_type = "system"
                    content = " | ".join(non_ts_texts)
                elif extra_img_count > 0 or has_button:
                    # Offscreen unmaterialized rich-card/image rows expose a (2,2) AXImage or button;
                    # distinguish tall media rows (>48px) from pure timestamp dividers (<=48px).
                    row_sz = ax.get_size(row)
                    if row_sz and row_sz[1] > 48:
                        msg_type = "media"
                        content = "[圖片 / 媒體卡片]"
                    else:
                        continue
                else:
                    # Pure timestamp dividers & unmaterialized empty recall rows have 0 AXImages and 0 AXButtons
                    continue

                parsed_rows.append(
                    {
                        "orig_idx": orig_idx,
                        "msg_type": msg_type,
                        "content": content,
                        "ts": ts,
                        "quote_obj": quote_obj,
                        "card_obj": card_obj,
                        "reactions": reactions,
                        "reaction_top_y": reaction_top_y,
                        "sender_btn_title": sender_btn_title,
                        "voice_side": voice_side,
                        "avatar_x": avatar_x,
                        "avatar_y": avatar_y,
                        "av_in_vp": av_in_vp,
                        "large_img_rect": large_img_rect,
                        "has_btn_15": has_btn_15,
                        "has_btn_group_receipt": has_btn_group_receipt,
                        "has_btn_unmat_2x2": has_btn_unmat_2x2,
                        "receipt_btn_x": receipt_btn_x,
                        "row_pt": row_pt,
                        "row_sz": row_sz,
                    }
                )

            # Pass 2: determine chat mode (group vs self-chat vs 1-on-1)
            is_group_chat = has_member_table or any(bool(pr["sender_btn_title"]) for pr in parsed_rows)
            is_self_chat = False
            if not is_group_chat:
                chat_title = (target or self.get_current_chat() or "").strip()
                if chat_title in ("文件传输助手", "檔案傳輸助手", "File Transfer"):
                    is_self_chat = True
                else:
                    vis_non_sys = [
                        pr
                        for pr in parsed_rows
                        if pr["msg_type"] != "system" and pr["av_in_vp"] and pr["avatar_x"] is not None and mid_x is not None
                    ]
                    # Self-chat (e.g. messaging yourself) renders ALL visible bubbles on the right with ZERO 15x15 read-receipts
                    if (
                        vis_non_sys
                        and all(pr["avatar_x"] > mid_x for pr in vis_non_sys)
                        and not any(pr["has_btn_15"] for pr in parsed_rows)
                    ):
                        is_self_chat = True

            # Pass 3: mathematically strict is_self & sender attribution (NEVER trust recycled offscreen avatar_x!)
            messages: List[ChatMessage] = []
            for pr in parsed_rows:
                msg_type = pr["msg_type"]
                sender_btn_title = pr["sender_btn_title"]
                avatar_x = pr["avatar_x"]
                avatar_y = pr["avatar_y"]
                av_in_vp = pr["av_in_vp"]
                is_self: Optional[bool]
                sender = ""

                if msg_type == "system":
                    is_self = None
                elif pr["voice_side"] is not None:
                    is_self = pr["voice_side"]
                    if not is_self and sender_btn_title:
                        sender = sender_btn_title
                elif sender_btn_title:
                    # Group chat other-member row (100% reliable even when offscreen at 2x2)
                    is_self = False
                    sender = sender_btn_title
                elif is_group_chat:
                    if av_in_vp and avatar_x is not None and mid_x is not None:
                        is_self = avatar_x > mid_x
                    else:
                        # In group chats every other-member row has sender_btn_title; missing sender_btn_title => self
                        is_self = True
                elif is_self_chat:
                    is_self = True
                else:
                    # 1-on-1 chat with another person:
                    #   1. Visible on-screen row (laid out by AppKit) -> exact avatar_x > mid_x
                    #   2. Offscreen row with 15x15 read-receipt -> exact self
                    #   3. Offscreen non-file row with unmaterialized 2x2 empty button -> exact self
                    #   4. Offscreen row without read-receipt -> False (NEVER use recycled avatar_x!)
                    if av_in_vp and avatar_x is not None and mid_x is not None:
                        is_self = avatar_x > mid_x
                    elif pr["has_btn_15"]:
                        is_self = True
                    elif pr["has_btn_unmat_2x2"] and msg_type != "file":
                        is_self = True
                    else:
                        is_self = False

                sender_y_pad = 22 if (sender and is_self is not True) else 0
                media_rect: Optional[Dict[str, int]] = None
                large_img_rect = pr["large_img_rect"]
                row_pt = pr["row_pt"]
                row_sz = pr["row_sz"]
                reaction_top_y = pr["reaction_top_y"]
                receipt_btn_x = pr["receipt_btn_x"]
                reactions = pr["reactions"]

                if msg_type == "video":
                    if row_pt and row_sz and row_sz[1] > 40 and avatar_x is not None:
                        y0 = (int(round(avatar_y)) + sender_y_pad) if avatar_y is not None else int(round(row_pt[1]))
                        h0 = min(max(60, int(round(row_pt[1] + row_sz[1] - y0 - 8))), 260)
                        in_vp = (msg_vp_y[0] <= y0 and y0 + 50 <= msg_vp_y[1]) if msg_vp_y else (y0 >= 0)
                        if in_vp:
                            if msg_vp_y:
                                h0 = max(50, min(h0, int(round(msg_vp_y[1] - y0))))
                            mx = int(round(avatar_x - 240)) if is_self else int(round(avatar_x + 40))
                            media_rect = {"x": mx, "y": y0, "w": 225, "h": h0}
                elif msg_type == "image" and large_img_rect is not None:
                    ly = large_img_rect["y"]
                    in_vp = (msg_vp_y[0] <= ly and ly + 20 <= msg_vp_y[1]) if msg_vp_y else (ly >= 0)
                    if in_vp:
                        media_rect = large_img_rect
                elif msg_type == "attachment":
                    if avatar_x is not None and avatar_y is not None:
                        ey0 = int(round(avatar_y)) + sender_y_pad
                        in_vp = (msg_vp_y[0] <= ey0 and ey0 + 42 <= msg_vp_y[1]) if msg_vp_y else (ey0 >= 0)
                        if in_vp:
                            ex0 = int(round(avatar_x - 54)) if is_self else int(round(avatar_x + 38))
                            media_rect = {"x": ex0, "y": ey0, "w": 46, "h": 44}
                elif msg_type == "media" and avatar_x is not None:
                    if row_pt and row_sz and row_sz[1] > 40:
                        y0 = (int(round(avatar_y)) + sender_y_pad) if avatar_y is not None else int(round(row_pt[1]))
                        bot_limit = (reaction_top_y - 6.0) if reaction_top_y is not None else (row_pt[1] + row_sz[1] - 8.0)
                        h0 = min(max(60, int(round(bot_limit - y0))), 340)
                        in_vp = (msg_vp_y[0] <= y0 and y0 + 40 <= msg_vp_y[1]) if msg_vp_y else (y0 >= 0)
                        if in_vp:
                            if msg_vp_y:
                                h0 = max(40, min(h0, int(round(msg_vp_y[1] - y0))))
                            if is_self and receipt_btn_x is not None and avatar_x - receipt_btn_x > 80:
                                w0 = min(560, max(120, int(round(avatar_x - receipt_btn_x - 28))))
                            else:
                                w0 = 380 if (reactions or (row_sz[1] >= 80)) else 265
                            mx = int(round(avatar_x - w0 - 14)) if is_self else int(round(avatar_x + 40))
                            media_rect = {"x": mx, "y": y0, "w": w0, "h": h0}

                avatar_rect: Optional[Dict[str, int]] = None
                if avatar_x is not None and avatar_y is not None and av_in_vp:
                    if not msg_vp_y or (msg_vp_y[0] <= avatar_y and avatar_y + 30 <= msg_vp_y[1]):
                        avatar_rect = {"x": int(round(avatar_x)), "y": int(round(avatar_y)), "w": 30, "h": 30}

                messages.append(
                    ChatMessage(
                        index=pr["orig_idx"],
                        msg_type=msg_type,
                        content=pr["content"],
                        sender=sender,
                        time=pr["ts"],
                        is_self=is_self,
                        media_rect=media_rect,
                        avatar_rect=avatar_rect,
                        quote=pr["quote_obj"],
                        reactions=reactions or None,
                        card=pr["card_obj"],
                    )
                )
            return messages

    def load_more_history(self, pages: int = 1, limit: int = 60) -> List[ChatMessage]:
        with self._fg_lock():
            panes = self._locate_panes()
            sb = panes.get("msg_scrollbar")
            table = panes.get("msg_table")
            if not sb:
                raise IMAdapterError("找不到訊息區捲軸 AXScrollBar。", code="UI_STRUCTURE_CHANGED")
            # Snapshot verified bottom rows BEFORE scrolling to top so far-offscreen 1-on-1 stickers/media
            # whose AppKit read-receipt subview gets evicted at sb=0.0 retain their exact verified ownership.
            pre_rows = self.get_messages(limit=0)
            pre_count = len(ax.get_rows(table)) if table else 0
            for _ in range(max(1, pages)):
                ax.set_float(sb, "AXValue", 0.0)
                time.sleep(0.5)
            # Always include all loaded rows up to the newest message so newer messages are never truncated
            total_now = len(ax.get_rows(table)) if table else limit
            effective_limit = max(limit, total_now) if limit > 0 else 0
            after_rows = self.get_messages(limit=effective_limit)
            if pre_rows and after_rows and total_now >= pre_count:
                delta = total_now - pre_count
                pre_by_shifted = {m.index + delta: m for m in pre_rows}
                _MEDIA_TYPES = ("media", "image", "file", "video")
                for m in after_rows:
                    prev = pre_by_shifted.get(m.index)
                    if prev is None or m.avatar_rect is not None:
                        continue
                    if (
                        m.msg_type in _MEDIA_TYPES
                        and prev.msg_type in _MEDIA_TYPES
                        and (not m.time or not prev.time or m.time == prev.time)
                    ):
                        if prev.is_self is not None and m.is_self != prev.is_self:
                            m.is_self = prev.is_self
                            if prev.is_self:
                                m.sender = ""
                            elif prev.sender and not m.sender:
                                m.sender = prev.sender
                        if prev.msg_type == "image" and m.msg_type == "media":
                            m.msg_type = prev.msg_type
                            m.content = prev.content
            return after_rows

    def scroll_messages_bottom(self) -> bool:
        with self._ui_lock:
            panes = self._locate_panes()
            sb = panes.get("msg_scrollbar")
            if not sb:
                return False
            return ax.set_float(sb, "AXValue", 1.0) == 0

    def copy_message_text(self, msg_index: int) -> str:
        with self._ui_lock:
            row = self._get_msg_row(msg_index)
            # Fast zero-focus / zero-clipboard path: deeply scan AX subtree (depth <= 4) for text & rich card labels
            direct_texts: List[str] = []
            static_texts: List[str] = []
            meta_texts: List[str] = []
            _IGNORE_LABELS = frozenset(
                (
                    "已读", "已讀", "未读", "未讀", "转换完成", "轉換完成",
                    "按钮", "按鈕", "Button", "转发", "轉發", "下载", "下載",
                    "更多", "播放", "暂停", "暫停", "重新编辑", "重新編輯",
                    "打开", "打開", "保存", "查看", "voice", "play action",
                )
            )

            def _collect_text(el: int, depth: int = 0) -> None:
                if depth > 4:
                    return
                for ch in ax.get_children(el):
                    role = ax.get_str(ch, "AXRole")
                    if role == "AXTextArea":
                        v = (ax.get_str(ch, "AXValue") or "").replace("\ufffc", "").strip()
                        if v and v not in direct_texts:
                            direct_texts.append(v)
                    elif role == "AXStaticText":
                        v = (ax.get_str(ch, "AXValue") or "").replace("\ufffc", "").strip()
                        if v and not is_timestamp_text(v) and v not in _IGNORE_LABELS and v not in static_texts:
                            static_texts.append(v)
                    else:
                        for attr in ("AXTitle", "AXDescription", "AXHelp"):
                            v = (ax.get_str(ch, attr) or "").replace("\ufffc", "").strip()
                            if (
                                v
                                and len(v) >= 2
                                and not is_timestamp_text(v)
                                and v not in _IGNORE_LABELS
                                and v.lower() not in _IGNORE_LABELS
                                and v not in meta_texts
                            ):
                                meta_texts.append(v)
                    _collect_text(ch, depth + 1)

            _collect_text(row, 0)
            if direct_texts:
                return "\n".join(direct_texts)
            if static_texts:
                return "\n".join(static_texts)
            if meta_texts:
                return "\n".join(meta_texts)

            # Fallback for non-AX rich cards: preserve user focus, mouse, and clipboard!
            with self._user_context(restore_focus=True, restore_mouse=True, restore_clipboard=True):
                self._brief_activate_if_allowed("copy_message_text")
                row, mid_x = self._ensure_msg_row_visible(msg_index)
                chosen = self._open_row_context_menu(row, mid_x, ["复制", "複製", "Copy"])
                if not chosen:
                    raise IMAdapterError(f"訊息列 {msg_index} 找不到「複製」選單項。", code="ACTION_UNAVAILABLE")
                time.sleep(0.15)
                return ax.get_clipboard_text()

    def transcribe_voice_message(
        self,
        msg_index: int,
        *,
        since_ts: Optional[float] = None,
        prefer_offline: bool = False,
    ) -> str:
        import os

        with self._ui_lock:
            # 1. Zero-focus fast path: if already transcribed in AXTextArea, return immediately without touching UI!
            row0 = self._get_msg_row(msg_index)
            existing: List[str] = []
            for cell in ax.get_children(row0):
                for ch in ax.get_children(cell):
                    if ax.get_str(ch, "AXRole") == "AXTextArea":
                        v = (ax.get_str(ch, "AXValue") or "").strip()
                        if v:
                            existing.append(v)
            if existing:
                return "\n".join(existing)

            # 2. Zero-UI offline ASR path (cached Caches/Voices/ + Whisper / macOS Speech.framework)
            want_offline = (
                prefer_offline
                or self._no_focus_steal()
                or os.environ.get("WECOM_AGENT_OFFLINE_VOICE_ASR", "").strip().lower() in ("1", "true", "yes", "on")
            )
            if want_offline:
                try:
                    from .voice_asr import transcribe_voice_file

                    hit = self._get_local_index().resolve_recent_voice(since_ts=since_ts)
                    if hit and hit.get("path"):
                        asr = transcribe_voice_file(Path(hit["path"]))
                        if asr and str(asr.get("text") or "").strip():
                            return str(asr["text"]).strip()
                except Exception:
                    pass

            # 3. Trigger WeCom native voice-to-text, restoring user focus & mouse IMMEDIATELY before waiting 1.2s for ASR!
            with self._user_context(restore_focus=True, restore_mouse=True):
                self._brief_activate_if_allowed("transcribe_voice_message")
                row, mid_x = self._ensure_msg_row_visible(msg_index)
                chosen = self._open_row_context_menu(
                    row, mid_x, ["转文字", "转换为文字", "轉為文字", "轉文字", "Convert to Text"]
                )
                if not chosen:
                    raise IMAdapterError(f"訊息列 {msg_index} 找不到「轉文字」選單項。", code="ACTION_UNAVAILABLE")
            # User's original app & cursor are ALREADY restored while WeCom finishes ASR in background!
            time.sleep(1.2)
            row_after = self._get_msg_row(msg_index)
            texts: List[str] = []
            for cell in ax.get_children(row_after):
                for ch in ax.get_children(cell):
                    if ax.get_str(ch, "AXRole") in ("AXTextArea", "AXStaticText"):
                        v = (ax.get_str(ch, "AXValue") or "").strip()
                        if (
                            v
                            and v not in ("转换完成", "轉換完成")
                            and not v.endswith('"')
                            and not v.endswith("”")
                            and not is_timestamp_text(v)
                        ):
                            texts.append(v)
            return "\n".join(texts)

    def open_message_media(self, msg_index: int) -> bool:
        with self._ui_lock:
            with self._user_context(restore_focus=False, restore_mouse=True):
                self._brief_activate_if_allowed("open_message_media")
                row, mid_x = self._ensure_msg_row_visible(msg_index)
                pt = self._find_row_bubble_point(row, mid_x)
                if not pt:
                    raise IMAdapterError(f"訊息列 {msg_index} 無法定位媒體氣泡。", code="TARGET_NOT_FOUND")
                ax.click_point(pt[0], pt[1], right_click=False)
                time.sleep(0.15)
                return True

    def capture_media_thumbnail(self, x: float, y: float, w: float, h: float) -> Optional[bytes]:
        return ax.capture_window_rect_png(self.pid, x, y, w, h)

    def capture_session_avatars(
        self, offset: int = 0, limit: int = 40, skip_names: Optional[Sequence[str]] = None
    ) -> Dict[str, bytes]:
        """Silently scroll session_table in background to capture crisp real WeCom avatars for [offset..offset+limit], then restore scroll position."""
        if not ax.has_screen_capture_permission():
            return {}
        skip = set(skip_names or ())
        captured: Dict[str, bytes] = {}
        with self._ui_lock:
            panes = self._locate_panes()
            table = panes.get("session_table")
            if not table:
                return {}
            vp_y = self._table_viewport_y(table, panes.get("window"))
            if not vp_y:
                return {}
            sa_top, sa_bot = vp_y
            rows = ax.get_rows(table)
            total_rows = len(rows)
            if total_rows == 0 or offset >= total_rows:
                return {}
            end_idx = min(total_rows, offset + max(1, limit) + 4)

            # Locate vertical AXScrollBar of session_table's parent AXScrollArea
            sb = None
            err, parent_raw = ax.get_attr_raw(table, "AXParent")
            if err == 0 and parent_raw:
                sa = ax.AXRef(parent_raw, retain=False)
                for ch in ax.get_children(sa):
                    if ax.get_str(ch, "AXRole") == "AXScrollBar" and ax.get_str(ch, "AXOrientation") == "AXVerticalOrientation":
                        sb = ch
                        break
            orig_scroll = ax.get_float(sb, "AXValue") if sb else None

            def _scan_visible_slice() -> Tuple[int, int]:
                """Capture any target rows currently inside vp_y; returns (target_total, remaining_uncached)."""
                cur_rows = ax.get_rows(table)
                cur_total = len(cur_rows)
                cur_end = min(cur_total, end_idx)
                target_seen = 0
                remaining = 0
                for idx in range(offset, cur_end):
                    if target_seen >= limit:
                        break
                    cells = ax.get_children(cur_rows[idx])
                    if not cells:
                        continue
                    name = ""
                    av_rect = None
                    for ch in ax.get_children(cells[0]):
                        role = ax.get_str(ch, "AXRole")
                        if role == "AXStaticText" and not name:
                            name = (ax.get_str(ch, "AXValue") or "").strip()
                        elif role == "AXImage" and av_rect is None:
                            sz = ax.get_size(ch)
                            if sz and 32 <= sz[0] <= 54 and 32 <= sz[1] <= 54:
                                pt = ax.get_point(ch)
                                if pt and (sa_top + 4.0) <= pt[1] and (pt[1] + sz[1]) <= (sa_bot - 4.0):
                                    av_rect = (pt[0], pt[1], sz[0], sz[1])
                    if not name:
                        continue
                    target_seen += 1
                    if name in skip or name in captured:
                        continue
                    if av_rect:
                        png = ax.capture_window_rect_png(self.pid, *av_rect)
                        if png:
                            captured[name] = png
                        else:
                            remaining += 1
                    else:
                        remaining += 1
                return target_seen, remaining

            try:
                _, rem = _scan_visible_slice()
                if rem > 0 and sb is not None and total_rows > 1 and not self._is_user_actively_in_wecom(idle_threshold_s=5.0):
                    vis_rows = max(1, int((sa_bot - sa_top) // 64))
                    max_scroll_rows = max(1, total_rows - vis_rows)
                    step = max(1, vis_rows - 2)
                    pos_idx = offset
                    while pos_idx < end_idx and rem > 0:
                        if self._fg_waiting > 0 or self._is_user_actively_in_wecom(idle_threshold_s=5.0):
                            break
                        frac = min(1.0, max(0.0, pos_idx / float(max_scroll_rows)))
                        ax.set_float(sb, "AXValue", frac)
                        # Let AppKit + CoreAnimation finish repainting the scrolled NSTableView before CGWindowListCreateImage
                        time.sleep(0.14)
                        if self._fg_waiting > 0:
                            break
                        _, rem = _scan_visible_slice()
                        pos_idx += step
            finally:
                if sb is not None and orig_scroll is not None:
                    try:
                        ax.set_float(sb, "AXValue", orig_scroll)
                        time.sleep(0.06)
                    except Exception:
                        pass
        return captured

    def capture_message_avatars(
        self, limit: int = 40, skip_keys: Optional[Sequence[str]] = None
    ) -> Dict[str, bytes]:
        return self.capture_message_assets(limit=limit, skip_avatar_keys=skip_keys).get("avatars", {})

    def capture_message_assets(
        self,
        limit: int = 40,
        skip_avatar_keys: Optional[Sequence[str]] = None,
        skip_media_indices: Optional[Sequence[int]] = None,
    ) -> Dict[str, Any]:
        """Silently capture unique speaker avatars AND inline previews for all image/sticker/emoji/video rows, then restore scroll."""
        if not ax.has_screen_capture_permission():
            return {"avatars": {}, "media": {}}
        skip_av = set(skip_avatar_keys or ())
        skip_media = set(int(i) for i in (skip_media_indices or ()))
        avatars: Dict[str, bytes] = {}
        media: Dict[int, bytes] = {}
        ownership: Dict[int, Dict[str, Any]] = {}
        with self._ui_lock:
            panes = self._locate_panes()
            table = panes.get("msg_table")
            sb = panes.get("msg_scrollbar")
            if not table:
                return {"avatars": {}, "media": {}, "ownership": {}}
            vp_y = self._table_viewport_y(table, panes.get("window"))
            if not vp_y:
                return {"avatars": {}, "media": {}, "ownership": {}}
            sa_top, sa_bot = vp_y
            table_pos = ax.get_point(table)
            table_size = ax.get_size(table)
            mid_x = (table_pos[0] + table_size[0] / 2.0) if (table_pos and table_size) else None
            chat_name = self.get_current_chat()
            rows = ax.get_rows(table)
            if not rows:
                return {"avatars": {}, "media": {}, "ownership": {}}
            start_idx = max(0, len(rows) - limit) if limit > 0 else 0
            target_pairs = [(start_idx + i, r) for i, r in enumerate(rows[start_idx:])]
            orig_scroll = ax.get_float(sb, "AXValue") if sb else None

            def _scan_visible() -> int:
                uncached_offscreen = 0
                for msg_idx, row in target_pairs:
                    cells = ax.get_children(row)
                    if not cells:
                        continue
                    av_x: Optional[float] = None
                    av_y: Optional[float] = None
                    sender_btn = ""
                    has_any_2x2 = False
                    large_rect: Optional[Tuple[float, float, float, float]] = None
                    media_btn_rect: Optional[Tuple[float, float, float, float]] = None
                    img_descs: List[str] = []
                    raw_ta_assets: List[Tuple[str, Optional[Tuple[float, float]], Optional[Tuple[float, float]]]] = []
                    small_react_btns: List[Tuple[Tuple[float, float], Tuple[float, float]]] = []
                    static_texts: List[str] = []

                    for ch in ax.get_children(cells[0]):
                        role = ax.get_str(ch, "AXRole")
                        if role == "AXImage":
                            d = (ax.get_str(ch, "AXDescription") or "").strip()
                            if d:
                                img_descs.append(d)
                            sz = ax.get_size(ch)
                            if not sz:
                                continue
                            w, h = sz
                            pt = ax.get_point(ch)
                            if not pt:
                                continue
                            if av_x is None and 20 <= w <= 42 and 20 <= h <= 42 and not d:
                                av_x, av_y = pt[0], pt[1]
                            elif (w > 45 or h > 45) and large_rect is None:
                                large_rect = (pt[0], pt[1], w, h)
                        elif role == "AXButton":
                            bt = (ax.get_str(ch, "AXTitle") or "").strip()
                            bsz = ax.get_size(ch)
                            if bsz and bsz[0] <= 4 and bsz[1] <= 4:
                                has_any_2x2 = True
                            if not bt and bsz and 14 <= bsz[0] <= 26 and 14 <= bsz[1] <= 26:
                                bpt = ax.get_point(ch)
                                if bpt:
                                    small_react_btns.append((bpt, bsz))
                            elif (
                                not sender_btn
                                and bt
                                and bt not in ("按钮", "按鈕", "Button", "转发", "轉發", "下载", "下載", "更多", "播放", "暂停", "暫停", "重新编辑", "重新編輯", "打开", "打開", "保存", "查看")
                            ):
                                if bsz is None or bsz[1] <= 30:
                                    sender_btn = bt
                            elif bsz and bsz[0] >= 44 and bsz[1] >= 44 and media_btn_rect is None:
                                bpt = ax.get_point(ch)
                                if bpt:
                                    media_btn_rect = (bpt[0], bpt[1], bsz[0], bsz[1])
                        elif role == "AXTextArea":
                            v = (ax.get_str(ch, "AXValue") or "").strip()
                            if v:
                                raw_ta_assets.append((v, ax.get_point(ch), ax.get_size(ch)))
                        elif role == "AXStaticText":
                            v = (ax.get_str(ch, "AXValue") or "").strip()
                            if v:
                                static_texts.append(v)

                    # Exclude emoji reaction pills from text_areas so image+reaction rows get their thumbnail captured!
                    text_areas: List[str] = []
                    react_top_y: Optional[float] = None
                    for v, pt, sz in raw_ta_assets:
                        is_react = False
                        if pt and sz and sz[1] <= 20.5 and small_react_btns:
                            for bpt, _bsz in small_react_btns:
                                if abs(pt[1] - bpt[1]) <= 8.0 and pt[0] >= bpt[0] - 4.0 and (av_y is None or bpt[1] >= av_y + 18.0):
                                    is_react = True
                                    if react_top_y is None or bpt[1] < react_top_y:
                                        react_top_y = bpt[1]
                                    break
                        if not is_react:
                            text_areas.append(v)

                    av_visible = bool(
                        av_x is not None
                        and av_y is not None
                        and not has_any_2x2
                        and sa_top <= av_y
                        and av_y + 24 <= sa_bot
                    )
                    is_self = (
                        False
                        if sender_btn
                        else ((av_x > mid_x) if (av_visible and av_x is not None and mid_x is not None) else False)
                    )
                    if av_visible and mid_x is not None:
                        ownership[msg_idx] = {"is_self": bool(is_self), "sender": "" if is_self else sender_btn}

                    # 1. Capture speaker avatar if needed (ONLY when avatar is genuinely visible on-screen!)
                    if av_x is not None and av_y is not None:
                        if av_visible and sa_top <= av_y and av_y + 30 <= sa_bot:
                            key = "_self" if is_self else (sender_btn or chat_name)
                            if key and key not in skip_av and key not in avatars:
                                png = ax.capture_window_rect_png(self.pid, av_x, av_y, 30, 30)
                                if png:
                                    avatars[key] = png
                        else:
                            # Offscreen row: only request scroll if either speaker avatar could still be uncached
                            if sender_btn:
                                if sender_btn not in skip_av and sender_btn not in avatars:
                                    uncached_offscreen += 1
                            elif ("_self" not in skip_av and "_self" not in avatars) or (chat_name and chat_name not in skip_av and chat_name not in avatars):
                                uncached_offscreen += 1

                    # 2. Capture inline preview for image / video / sticker / emoji / media card rows
                    if msg_idx in skip_media or msg_idx in media:
                        continue
                    non_ts_st = [t for t in static_texts if not is_timestamp_text(t)]
                    is_voice = any("voice" in d.lower() for d in img_descs)
                    is_video = any("play action" in d.lower() for d in img_descs)
                    is_structured_card = (
                        any(d.lower().startswith("file") for d in img_descs)
                        or (len(non_ts_st) >= 2 and bool(re.match(r"^\d+(?:\.\d+)?\s*[KMGT]?B?$", non_ts_st[1], re.I)))
                        or (len(non_ts_st) >= 1 and non_ts_st[0].endswith(("聊天记录", "聊天記錄", "Chat History")))
                        or (len(non_ts_st) >= 2 and "\n" in non_ts_st[1])
                    )
                    joined_ta = "\n".join(text_areas)
                    is_emoji_only = bool(text_areas) and not joined_ta.replace("\ufffc", "").strip() and "\ufffc" in joined_ta
                    has_plain_text = bool(text_areas) and not is_emoji_only
                    if is_voice or has_plain_text or is_structured_card:
                        continue

                    rpt = ax.get_point(row)
                    rsz = ax.get_size(row)
                    is_media_candidate = (
                        is_video
                        or large_rect is not None
                        or is_emoji_only
                        or av_x is not None
                        or (rsz is not None and rsz[1] > 48 and bool(static_texts))
                    )
                    if not is_media_candidate:
                        continue

                    crop_box: Optional[Tuple[float, float, float, float]] = None
                    if large_rect is not None:
                        lx, ly, lw, lh = large_rect
                        if sa_top <= ly and ly + min(lh, 40) <= sa_bot:
                            crop_box = (lx, ly, lw, min(lh, sa_bot - ly))
                    elif media_btn_rect is not None:
                        bx, by, bw, bh = media_btn_rect
                        if sa_top <= by and by + min(bh, 40) <= sa_bot:
                            crop_box = (bx, by, min(bw, 320.0), min(bh, sa_bot - by, 340.0))
                    elif av_x is not None and av_y is not None and rpt and rsz:
                        y_pad = 22.0 if (sender_btn and not is_self) else 0.0
                        y0 = av_y + y_pad
                        if is_emoji_only:
                            if sa_top <= y0 and y0 + 44 <= sa_bot:
                                ex0 = (av_x - 54.0) if is_self else (av_x + 38.0)
                                crop_box = (ex0, y0, 46.0, 44.0)
                        else:
                            row_bot = (react_top_y - 6.0) if react_top_y is not None else (rpt[1] + rsz[1] - 8.0)
                            vis_top = max(y0, sa_top)
                            vis_bot = min(row_bot, sa_bot)
                            h0 = min(vis_bot - vis_top, 320.0)
                            # Capture when at least 55% of the bubble is inside viewport
                            full_h = max(40.0, min(row_bot - y0, 320.0))
                            if h0 >= max(44.0, full_h * 0.55):
                                w0 = 225.0 if is_video else (320.0 if react_top_y is not None else 260.0)
                                mx = (av_x - w0 - 12.0) if is_self else (av_x + 40.0)
                                crop_box = (mx, vis_top, w0, h0)

                    if crop_box is not None:
                        png = ax.capture_window_rect_png(self.pid, *crop_box)
                        if png:
                            media[msg_idx] = png
                    else:
                        uncached_offscreen += 1
                return uncached_offscreen

            try:
                initial_row_count = len(rows)
                rem = _scan_visible()
                if rem > 0 and sb is not None and not self._is_user_actively_in_wecom(idle_threshold_s=5.0):
                    vp_h = max(200.0, sa_bot - sa_top)
                    tbl_h = float(table_size[1]) if (table_size and table_size[1] > vp_h) else vp_h
                    # CRITICAL: stay safely below WeCom's top auto-pagination trigger zone (~top 20% / 250px)
                    min_frac = max(0.22, min(0.45, 280.0 / max(1.0, tbl_h - vp_h)))
                    step = max(0.08, min(0.25, (vp_h * 0.68) / max(1.0, tbl_h - vp_h)))
                    fracs: List[float] = []
                    f = 1.0
                    while f >= min_frac and len(fracs) < 10:
                        fracs.append(round(f, 3))
                        if f <= min_frac:
                            break
                        f = max(min_frac, f - step)
                    for frac in fracs:
                        if rem <= 0 or self._fg_waiting > 0 or self._is_user_actively_in_wecom(idle_threshold_s=5.0):
                            break
                        ax.set_float(sb, "AXValue", frac)
                        # Let AppKit + CoreAnimation finish repainting scrolled msg_table before CGWindowListCreateImage
                        time.sleep(0.13)
                        if self._fg_waiting > 0:
                            break
                        if len(ax.get_rows(table)) != initial_row_count:
                            break
                        rem = _scan_visible()
            finally:
                if sb is not None and orig_scroll is not None:
                    try:
                        ax.set_float(sb, "AXValue", orig_scroll)
                    except Exception:
                        pass
        return {"avatars": avatars, "media": media, "ownership": ownership}

    def _try_extract_from_local_index(
        self,
        expected_content: Optional[str],
        out_dir: str,
        *,
        since_ts: Optional[float] = None,
        exclude_paths: Optional[Sequence[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Zero-UI fast path: resolve cached file cards OR video bubbles directly from plaintext local cache."""
        if not expected_content:
            return None

        import mimetypes
        import shutil
        import uuid
        from pathlib import Path
        from .local_index import parse_bubble_duration_seconds, parse_human_size_bytes

        raw_text = str(expected_content).strip()
        hit: Optional[Dict[str, Any]] = None
        source_tag = "local_storage_index"

        # 1. File card: "[檔案] spec.pdf (1.1M)" / "[文件] demo.mov (12.4M)"
        m = re.match(r"^\[(?:檔案|文件|附件|File)\]\s+(.+?)(?:\s+\(([^()]+)\))?$", raw_text)
        if m:
            fname = m.group(1).strip()
            size_label = (m.group(2) or "").strip()
            if fname and "/" not in fname and "\\" not in fname:
                approx_bytes = parse_human_size_bytes(size_label) if size_label else None
                hit = self._get_local_index().resolve_cached_file(
                    fname,
                    approx_size_bytes=approx_bytes,
                    exclude_paths=exclude_paths,
                )
        # 2. Video bubble: "[影片 01:24]" / "[视频 00:45]" -> match MP4/MOV `mvhd` duration + recency
        #    Safety: require EITHER a parsed duration OR an explicit `since_ts` window so we never grab an unrelated old video!
        elif re.search(r"\[(?:影片|视频|Video)\b", raw_text, re.IGNORECASE):
            dur_s = parse_bubble_duration_seconds(raw_text)
            if dur_s is not None or since_ts is not None:
                hit = self._get_local_index().resolve_recent_video(
                    duration_seconds=dur_s,
                    duration_tolerance=2.5,
                    since_ts=since_ts,
                    exclude_paths=exclude_paths,
                )
                source_tag = "local_video_cache"
        # 3. Image bubble: "[圖片 ...]" / "[图片 ...]" when `since_ts` narrows the arrival window
        elif since_ts is not None and re.search(r"\[(?:圖片|图片|Image)\b", raw_text, re.IGNORECASE):
            hit = self._get_local_index().resolve_recent_image(since_ts=since_ts, exclude_paths=exclude_paths)
            source_tag = "local_image_cache"
        # 4. Voice bubble: "[語音 ...]" / "[语音 ...]" when `since_ts` narrows the arrival window
        elif since_ts is not None and re.search(r"\[(?:語音|语音|Voice)\b", raw_text, re.IGNORECASE):
            hit = self._get_local_index().resolve_recent_voice(since_ts=since_ts, exclude_paths=exclude_paths)
            source_tag = "local_voice_cache"

        if not hit:
            return None
        src_path = Path(hit["path"])
        if not src_path.is_file():
            return None
        dest_dir = Path(out_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        # Sniff canonical extension for extensionless cached images / SILK voices
        sniff_fn = getattr(ax, "sniff_media_file", None)
        if sniff_fn is not None:
            sniff_kind, sniff_mime, sniff_ext = sniff_fn(src_path)
        else:
            sniff_kind, sniff_mime, sniff_ext = ("file", "application/octet-stream", src_path.suffix or ".bin")
        leaf_name = src_path.name if src_path.suffix else f"{src_path.name}{sniff_ext}"
        stored_name = f"idx_{uuid.uuid4().hex[:8]}_{leaf_name}"
        dest_path = dest_dir / stored_name
        shutil.copy2(src_path, dest_path)
        ext = dest_path.suffix.lower()
        kind = str(hit.get("kind") or sniff_kind or "file")
        if ext in (".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"):
            kind = "video"
        elif ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".heic"):
            kind = "image"
        elif ext in (".mp3", ".m4a", ".wav", ".aac", ".ogg", ".flac", ".amr", ".silk") or source_tag == "local_voice_cache":
            kind = "audio"
        mime = mimetypes.guess_type(str(dest_path))[0] or sniff_mime or "application/octet-stream"
        size_bytes = dest_path.stat().st_size
        out: Dict[str, Any] = {
            "kind": kind,
            "path": str(dest_path),
            "source_path": str(src_path),
            "stored_name": stored_name,
            "name": leaf_name,
            "filename": leaf_name,
            "mime": mime,
            "mime_type": mime,
            "size": size_bytes,
            "size_bytes": size_bytes,
            "source": source_tag,
            "md5": hit.get("md5", ""),
        }
        if hit.get("duration_seconds") is not None:
            out["duration_seconds"] = hit["duration_seconds"]
        return out

    def _capture_row_snapshot_png(self, row: int, mid_x: Optional[float], msg_vp_y: Optional[Tuple[float, float]]) -> Optional[bytes]:
        """Capture an uncached media bubble via background CGWindowListCreateImage (zero focus steal!)."""
        if not getattr(ax, "has_screen_capture_permission", lambda: False)():
            return None
        avatar_x: Optional[float] = None
        avatar_y: Optional[float] = None
        large_rect: Optional[Tuple[float, float, float, float]] = None
        has_sender_btn = False
        is_emoji_only = False
        for cell in ax.get_children(row):
            for ch in ax.get_children(cell):
                role = ax.get_str(ch, "AXRole")
                if role == "AXImage":
                    sz = ax.get_size(ch)
                    d = (ax.get_str(ch, "AXDescription") or "").strip()
                    if not sz:
                        continue
                    w, h = sz
                    pt = ax.get_point(ch)
                    if not pt:
                        continue
                    if avatar_x is None and 20 <= w <= 42 and 20 <= h <= 42 and not d:
                        avatar_x, avatar_y = pt[0], pt[1]
                    elif (w > 45 or h > 45) and large_rect is None:
                        large_rect = (pt[0], pt[1], w, h)
                elif role == "AXButton":
                    bt = (ax.get_str(ch, "AXTitle") or "").strip()
                    if bt and bt not in ("按钮", "按鈕", "Button", "转发", "轉發", "下载", "下載"):
                        bsz = ax.get_size(ch)
                        if bsz and 12 <= bsz[1] <= 28:
                            has_sender_btn = True
                elif role == "AXTextArea":
                    v = (ax.get_str(ch, "AXValue") or "").strip()
                    if v and not v.replace("\ufffc", "").strip():
                        is_emoji_only = True

        if large_rect:
            return ax.capture_window_rect_png(self.pid, *large_rect)
        if avatar_x is not None:
            rpt = ax.get_point(row)
            rsz = ax.get_size(row)
            if rpt and rsz:
                is_self = (avatar_x > mid_x) if (mid_x is not None and not has_sender_btn) else False
                y_pad = 22.0 if (has_sender_btn and not is_self) else 0.0
                y0 = (avatar_y + y_pad) if avatar_y is not None else rpt[1]
                if is_emoji_only:
                    mx = (avatar_x - 54.0) if is_self else (avatar_x + 38.0)
                    return ax.capture_window_rect_png(self.pid, mx, y0, 46.0, 44.0)
                h0 = min(max(70.0, (rpt[1] + rsz[1]) - y0 - 6.0), 340.0)
                if msg_vp_y:
                    y0 = max(y0, msg_vp_y[0])
                    h0 = max(50.0, min(h0, msg_vp_y[1] - y0))
                mx = (avatar_x - 280.0) if is_self else (avatar_x + 40.0)
                return ax.capture_window_rect_png(self.pid, mx, y0, 265.0, h0)
        return None

    def extract_message_media(
        self,
        msg_index: int,
        out_dir: str,
        expected_content: Optional[str] = None,
        allow_ui_fallback: bool = True,
        since_ts: Optional[float] = None,
        exclude_paths: Optional[Sequence[str]] = None,
        skip_local_index: bool = False,
    ) -> Dict[str, Any]:
        """Extract cached files/videos/images/voices via plaintext local cache first (zero mouse/UI), with context-preserving fallback."""
        import mimetypes
        import uuid
        from pathlib import Path

        if not skip_local_index:
            idx_hit = self._try_extract_from_local_index(
                expected_content,
                out_dir,
                since_ts=since_ts,
                exclude_paths=exclude_paths,
            )
            if idx_hit is not None:
                return idx_hit
        if not allow_ui_fallback:
            raise IMAdapterError(
                "本地明文快取未命中符合條件的媒體檔案，且已設定 allow_ui_fallback=false（不操作鼠標與視窗）。",
                code="CACHE_MISS_NO_UI",
                remediation="確認企業微信已開啟自動下載，或改用 media.cache.wait 等待落盤，或傳入 allow_ui_fallback=true。",
            )

        with self._fg_lock():
            msg_index = self._resolve_verified_msg_index(msg_index, expected_content)
            # Zero-focus background window snapshot path when WECOM_AGENT_NO_FOCUS_STEAL=1
            # (CGWindowListCreateImage captures occluded background windows without raising WeCom!)
            if self._no_focus_steal():
                panes_bg = self._locate_panes()
                sb_bg = panes_bg.get("msg_scrollbar")
                orig_scroll_bg = ax.get_float(sb_bg, "AXValue") if sb_bg else None
                try:
                    row_bg, mid_x_bg = self._ensure_msg_row_visible(msg_index)
                    msg_table_bg = panes_bg.get("msg_table")
                    vp_bg = self._table_viewport_y(msg_table_bg, panes_bg.get("window")) if msg_table_bg else None
                    snap_bg = self._capture_row_snapshot_png(row_bg, mid_x_bg, vp_bg)
                    if snap_bg:
                        dest_dir = Path(out_dir)
                        dest_dir.mkdir(parents=True, exist_ok=True)
                        snap_path = dest_dir / f"snap_{uuid.uuid4().hex[:10]}.png"
                        snap_path.write_bytes(snap_bg)
                        return {
                            "kind": "snapshot",
                            "path": str(snap_path),
                            "stored_name": snap_path.name,
                            "name": snap_path.name,
                            "filename": snap_path.name,
                            "mime": "image/png",
                            "mime_type": "image/png",
                            "size": len(snap_bg),
                            "size_bytes": len(snap_bg),
                            "source": "background_window_snapshot",
                            "text": "",
                        }
                finally:
                    if sb_bg is not None and orig_scroll_bg is not None:
                        try:
                            ax.set_float(sb_bg, "AXValue", orig_scroll_bg)
                        except Exception:
                            pass
                self._brief_activate_if_allowed("extract_message_media")

            with self._user_context(restore_focus=True, restore_mouse=True, restore_clipboard=True):
                self._brief_activate_if_allowed("extract_message_media")
                panes0 = self._locate_panes()
                sb0 = panes0.get("msg_scrollbar")
                orig_msg_scroll = ax.get_float(sb0, "AXValue") if sb0 else None
                try:
                    row, mid_x = self._ensure_msg_row_visible(msg_index)
                    panes = self._locate_panes()
                    msg_table = panes.get("msg_table")
                    msg_vp_y = self._table_viewport_y(msg_table, panes.get("window")) if msg_table else None
                    snap_png = self._capture_row_snapshot_png(row, mid_x, msg_vp_y)

                    # Try native WeCom "复制" (Copy) to extract the real MP4 video / full-res image / file
                    extracted: Dict[str, Any] = {"kind": "none"}
                    ax.clear_clipboard()
                    chosen = self._open_row_context_menu(row, mid_x, ["复制", "複製", "Copy"])
                    if chosen:
                        for delay_s in (0.25, 0.20, 0.25):
                            time.sleep(delay_s)
                            extracted = ax.read_clipboard_media(out_dir)
                            if extracted.get("kind") in ("video", "image", "audio", "file"):
                                break

                    if extracted.get("kind") in ("video", "image", "audio", "file"):
                        p_str = str(extracted.get("path") or "")
                        p_obj = Path(p_str) if p_str else None
                        extracted.setdefault("filename", extracted.get("name") or (p_obj.name if p_obj else ""))
                        extracted.setdefault("size_bytes", int(extracted.get("size") or (p_obj.stat().st_size if (p_obj and p_obj.is_file()) else 0)))
                        extracted.setdefault("mime_type", extracted.get("mime") or (mimetypes.guess_type(p_str)[0] if p_str else "application/octet-stream"))
                        return extracted

                    # If clipboard only returned text or nothing, save the live Retina snapshot if available
                    dest_dir = Path(out_dir)
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    if snap_png:
                        snap_path = dest_dir / f"snap_{uuid.uuid4().hex[:10]}.png"
                        snap_path.write_bytes(snap_png)
                        return {
                            "kind": "snapshot",
                            "path": str(snap_path),
                            "stored_name": snap_path.name,
                            "name": snap_path.name,
                            "filename": snap_path.name,
                            "mime": "image/png",
                            "mime_type": "image/png",
                            "size": len(snap_png),
                            "size_bytes": len(snap_png),
                            "text": extracted.get("text", ""),
                        }

                    if extracted.get("kind") == "text":
                        return extracted

                    raise IMAdapterError(f"訊息列 {msg_index} 暫無法提取媒體內容，請嘗試在企業微信開啟。", code="ACTION_UNAVAILABLE")
                finally:
                    if sb0 is not None and orig_msg_scroll is not None:
                        try:
                            ax.set_float(sb0, "AXValue", orig_msg_scroll)
                        except Exception:
                            pass

    # --- 4. Messages: Draft, Send, Rich Media & Interactive ---

    def get_draft(self, target: Optional[str] = None) -> str:
        with self._ui_lock:
            if target:
                self.switch_chat(target)
            panes = self._locate_panes()
            input_area = panes.get("input_area")
            if not input_area:
                raise IMAdapterError("找不到訊息輸入框 AXTextArea。", code="UI_STRUCTURE_CHANGED")
            return ax.get_str(input_area, "AXValue") or ""

    def set_draft(self, content: str, target: Optional[str] = None) -> bool:
        with self._ui_lock:
            if target:
                if not self.switch_chat(target):
                    raise IMAdapterError(f"無法切換到聊天對象：{target}", code="TARGET_NOT_FOUND")
            panes = self._locate_panes()
            input_area = panes.get("input_area")
            if not input_area:
                raise IMAdapterError("找不到訊息輸入框 AXTextArea。", code="UI_STRUCTURE_CHANGED")
            ax.set_bool(input_area, "AXFocused", True)
            time.sleep(0.05)
            return ax.set_str(input_area, "AXValue", content) == 0

    def _switch_and_verify_write_target(self, target: Optional[str]) -> str:
        """Strictly switch (exact=True) and double-verify actual active chat before any external send."""
        if target:
            cur_now = (self.get_current_chat() or "").strip()
            if cur_now != target:
                if not self.switch_chat(target, exact=True):
                    raise IMAdapterError(f"無法精準切換到聊天對象：{target}", code="TARGET_NOT_FOUND")
        self._invalidate_panes_cache()
        actual = (self.get_current_chat() or "").strip()
        if target and actual != target:
            raise IMAdapterError(
                f"目標核對失敗：預期 '{target}'，實際開啟 '{actual}'，已中止發送以防發錯對象。",
                code="TARGET_MISMATCH",
            )
        if not actual:
            raise IMAdapterError("無法確認當前開啟的聊天對象，已中止發送。", code="TARGET_MISMATCH")
        return actual

    def _verify_still_on_target(self, expected: str) -> None:
        """Final pre-Return check ensuring WeCom did not shift chats right before sending."""
        self._invalidate_panes_cache()
        actual = (self.get_current_chat() or "").strip()
        if expected and actual != expected:
            raise IMAdapterError(
                f"發送前最終核對失敗：預期 '{expected}'，實際視窗已變為 '{actual}'，已中止發送。",
                code="TARGET_MISMATCH",
            )

    def _row_text_snippet(self, row: int) -> str:
        parts: List[str] = []
        for cell in ax.get_children(row):
            for ch in ax.get_children(cell):
                role = ax.get_str(ch, "AXRole")
                if role in ("AXTextArea", "AXStaticText"):
                    v = (ax.get_str(ch, "AXValue") or "").replace("\ufffc", "").strip()
                    if v:
                        parts.append(v)
        return "\n".join(parts)

    def _resolve_verified_msg_index(self, msg_index: int, expected_content: Optional[str]) -> int:
        """Verify row[msg_index] matches expected_content; auto-relocate ±5 rows if new msgs shifted indices."""
        if not expected_content:
            self._get_msg_row(msg_index)
            return msg_index
        needle = expected_content.replace("\ufffc", "").strip()[:60]
        if not needle or needle.startswith("["):
            self._get_msg_row(msg_index)
            return msg_index
        panes = self._locate_panes()
        table = panes.get("msg_table")
        if not table:
            raise IMAdapterError("找不到訊息列表 AXTable。", code="UI_STRUCTURE_CHANGED")
        rows = ax.get_rows(table)
        if not rows:
            raise IMAdapterError("訊息列表為空。", code="STALE_MESSAGE_INDEX")

        def _matches(i: int) -> bool:
            if not (0 <= i < len(rows)):
                return False
            snip = self._row_text_snippet(rows[i])
            return bool(snip) and (needle in snip or snip in needle)

        if _matches(msg_index):
            return msg_index
        for delta in range(1, 6):
            for cand in (msg_index - delta, msg_index + delta):
                if _matches(cand):
                    return cand
        raise IMAdapterError(
            f"訊息列 {msg_index} 內容已位移或不再符合預期 '{needle[:30]}'，已中止以防誤操作。",
            code="STALE_MESSAGE_INDEX",
        )

    def send_message(
        self, content: str, target: Optional[str] = None, dry_run: bool = False
    ) -> SendResult:
        with self._fg_lock():
            resolved_target = self._switch_and_verify_write_target(target)
            panes = self._locate_panes()
            input_area = panes.get("input_area")
            if not input_area:
                raise IMAdapterError("找不到訊息輸入框 AXTextArea。", code="UI_STRUCTURE_CHANGED")
            if dry_run:
                return SendResult(ok=True, target=resolved_target, content=content, dry_run=True, detail="Dry-run verified")
            ax.set_bool(input_area, "AXFocused", True)
            time.sleep(0.08)
            err = ax.set_str(input_area, "AXValue", content)
            if err != 0:
                raise IMAdapterError(f"寫入輸入框失敗 (AXError={err})。", code="SEND_FAILED")
            time.sleep(0.08)
            self._verify_still_on_target(resolved_target)
            self._commit_send(input_area, expected_clear_text=content)
            return SendResult(ok=True, target=resolved_target, content=content, dry_run=False, detail="Sent via AXValue + Return")

    def _paste_in_background_or_brief_focus(self, input_area: int, resolved_target: str, *, wait_after_s: float = 0.35) -> str:
        """Attempt zero-focus paste via AXMenuBar '编辑->粘贴' (or frontmost Cmd+V); honor WECOM_AGENT_NO_FOCUS_STEAL strictly."""
        ax.set_bool(input_area, "AXFocused", True)
        time.sleep(0.06)
        self._verify_still_on_target(resolved_target)

        press_menu = getattr(ax, "press_menu_bar_item", None)
        if press_menu is not None and press_menu(self._app, ["编辑", "編輯", "Edit"], ["粘贴", "貼上", "Paste"]):
            time.sleep(wait_after_s)
            ax.send_key_to_pid(self.pid, ax.KEYCODE_RETURN)
            time.sleep(0.2)
            return "background_menubar_paste"

        # If WeCom is ALREADY the frontmost app, Cmd+V works directly with zero focus steal!
        if self._is_wecom_frontmost():
            ax.send_key_to_pid(self.pid, ax.KEYCODE_V, flags=ax.FLAG_COMMAND)
            time.sleep(wait_after_s)
            ax.send_key_to_pid(self.pid, ax.KEYCODE_RETURN)
            time.sleep(0.2)
            return "frontmost_cmd_v"

        # Empirically verified on macOS WeCom 5.x: AppKit drops Cmd+V when NSApp.isActive == NO.
        # Under WECOM_AGENT_NO_FOCUS_STEAL=1, refuse honestly instead of silently pretending success!
        if self._no_focus_steal():
            raise IMAdapterError(
                "企業微信處於背景態時，macOS AppKit 會停用貼上選單並忽略 Cmd+V；已啟用 WECOM_AGENT_NO_FOCUS_STEAL=1，已中止發送以避免假成功。",
                code="FOCUS_STEAL_BLOCKED",
                remediation="群組發圖／發檔請改用 100% 零 UI 的 notify.webhook.send（支援 image_path / file_path），或關閉 WECOM_AGENT_NO_FOCUS_STEAL 允許自動閃切還原。",
            )

        self.activate_window()
        time.sleep(0.08)
        ax.set_bool(input_area, "AXFocused", True)
        time.sleep(0.06)
        self._verify_still_on_target(resolved_target)
        ax.send_key_to_pid(self.pid, ax.KEYCODE_V, flags=ax.FLAG_COMMAND)
        time.sleep(wait_after_s)
        ax.send_key_to_pid(self.pid, ax.KEYCODE_RETURN)
        time.sleep(0.2)
        return "brief_focus_cmd_v"

    def send_at_message(
        self,
        content: str,
        at_members: Sequence[str],
        target: Optional[str] = None,
        dry_run: bool = False,
        fallback_plain_text: bool = False,
    ) -> SendResult:
        with self._fg_lock():
            resolved_target = self._switch_and_verify_write_target(target)
            panes = self._locate_panes()
            input_area = panes.get("input_area")
            if not input_area:
                raise IMAdapterError("找不到訊息輸入框 AXTextArea。", code="UI_STRUCTURE_CHANGED")
            preview = " ".join(f"@{m.lstrip('@')}" for m in at_members) + (f" {content}" if content else "")
            if dry_run:
                return SendResult(ok=True, target=resolved_target, content=preview, dry_run=True, detail="Dry-run @mention verified")

            def _type_mentions() -> None:
                ax.set_bool(input_area, "AXFocused", True)
                ax.set_str(input_area, "AXValue", "")
                time.sleep(0.06)
                for member in at_members:
                    name = member.lstrip("@")
                    if name.lower() == "all":
                        name = "所有人"
                    ax.type_unicode_to_pid(self.pid, "@")
                    time.sleep(0.2)
                    if name:
                        ax.type_unicode_to_pid(self.pid, name)
                        time.sleep(0.25)
                    ax.send_key_to_pid(self.pid, ax.KEYCODE_RETURN)
                    time.sleep(0.14)
                if content:
                    ax.type_unicode_to_pid(self.pid, content)
                    time.sleep(0.08)

            # Background-first: try PID-targeted typing (succeeds when WeCom is frontmost or accepts background TSM)
            _type_mentions()
            typed_val = (ax.get_str(input_area, "AXValue") or "").strip()
            if typed_val:
                self._verify_still_on_target(resolved_target)
                self._commit_send(input_area, expected_clear_text=content or preview)
                return SendResult(ok=True, target=resolved_target, content=preview, dry_run=False, detail="Sent @mention (background_pid)")

            # Zero-focus plain-text fallback when caller explicitly opts in (AXValue + Return works 100% in background!)
            if fallback_plain_text:
                ax.set_bool(input_area, "AXFocused", True)
                time.sleep(0.05)
                err = ax.set_str(input_area, "AXValue", preview)
                if err != 0:
                    raise IMAdapterError(f"寫入輸入框失敗 (AXError={err})。", code="SEND_FAILED")
                time.sleep(0.06)
                self._verify_still_on_target(resolved_target)
                self._commit_send(input_area, expected_clear_text=preview)
                return SendResult(ok=True, target=resolved_target, content=preview, dry_run=False, detail="Sent @mention (background_plain_text)")

            # Empirically verified: macOS TSM drops background '@' typing when NSApp.isActive == NO
            if self._no_focus_steal():
                raise IMAdapterError(
                    "企業微信處於背景態時，macOS TSM 會忽略 '@' 鍵盤輸入而無法彈出原生 @ 選單；已啟用 WECOM_AGENT_NO_FOCUS_STEAL=1。",
                    code="FOCUS_STEAL_BLOCKED",
                    remediation="群組 @ 提醒請改用 100% 零 UI 的 notify.webhook.send（傳入 mentioned_list），或傳入 fallback_plain_text=true，或關閉 WECOM_AGENT_NO_FOCUS_STEAL。",
                )

            with self._user_context(restore_focus=True, restore_mouse=False):
                self.activate_window()
                time.sleep(0.06)
                _type_mentions()
                self._verify_still_on_target(resolved_target)
                self._commit_send(input_area, expected_clear_text=content or preview)
                return SendResult(ok=True, target=resolved_target, content=preview, dry_run=False, detail="Sent @mention (brief_focus_fallback)")

    def send_image(
        self, image_path: str, target: Optional[str] = None, dry_run: bool = False
    ) -> SendResult:
        p = Path(image_path).expanduser().resolve()
        if not p.is_file():
            raise IMAdapterError(f"找不到圖片檔案：{p}", code="FILE_NOT_FOUND")
        with self._fg_lock():
            resolved_target = self._switch_and_verify_write_target(target)
            panes = self._locate_panes()
            input_area = panes.get("input_area")
            if not input_area:
                raise IMAdapterError("找不到訊息輸入框 AXTextArea。", code="UI_STRUCTURE_CHANGED")
            if dry_run:
                return SendResult(ok=True, target=resolved_target, content=f"[image: {p.name}]", dry_run=True, detail="Dry-run image verified")

            with self._user_context(restore_focus=True, restore_mouse=False, restore_clipboard=True):
                if not ax.set_clipboard_image(str(p)):
                    raise IMAdapterError(f"無法將圖片寫入剪貼簿：{p}", code="CLIPBOARD_ERROR")
                mode = self._paste_in_background_or_brief_focus(input_area, resolved_target, wait_after_s=0.35)
                return SendResult(ok=True, target=resolved_target, content=f"[image: {p.name}]", dry_run=False, detail=f"Sent image ({mode})")

    def send_files(
        self, filepaths: Sequence[str], target: Optional[str] = None, dry_run: bool = False
    ) -> SendResult:
        resolved_paths = [Path(fp).expanduser().resolve() for fp in filepaths]
        missing = [str(p) for p in resolved_paths if not p.exists()]
        if missing:
            raise IMAdapterError(f"找不到檔案：{', '.join(missing)}", code="FILE_NOT_FOUND")
        with self._fg_lock():
            resolved_target = self._switch_and_verify_write_target(target)
            panes = self._locate_panes()
            input_area = panes.get("input_area")
            if not input_area:
                raise IMAdapterError("找不到訊息輸入框 AXTextArea。", code="UI_STRUCTURE_CHANGED")
            names = ", ".join(p.name for p in resolved_paths)
            if dry_run:
                return SendResult(ok=True, target=resolved_target, content=f"[files: {names}]", dry_run=True, detail="Dry-run files verified")

            with self._user_context(restore_focus=True, restore_mouse=False, restore_clipboard=True):
                if not ax.set_clipboard_files([str(p) for p in resolved_paths]):
                    raise IMAdapterError("無法將檔案寫入剪貼簿。", code="CLIPBOARD_ERROR")
                settle_s = min(1.8, 0.45 + 0.30 * max(0, len(resolved_paths) - 1))
                mode = self._paste_in_background_or_brief_focus(input_area, resolved_target, wait_after_s=settle_s)
                return SendResult(ok=True, target=resolved_target, content=f"[files: {names}]", dry_run=False, detail=f"Sent files ({mode})")

    def quote_reply(
        self, msg_index: int, content: str, dry_run: bool = False, expected_content: Optional[str] = None
    ) -> SendResult:
        with self._fg_lock():
            msg_index = self._resolve_verified_msg_index(msg_index, expected_content)
            resolved_target = self.get_current_chat()
            if dry_run:
                return SendResult(ok=True, target=resolved_target, content=content, dry_run=True, detail=f"Dry-run quote_reply row={msg_index}")
            with self._user_context(restore_focus=True, restore_mouse=True):
                self._brief_activate_if_allowed("quote_reply")
                row, mid_x = self._ensure_msg_row_visible(msg_index)
                chosen = self._open_row_context_menu(row, mid_x, ["引用", "Quote"])
                if not chosen:
                    raise IMAdapterError(f"訊息列 {msg_index} 找不到「引用」選單項。", code="ACTION_UNAVAILABLE")
                time.sleep(0.18)
            panes = self._locate_panes()
            input_area = panes.get("input_area")
            if input_area:
                pre_val = (ax.get_str(input_area, "AXValue") or "").replace("\u2060", "").strip()
                # If WeCom auto-inserted "@Author" into the composer and user kept that prefix,
                # type only the remaining reply text so WeCom keeps its real native @mention pill!
                if pre_val.startswith("@") and content.strip().startswith(pre_val):
                    rest = content.strip()[len(pre_val):].lstrip()
                    ax.set_bool(input_area, "AXFocused", True)
                    time.sleep(0.05)
                    if rest:
                        # Prefer background-safe AXSelectedText (empirically verified err=0 even when WeCom is inactive!),
                        # preserving WeCom's native @Author pill; fall back to type_unicode_to_pid only if unchanged.
                        ax.set_str(input_area, "AXSelectedText", rest)
                        time.sleep(0.05)
                        after_sel = (ax.get_str(input_area, "AXValue") or "").replace("\u2060", "").strip()
                        if rest not in after_sel:
                            ax.type_unicode_to_pid(self.pid, rest)
                            time.sleep(0.08)
                    self._verify_still_on_target(resolved_target)
                    self._commit_send(input_area, expected_clear_text=content)
                    return SendResult(ok=True, target=resolved_target, content=content, dry_run=False, detail="Sent native quote reply")
            return self.send_message(content=content, target=resolved_target, dry_run=False)

    def forward_message(
        self, msg_index: int, targets: Sequence[str], dry_run: bool = False, expected_content: Optional[str] = None
    ) -> SendResult:
        with self._fg_lock():
            msg_index = self._resolve_verified_msg_index(msg_index, expected_content)
            if dry_run:
                return SendResult(ok=True, target=", ".join(targets), content=f"[forward row {msg_index}]", dry_run=True, detail="Dry-run forward verified")
            with self._user_context(restore_focus=True, restore_mouse=True):
                self._brief_activate_if_allowed("forward_message")
                row, mid_x = self._ensure_msg_row_visible(msg_index)
                chosen = self._open_row_context_menu(row, mid_x, ["转发", "轉發", "Forward"])
                if not chosen:
                    raise IMAdapterError(f"訊息列 {msg_index} 找不到「轉發」選單項。", code="ACTION_UNAVAILABLE")
                time.sleep(0.35)
                for t in targets:
                    ax.type_unicode_to_pid(self.pid, t)
                    time.sleep(0.4)
                    ax.send_key_to_pid(self.pid, ax.KEYCODE_RETURN)
                    time.sleep(0.25)
                ax.send_key_to_pid(self.pid, ax.KEYCODE_RETURN)
                return SendResult(ok=True, target=", ".join(targets), content=f"[forward row {msg_index}]", dry_run=False, detail="Forwarded via context menu")

    def recall_message(
        self, msg_index: int, confirm: bool = False, expected_content: Optional[str] = None
    ) -> bool:
        if not confirm:
            raise IMAdapterError("recall_message requires confirm=True", code="POLICY_BLOCKED")
        with self._fg_lock():
            msg_index = self._resolve_verified_msg_index(msg_index, expected_content)
            with self._user_context(restore_focus=True, restore_mouse=True):
                self._brief_activate_if_allowed("recall_message")
                row, mid_x = self._ensure_msg_row_visible(msg_index)
                chosen = self._open_row_context_menu(row, mid_x, ["撤回", "Recall"])
                return chosen is not None

    # --- 5. Group ---

    def list_group_members(
        self, target: Optional[str] = None, limit: int = 100
    ) -> List[MemberInfo]:
        with self._ui_lock:
            if target:
                self.switch_chat(target)
            panes = self._locate_panes()
            table = panes.get("member_table")
            if not table:
                return []
            rows = ax.get_rows(table)
            members: List[MemberInfo] = []
            for idx, row in enumerate(rows):
                if len(members) >= limit:
                    break
                cells = ax.get_children(row)
                if not cells:
                    continue
                name = ""
                status = "unknown"
                is_member_row = False
                for ch in ax.get_children(cells[0]):
                    role = ax.get_str(ch, "AXRole")
                    if role == "AXImage":
                        d = (ax.get_str(ch, "AXDescription") or "").lower()
                        if "member" in d:
                            is_member_row = True
                            if "online" in d:
                                status = "online"
                            elif "leave" in d or "offline" in d:
                                status = "offline"
                    elif role == "AXStaticText":
                        v = (ax.get_str(ch, "AXValue") or "").strip()
                        if v and not v.startswith(("群成员", "群成員", "群公告", "群看板")):
                            if not name:
                                name = v
                if is_member_row and name:
                    members.append(MemberInfo(index=idx, name=name, status=status))
            return members

    def get_group_announcement(self, target: Optional[str] = None) -> str:
        with self._ui_lock:
            if target:
                self.switch_chat(target)
            panes = self._locate_panes()
            table = panes.get("member_table")
            if not table:
                return ""
            rows = ax.get_rows(table)
            for row in rows[:3]:
                has_ann_header = False
                body_texts: List[str] = []
                static_texts: List[str] = []
                for cell in ax.get_children(row):
                    for ch in ax.get_children(cell):
                        role = ax.get_str(ch, "AXRole")
                        if role == "AXTextArea":
                            v = (ax.get_str(ch, "AXValue") or "").strip()
                            if v:
                                body_texts.append(v)
                        elif role == "AXStaticText":
                            v = (ax.get_str(ch, "AXValue") or "").strip()
                            if v:
                                if "公告" in v:
                                    has_ann_header = True
                                else:
                                    static_texts.append(v)
                if has_ann_header:
                    if body_texts:
                        return "\n".join(body_texts)
                    if static_texts:
                        return " ".join(static_texts)
                    return "群公告"
            return ""

    # --- 6. Listeners ---

    def add_listener(
        self, target: str, callback: Callable[[ListenerEvent], None]
    ) -> None:
        with self._ui_lock:
            self._listeners[target] = callback
            self._global_callback = callback
            for s in self.list_sessions(limit=80):
                if s.name == target or target in s.name:
                    self._last_seen[target] = (s.preview, s.time, s.unread)
                    break

    def remove_listener(self, target: str) -> None:
        with self._ui_lock:
            self._listeners.pop(target, None)
            self._last_seen.pop(target, None)

    def list_listeners(self) -> List[str]:
        with self._ui_lock:
            return list(self._listeners.keys())

    def set_listen_mode(self, mode: str = "whitelist", filter_mute: bool = True) -> None:
        if mode not in ("whitelist", "blacklist_all"):
            raise IMAdapterError("mode must be 'whitelist' or 'blacklist_all'", code="INVALID_PARAMS")
        with self._ui_lock:
            self._listen_mode = mode
            self._filter_mute = filter_mute

    def get_listen_mode(self) -> tuple[str, bool]:
        return (self._listen_mode, self._filter_mute)

    def start_listening(self, interval: float = 1.5) -> None:
        if self._listen_thread and self._listen_thread.is_alive():
            return
        self._stop_event.clear()
        self._listening = True
        if not hasattr(self, "_last_chat_tail") or self._last_chat_tail is None:
            self._last_chat_tail = {}

        from ...core.shadow import message_signature

        def _diff_new_messages(chat_name: str, msgs: List[ChatMessage], fallback_unread: int = 1) -> List[ChatMessage]:
            """Return ALL newly arrived messages in chronological order (handles multi-video bursts & identical items)."""
            if not msgs:
                return []
            sigs = [message_signature(m) for m in msgs]
            last_idx = int(msgs[-1].index)
            prev = self._last_chat_tail.get(chat_name)
            self._last_chat_tail[chat_name] = (last_idx, sigs[-25:])
            if prev is None:
                take = max(1, min(len(msgs), fallback_unread))
                return list(msgs[-take:])
            prev_idx, prev_sigs = prev
            if prev_sigs == sigs[-len(prev_sigs):] and last_idx <= prev_idx:
                return []
            # 1. Monotonic AXRow index delta
            if last_idx > prev_idx:
                idx_new = [m for m in msgs if int(m.index) > prev_idx]
                if idx_new:
                    return idx_new
            # 2. Longest suffix-prefix overlap (catches consecutive identical videos!)
            if prev_sigs and len(sigs) >= 2:
                max_ov = min(len(prev_sigs), len(sigs) - 1)
                for ov in range(max_ov, 1, -1):
                    if prev_sigs[-ov:] == sigs[:ov]:
                        return list(msgs[ov:])
                if max_ov >= 1 and prev_sigs[-1] == sigs[0] and last_idx >= prev_idx:
                    return list(msgs[1:])
            take = max(1, min(len(msgs), fallback_unread))
            return list(msgs[-take:])

        def _parse_unread_delta(prev_unread: str, cur_unread: str) -> int:
            try:
                c = int(re.sub(r"\D", "", cur_unread or "") or "0")
                p = int(re.sub(r"\D", "", prev_unread or "") or "0")
                if c > p:
                    return min(15, c - p)
                if c > 0:
                    return min(15, c)
            except Exception:
                pass
            return 1

        def _read_new_messages_non_disruptively(s: ChatSession, prev_unread: str = "") -> List[ChatMessage]:
            """Read ALL newly arrived messages from `s` without stealing the user's open chat when actively using WeCom."""
            orig_chat = ""
            try:
                orig_chat = self.get_current_chat()
            except Exception:
                orig_chat = ""
            delta_hint = _parse_unread_delta(prev_unread, s.unread)
            if orig_chat == s.name:
                msgs = self.get_messages(limit=15)
                if not msgs:
                    return [ChatMessage(index=-1, msg_type="text", content=s.preview, time=s.time)]
                return _diff_new_messages(s.name, msgs, fallback_unread=delta_hint)
            # If user is actively typing/reading inside WeCom right now, NEVER yank their open chat away!
            if self._is_user_actively_in_wecom(idle_threshold_s=3.0):
                return [ChatMessage(index=-1, msg_type="text", content=s.preview, time=s.time)]
            try:
                self.switch_chat(s.name, exact=True, row_index=s.index)
                msgs = self.get_messages(limit=15)
                if not msgs:
                    return [ChatMessage(index=-1, msg_type="text", content=s.preview, time=s.time)]
                return _diff_new_messages(s.name, msgs, fallback_unread=delta_hint)
            finally:
                if orig_chat and orig_chat != s.name:
                    try:
                        self.switch_chat(orig_chat, exact=True)
                    except Exception:
                        pass

        def _loop() -> None:
            while not self._stop_event.is_set():
                try:
                    with self._ui_lock:
                        sessions = self.list_sessions(limit=40)
                        if self._listen_mode == "whitelist":
                            for who, cb in list(self._listeners.items()):
                                for s in sessions:
                                    if s.name == who or who in s.name:
                                        sig = (s.preview, s.time, s.unread)
                                        prev = self._last_seen.get(who)
                                        if prev is not None and sig != prev and s.preview:
                                            prev_unread = prev[2] if len(prev) >= 3 else ""
                                            self._last_seen[who] = sig
                                            new_msgs = _read_new_messages_non_disruptively(s, prev_unread=prev_unread)
                                            for m in new_msgs:
                                                cb(
                                                    ListenerEvent(
                                                        event_id=f"evt_{uuid.uuid4().hex[:10]}",
                                                        type="message.received",
                                                        adapter=self.adapter_id,
                                                        chat=s.name,
                                                        message=m,
                                                    )
                                                )
                                        elif prev is None:
                                            self._last_seen[who] = sig
                                        break
                        elif self._listen_mode == "blacklist_all" and self._global_callback:
                            unread = self.list_unread_sessions(limit=40, include_muted=not self._filter_mute)
                            for s in unread:
                                if s.name in self._listeners:
                                    continue  # excluded by blacklist
                                sig = (s.preview, s.time, s.unread)
                                prev = self._last_seen.get(s.name)
                                if prev != sig and s.preview:
                                    prev_unread = prev[2] if (prev and len(prev) >= 3) else ""
                                    self._last_seen[s.name] = sig
                                    new_msgs = _read_new_messages_non_disruptively(s, prev_unread=prev_unread)
                                    for m in new_msgs:
                                        self._global_callback(
                                            ListenerEvent(
                                                event_id=f"evt_{uuid.uuid4().hex[:10]}",
                                                type="message.received",
                                                adapter=self.adapter_id,
                                                chat=s.name,
                                                message=m,
                                            )
                                        )
                except Exception:
                    pass
                self._stop_event.wait(interval)

        self._listen_thread = threading.Thread(target=_loop, daemon=True, name="wecom-mac-listener")
        self._listen_thread.start()

    def stop_listening(self) -> None:
        self._stop_event.set()
        self._listening = False
        if self._listen_thread:
            self._listen_thread.join(timeout=3.0)
