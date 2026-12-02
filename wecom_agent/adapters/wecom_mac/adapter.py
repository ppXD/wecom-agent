"""macOS WeCom (企业微信 / com.tencent.WeWorkMac) adapter via native AXUIElement."""

from __future__ import annotations

import subprocess
import threading
import time
import uuid
from typing import Callable, Dict, List, Optional, Tuple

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
from . import ax


class WeComMacAdapter(BaseIMAdapter):
    """Production macOS Accessibility adapter for 企业微信 (5.x AppKit)."""

    KEYCODE_RETURN = 36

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
        self._listeners: Dict[str, Callable[[ListenerEvent], None]] = {}
        self._last_seen: Dict[str, Tuple[str, str]] = {}
        self._stop_event = threading.Event()
        self._listen_thread: Optional[threading.Thread] = None
        self._listening = False

    @property
    def adapter_id(self) -> str:
        return "wecom_mac"

    @property
    def adapter_name(self) -> str:
        return "WeComMacAdapter (macOS AXUIElement)"

    @property
    def platform_name(self) -> str:
        return "darwin"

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
        err, wins = ax.get_attr_raw(self._app, "AXWindows")
        if err != 0 or not wins:
            raise IMAdapterError(
                f"無法取得企業微信視窗 (AXError={err})。",
                code="ADAPTER_DISCONNECTED",
                remediation="請確認企業微信主視窗未完全關閉。",
            )
        count = ax._cf.CFArrayGetCount(wins)
        if count == 0:
            raise IMAdapterError("企業微信目前沒有開啟的主視窗。", code="ADAPTER_DISCONNECTED")
        for i in range(count):
            w = ax._cf.CFArrayGetValueAtIndex(wins, i)
            if ax.get_str(w, "AXTitle") == "企业微信":
                return w
        return ax._cf.CFArrayGetValueAtIndex(wins, 0)

    def _locate_panes(self) -> Dict[str, int]:
        win = self._main_window()
        root_splits = [c for c in ax.get_children(win) if ax.get_str(c, "AXRole") == "AXSplitGroup"]
        if not root_splits:
            raise IMAdapterError("找不到主視窗 AXSplitGroup。", code="UI_STRUCTURE_CHANGED")
        mid_splits = [c for c in ax.get_children(root_splits[0]) if ax.get_str(c, "AXRole") == "AXSplitGroup"]
        if not mid_splits:
            raise IMAdapterError("找不到中間會話/聊天 AXSplitGroup。", code="UI_STRUCTURE_CHANGED")
        mid_right = mid_splits[0]
        mr_children = ax.get_children(mid_right)

        text_fields = [c for c in mr_children if ax.get_str(c, "AXRole") == "AXTextField"]
        scroll_areas = [c for c in mr_children if ax.get_str(c, "AXRole") == "AXScrollArea"]
        chat_splits = [c for c in mr_children if ax.get_str(c, "AXRole") == "AXSplitGroup"]

        panes: Dict[str, int] = {"window": win, "mid_right": mid_right}
        if len(text_fields) >= 1:
            panes["search_field"] = text_fields[0]
        if len(text_fields) >= 2:
            panes["chat_title_field"] = text_fields[1]
        if scroll_areas:
            tables = [c for c in ax.get_children(scroll_areas[0]) if ax.get_str(c, "AXRole") == "AXTable"]
            if tables:
                panes["session_table"] = tables[0]

        if chat_splits:
            outer_children = ax.get_children(chat_splits[0])
            inner_splits = [c for c in outer_children if ax.get_str(c, "AXRole") == "AXSplitGroup"]
            # Optional right-side group member list AXScrollArea -> AXTable
            side_scrolls = [c for c in outer_children if ax.get_str(c, "AXRole") == "AXScrollArea"]
            if side_scrolls:
                side_tables = [c for c in ax.get_children(side_scrolls[0]) if ax.get_str(c, "AXRole") == "AXTable"]
                if side_tables:
                    panes["member_table"] = side_tables[0]

            chat_inner = inner_splits[0] if inner_splits else chat_splits[0]
            ci_scrolls = [c for c in ax.get_children(chat_inner) if ax.get_str(c, "AXRole") == "AXScrollArea"]
            if len(ci_scrolls) >= 1:
                msg_tables = [c for c in ax.get_children(ci_scrolls[0]) if ax.get_str(c, "AXRole") == "AXTable"]
                if msg_tables:
                    panes["msg_table"] = msg_tables[0]
            if len(ci_scrolls) >= 2:
                text_areas = [c for c in ax.get_children(ci_scrolls[1]) if ax.get_str(c, "AXRole") == "AXTextArea"]
                if text_areas:
                    panes["input_area"] = text_areas[0]

        return panes

    def status(self) -> AdapterStatus:
        cur = ""
        connected = True
        try:
            cur = self.get_current_chat()
        except Exception:
            connected = False
        return AdapterStatus(
            adapter=self.adapter_name,
            platform=self.platform_name,
            connected=connected,
            pid=self.pid,
            current_chat=cur,
            listening=self._listening,
            listeners=self.list_listeners(),
            capabilities=[
                "system.status",
                "system.capabilities",
                "session.list",
                "session.switch",
                "message.list",
                "message.draft.get",
                "message.draft.set",
                "message.send",
                "group.members.list",
                "listener.add",
                "listener.remove",
                "listener.start",
                "listener.stop",
            ],
            extra={
                "bundle_id": "com.tencent.WeWorkMac",
                "screen_capture_enabled": ax.has_screen_capture_permission(),
            },
        )

    def capabilities(self) -> CapabilityManifest:
        has_sc = ax.has_screen_capture_permission()
        return CapabilityManifest(
            adapter=self.adapter_id,
            platform=self.platform_name,
            capabilities=[
                CapabilityEntry("system.status", "available", "read"),
                CapabilityEntry("system.capabilities", "available", "read"),
                CapabilityEntry("session.list", "available", "read"),
                CapabilityEntry("session.switch", "available", "mutate_local"),
                CapabilityEntry("message.list", "available", "read"),
                CapabilityEntry("message.draft.get", "available", "read"),
                CapabilityEntry("message.draft.set", "available", "mutate_local"),
                CapabilityEntry("message.send", "available", "external_write"),
                CapabilityEntry("group.members.list", "available", "read"),
                CapabilityEntry(
                    "message.media.thumbnail",
                    "available" if has_sc else "degraded",
                    "read",
                    reason="" if has_sc else "Screen Recording permission not granted",
                    remediation="" if has_sc else "系統設定 → 隱私權與安全性 → 螢幕與系統音訊錄製",
                ),
                CapabilityEntry("listener.add", "available", "mutate_local"),
                CapabilityEntry("listener.remove", "available", "mutate_local"),
                CapabilityEntry("listener.start", "available", "mutate_local"),
                CapabilityEntry("listener.stop", "available", "mutate_local"),
            ],
        )

    def get_current_chat(self) -> str:
        with self._ui_lock:
            panes = self._locate_panes()
            tf = panes.get("chat_title_field")
            return (ax.get_str(tf, "AXValue") or "").strip() if tf else ""

    def list_sessions(self, limit: int = 30, offset: int = 0) -> List[ChatSession]:
        with self._ui_lock:
            panes = self._locate_panes()
            table = panes.get("session_table")
            if not table:
                raise IMAdapterError("找不到左側會話列表 AXTable。", code="UI_STRUCTURE_CHANGED")
            rows = ax.get_rows(table)
            results: List[ChatSession] = []
            for idx, row in enumerate(rows[offset:], start=offset):
                if len(results) >= limit:
                    break
                cells = ax.get_children(row)
                if not cells:
                    continue
                texts: List[str] = []
                unread = ""
                for ch in ax.get_children(cells[0]):
                    role = ax.get_str(ch, "AXRole")
                    if role == "AXStaticText":
                        texts.append((ax.get_str(ch, "AXValue") or "").strip())
                    elif role == "AXButton":
                        t = (ax.get_str(ch, "AXTitle") or "").strip()
                        if t:
                            unread = t
                if not texts or not texts[0]:
                    continue
                results.append(
                    ChatSession(
                        index=idx,
                        name=texts[0],
                        preview=texts[1] if len(texts) > 1 else "",
                        time=texts[2] if len(texts) > 2 else "",
                        unread=unread,
                    )
                )
            return results

    def switch_chat(
        self, target: str, exact: bool = False, row_index: Optional[int] = None
    ) -> bool:
        with self._ui_lock:
            panes = self._locate_panes()
            table = panes.get("session_table")
            title_field = panes.get("chat_title_field")
            target_row = None

            if table:
                rows = ax.get_rows(table)
                if row_index is not None and 0 <= row_index < len(rows):
                    row = rows[row_index]
                    cells = ax.get_children(row)
                    if cells:
                        for ch in ax.get_children(cells[0]):
                            if ax.get_str(ch, "AXRole") == "AXStaticText":
                                name = (ax.get_str(ch, "AXValue") or "").strip()
                                if name and (name == target or (not exact and target in name)):
                                    target_row = row
                                break

                if target_row is None:
                    for row in rows[:80]:
                        cells = ax.get_children(row)
                        if not cells:
                            continue
                        for ch in ax.get_children(cells[0]):
                            if ax.get_str(ch, "AXRole") == "AXStaticText":
                                name = (ax.get_str(ch, "AXValue") or "").strip()
                                if name and ((exact and name == target) or (not exact and (name == target or target in name))):
                                    target_row = row
                                break
                        if target_row is not None:
                            break

            if target_row is not None:
                err = ax.set_bool(target_row, "AXSelected", True)
                if err == 0:
                    for _ in range(10):
                        time.sleep(0.05)
                        if title_field:
                            cur = (ax.get_str(title_field, "AXValue") or "").strip()
                            if cur and (cur == target or target in cur):
                                break
                    return True

            sf = panes.get("search_field")
            if not sf:
                return False
            ax.set_bool(sf, "AXFocused", True)
            time.sleep(0.08)
            ax.set_str(sf, "AXValue", target)
            time.sleep(0.5)
            ax.send_key_to_pid(self.pid, self.KEYCODE_RETURN)
            time.sleep(0.35)
            return target in self.get_current_chat()

    def get_messages(
        self, target: Optional[str] = None, limit: int = 30
    ) -> List[ChatMessage]:
        with self._ui_lock:
            if target:
                self.switch_chat(target)
            panes = self._locate_panes()
            table = panes.get("msg_table")
            if not table:
                raise IMAdapterError("找不到訊息列表 AXTable。", code="UI_STRUCTURE_CHANGED")
            table_pos = ax.get_point(table)
            table_size = ax.get_size(table)
            mid_x = (table_pos[0] + table_size[0] / 2.0) if (table_pos and table_size) else None

            rows = ax.get_rows(table)
            sliced = rows[-limit:] if limit > 0 else rows
            start_idx = max(0, len(rows) - len(sliced))
            messages: List[ChatMessage] = []

            for offset, row in enumerate(sliced):
                cells = ax.get_children(row)
                if not cells:
                    continue
                children = ax.get_children(cells[0])

                text_areas: List[str] = []
                static_texts: List[str] = []
                img_descs: List[str] = []
                avatar_x: Optional[float] = None
                avatar_y: Optional[float] = None
                large_img_rect: Optional[Dict[str, int]] = None
                has_button = False

                for ch in children:
                    role = ax.get_str(ch, "AXRole")
                    if role == "AXTextArea":
                        v = (ax.get_str(ch, "AXValue") or "").strip()
                        if v:
                            text_areas.append(v)
                    elif role == "AXStaticText":
                        v = (ax.get_str(ch, "AXValue") or "").strip()
                        if v:
                            static_texts.append(v)
                    elif role == "AXImage":
                        d = (ax.get_str(ch, "AXDescription") or "").strip()
                        if d:
                            img_descs.append(d)
                        sz = ax.get_size(ch)
                        if sz:
                            w, h = sz
                            if avatar_x is None and 20 <= w <= 42 and 20 <= h <= 42 and not d:
                                pt = ax.get_point(ch)
                                if pt:
                                    avatar_x, avatar_y = pt[0], pt[1]
                            elif (w > 45 or h > 45) and large_img_rect is None:
                                pt = ax.get_point(ch)
                                if pt and pt[1] >= 0:
                                    large_img_rect = {
                                        "x": int(round(pt[0])),
                                        "y": int(round(pt[1])),
                                        "w": int(round(w)),
                                        "h": int(round(h)),
                                    }
                                else:
                                    large_img_rect = {"x": 0, "y": -1, "w": int(round(w)), "h": int(round(h))}
                    elif role == "AXButton":
                        has_button = True

                msg_type = "unknown"
                content = ""
                sender = ""
                ts = ""
                is_self: Optional[bool] = (avatar_x > mid_x) if (avatar_x is not None and mid_x is not None) else None
                media_rect: Optional[Dict[str, int]] = None

                if any("voice" in d.lower() for d in img_descs):
                    msg_type = "voice"
                    dur = static_texts[-1] if static_texts else ""
                    content = f"[語音 {dur}]".strip()
                    if any("right" in d.lower() for d in img_descs):
                        is_self = True
                    elif any("left" in d.lower() for d in img_descs):
                        is_self = False
                elif any("play action" in d.lower() for d in img_descs):
                    msg_type = "video"
                    dur = static_texts[-1] if static_texts else ""
                    ts = static_texts[0] if len(static_texts) > 1 else ""
                    content = f"[影片 {dur}]".strip()
                    row_pt = ax.get_point(row)
                    row_sz = ax.get_size(row)
                    if row_pt and row_sz and row_pt[1] >= 0 and row_sz[1] > 40:
                        y0 = int(round(avatar_y)) if (avatar_y is not None and avatar_y >= 0) else int(round(row_pt[1]))
                        h0 = max(60, int(round(row_pt[1] + row_sz[1] - y0 - 8)))
                        if is_self and avatar_x is not None:
                            media_rect = {"x": int(round(avatar_x - 240)), "y": y0, "w": 225, "h": min(h0, 260)}
                        elif avatar_x is not None:
                            media_rect = {"x": int(round(avatar_x + 40)), "y": y0, "w": 225, "h": min(h0, 260)}
                elif large_img_rect is not None:
                    msg_type = "image"
                    ts = static_texts[0] if static_texts else ""
                    content = f"[圖片 {large_img_rect['w']}×{large_img_rect['h']}]"
                    if large_img_rect["y"] >= 0:
                        media_rect = large_img_rect
                elif text_areas:
                    msg_type = "text"
                    content = "\n".join(text_areas)
                    if static_texts:
                        ts = static_texts[0]
                        if len(static_texts) > 1:
                            sender = static_texts[1]
                elif avatar_x is not None and has_button:
                    msg_type = "media"
                    ts = static_texts[0] if static_texts else ""
                    content = "[圖片 / 媒體卡片]"
                    row_pt = ax.get_point(row)
                    row_sz = ax.get_size(row)
                    if row_pt and row_sz and row_pt[1] >= 0 and row_sz[1] > 50:
                        y0 = int(round(avatar_y)) if (avatar_y is not None and avatar_y >= 0) else int(round(row_pt[1]))
                        h0 = max(60, int(round(row_pt[1] + row_sz[1] - y0 - 8)))
                        if is_self:
                            media_rect = {"x": int(round(avatar_x - 280)), "y": y0, "w": 265, "h": min(h0, 340)}
                        else:
                            media_rect = {"x": int(round(avatar_x + 40)), "y": y0, "w": 265, "h": min(h0, 340)}
                elif static_texts:
                    msg_type = "system"
                    content = " | ".join(static_texts)
                else:
                    continue

                messages.append(
                    ChatMessage(
                        index=start_idx + offset,
                        msg_type=msg_type,
                        content=content,
                        sender=sender,
                        time=ts,
                        is_self=is_self,
                        media_rect=media_rect,
                    )
                )
            return messages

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
                ok = self.switch_chat(target)
                if not ok:
                    raise IMAdapterError(f"無法切換到聊天對象：{target}", code="TARGET_NOT_FOUND")
            panes = self._locate_panes()
            input_area = panes.get("input_area")
            if not input_area:
                raise IMAdapterError("找不到訊息輸入框 AXTextArea。", code="UI_STRUCTURE_CHANGED")
            ax.set_bool(input_area, "AXFocused", True)
            time.sleep(0.05)
            err = ax.set_str(input_area, "AXValue", content)
            return err == 0

    def send_message(
        self, content: str, target: Optional[str] = None, dry_run: bool = False
    ) -> SendResult:
        with self._ui_lock:
            if target:
                ok = self.switch_chat(target)
                if not ok:
                    raise IMAdapterError(f"無法切換到聊天對象：{target}", code="TARGET_NOT_FOUND")
            panes = self._locate_panes()
            input_area = panes.get("input_area")
            if not input_area:
                raise IMAdapterError("找不到訊息輸入框 AXTextArea。", code="UI_STRUCTURE_CHANGED")
            resolved_target = target or self.get_current_chat()
            if dry_run:
                return SendResult(
                    ok=True,
                    target=resolved_target,
                    content=content,
                    dry_run=True,
                    detail="Dry-run verified input box & target",
                )
            ax.set_bool(input_area, "AXFocused", True)
            time.sleep(0.08)
            err = ax.set_str(input_area, "AXValue", content)
            if err != 0:
                raise IMAdapterError(f"寫入輸入框失敗 (AXError={err})。", code="SEND_FAILED")
            time.sleep(0.08)
            ax.send_key_to_pid(self.pid, self.KEYCODE_RETURN)
            time.sleep(0.18)
            remaining = (ax.get_str(input_area, "AXValue") or "").strip()
            if remaining == content.strip():
                ax.send_key_to_pid(self.pid, self.KEYCODE_RETURN, flags=0x100000)
                time.sleep(0.15)
            return SendResult(
                ok=True,
                target=resolved_target,
                content=content,
                dry_run=False,
                detail="Sent via AXValue + Return",
            )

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
                for ch in ax.get_children(cells[0]):
                    role = ax.get_str(ch, "AXRole")
                    if role == "AXImage":
                        d = (ax.get_str(ch, "AXDescription") or "").lower()
                        if "online" in d:
                            status = "online"
                        elif "offline" in d:
                            status = "offline"
                    elif role == "AXStaticText":
                        v = (ax.get_str(ch, "AXValue") or "").strip()
                        if v and not v.startswith("群成员") and not v.startswith("群公告"):
                            name = v
                if name:
                    members.append(MemberInfo(index=idx, name=name, status=status))
            return members

    def capture_media_thumbnail(self, x: float, y: float, w: float, h: float) -> Optional[bytes]:
        return ax.capture_window_rect_png(self.pid, x, y, w, h)

    def add_listener(
        self, target: str, callback: Callable[[ListenerEvent], None]
    ) -> None:
        with self._ui_lock:
            self._listeners[target] = callback
            for s in self.list_sessions(limit=80):
                if s.name == target or target in s.name:
                    self._last_seen[target] = (s.preview, s.time)
                    break

    def remove_listener(self, target: str) -> None:
        with self._ui_lock:
            self._listeners.pop(target, None)
            self._last_seen.pop(target, None)

    def list_listeners(self) -> List[str]:
        with self._ui_lock:
            return list(self._listeners.keys())

    def start_listening(self, interval: float = 1.5) -> None:
        if self._listen_thread and self._listen_thread.is_alive():
            return
        self._stop_event.clear()
        self._listening = True

        def _loop() -> None:
            while not self._stop_event.is_set():
                try:
                    with self._ui_lock:
                        sessions = self.list_sessions(limit=40)
                        for who, cb in list(self._listeners.items()):
                            for s in sessions:
                                if s.name == who or who in s.name:
                                    sig = (s.preview, s.time)
                                    prev = self._last_seen.get(who)
                                    if prev is not None and sig != prev and s.preview:
                                        self._last_seen[who] = sig
                                        self.switch_chat(s.name, exact=True, row_index=s.index)
                                        msgs = self.get_messages(limit=3)
                                        latest = msgs[-1] if msgs else ChatMessage(
                                            index=-1, msg_type="text", content=s.preview, time=s.time
                                        )
                                        cb(
                                            ListenerEvent(
                                                event_id=f"evt_{uuid.uuid4().hex[:10]}",
                                                type="message.received",
                                                adapter=self.adapter_id,
                                                chat=s.name,
                                                message=latest,
                                            )
                                        )
                                    elif prev is None:
                                        self._last_seen[who] = sig
                                    break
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
