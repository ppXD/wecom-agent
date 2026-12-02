"""Comprehensive unit tests for zero-focus-steal, user-context preservation, and 4-type cache extraction."""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from unittest import mock

from wecom_agent.adapters.mock import MockAdapter
from wecom_agent.adapters.wecom_mac import ax as real_ax
from wecom_agent.adapters.wecom_mac.adapter import WeComMacAdapter
from wecom_agent.adapters.wecom_mac.local_index import WeComPlaintextIndex, has_valid_media_magic
from wecom_agent.core.bus import CommandBus
from wecom_agent.core.models import IMAdapterError
from wecom_agent.core.policy import PolicyConfig, PolicyEngine
from wecom_agent.core.shadow import ShadowStore
from tests.test_wecom_mac_adapter_unit import FakeAXBackend, FakeAXNode, _make_adapter, _make_row


class ExtendedFakeAX(FakeAXBackend):
    """FakeAXBackend extended with zero-focus helpers (`preserve_user_context`, `press_menu_bar_item`, etc.)."""

    def __init__(self) -> None:
        super().__init__()
        self.events: List[str] = []
        self.menubar_paste_ok: bool = True
        self.typing_populates_input: bool = True
        self.action_names: Dict[int, List[str]] = {}
        self.clipboard_text: str = "copied text"
        self.clipboard_image_calls: List[str] = []
        self.clipboard_files_calls: List[List[str]] = []
        self.click_points: List[Tuple[float, float, bool]] = []
        self.ax_show_menu_calls: List[Any] = []
        self.input_node: Optional[FakeAXNode] = None
        self.frontmost_pid: int = 1111
        self.idle_seconds: float = 10.0
        self.selected_text_works: bool = False
        self.screen_capture_ok: bool = False
        self.captured_png: Optional[bytes] = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        self.scroll_sets: List[float] = []

    def get_frontmost_pid(self) -> int:
        return self.frontmost_pid

    def get_user_idle_seconds(self) -> float:
        return self.idle_seconds

    def has_screen_capture_permission(self) -> bool:
        return self.screen_capture_ok

    def capture_window_rect_png(self, pid: int, x: float, y: float, w: float, h: float) -> Optional[bytes]:
        self.events.append("capture_window_rect_png")
        return self.captured_png if self.screen_capture_ok else None

    def set_float(self, node: FakeAXNode, attr: str, val: float) -> int:
        self.scroll_sets.append(val)
        return 0

    def set_str(self, node: FakeAXNode, attr: str, val: str) -> int:
        if attr == "AXValue":
            node.value = val
        elif attr == "AXSelectedText" and self.selected_text_works:
            node.value = f"{node.value}{val}"
        return 0

    def get_action_names(self, node: FakeAXNode) -> List[str]:
        return list(self.action_names.get(id(node), []))

    def perform_action(self, node: FakeAXNode, action: str) -> int:
        self.events.append(f"perform:{action}")
        return 0

    def activate_pid(self, pid: int) -> bool:
        self.events.append(f"activate_pid:{pid}")
        return True

    def press_menu_bar_item(self, app_el: Any, menu_titles: Sequence[str], item_titles: Sequence[str]) -> bool:
        self.events.append(f"menubar:{list(item_titles)}:{self.menubar_paste_ok}")
        return self.menubar_paste_ok

    def preserve_user_context(
        self,
        wecom_pid: int,
        *,
        restore_focus: bool = True,
        restore_mouse: bool = True,
        restore_clipboard_flag: bool = False,
    ):
        from contextlib import contextmanager

        events = self.events

        @contextmanager
        def _cm():
            events.append(f"ctx_enter:f={int(restore_focus)},m={int(restore_mouse)},c={int(restore_clipboard_flag)}")
            try:
                yield {"prev_pid": 9999, "prev_mouse": (120.0, 240.0), "had_clipboard": restore_clipboard_flag}
            finally:
                events.append(f"ctx_exit:f={int(restore_focus)},m={int(restore_mouse)},c={int(restore_clipboard_flag)}")

        return _cm()

    def set_clipboard_image(self, image_path: str) -> bool:
        self.clipboard_image_calls.append(image_path)
        self.events.append("set_clipboard_image")
        return True

    def set_clipboard_files(self, filepaths: Sequence[str]) -> bool:
        self.clipboard_files_calls.append(list(filepaths))
        self.events.append("set_clipboard_files")
        return True

    def get_clipboard_text(self) -> str:
        return self.clipboard_text

    def clear_clipboard(self) -> None:
        self.events.append("clear_clipboard")

    def click_point(self, x: float, y: float, right_click: bool = False) -> None:
        self.click_points.append((x, y, right_click))
        self.events.append(f"click_point:{int(right_click)}")

    def click_context_menu_item(
        self, app: Any, target_el: FakeAXNode, keywords: Sequence[str], pid: int = 0
    ) -> Optional[str]:
        self.ax_show_menu_calls.append((target_el, list(keywords)))
        self.events.append(f"ctx_menu_el:{keywords[0]}")
        return keywords[0] if keywords else "ok"

    def click_context_menu_at(
        self, app: Any, x: float, y: float, keywords: List[str], pid: int = 0
    ) -> Optional[str]:
        self.events.append(f"ctx_menu_at:{keywords[0]}")
        return super().click_context_menu_at(app, x, y, keywords, pid=pid)

    def type_unicode_to_pid(self, pid: int, text: str) -> None:
        super().type_unicode_to_pid(pid, text)
        if self.typing_populates_input and self.input_node is not None:
            self.input_node.value = f"{self.input_node.value}{text}"

    def sniff_media_file(self, path: Path) -> Tuple[str, str, str]:
        return real_ax.sniff_media_file(path)


class TestAXContextPrimitives(unittest.TestCase):
    def test_preserve_user_context_restores_focus_mouse_and_clipboard_even_on_error(self) -> None:
        calls: List[str] = []
        front_pids = iter([1111, 4242])  # before: user app 1111; on exit: WeCom 4242

        with (
            mock.patch.dict(os.environ, {"WECOM_AGENT_RESTORE_USER_CONTEXT": "1"}, clear=False),
            mock.patch.object(real_ax, "get_frontmost_pid", side_effect=lambda: next(front_pids)),
            mock.patch.object(real_ax, "get_mouse_location", return_value=(333.5, 444.5)),
            mock.patch.object(real_ax, "snapshot_clipboard", return_value={"kind": "text", "text": "keep-me"}),
            mock.patch.object(real_ax, "restore_clipboard", side_effect=lambda s: calls.append(f"clip:{s['text']}")),
            mock.patch.object(real_ax, "warp_mouse", side_effect=lambda x, y: calls.append(f"mouse:{x},{y}") or True),
            mock.patch.object(real_ax, "activate_pid", side_effect=lambda p: calls.append(f"focus:{p}") or True),
        ):
            with self.assertRaises(RuntimeError):
                with real_ax.preserve_user_context(
                    4242, restore_focus=True, restore_mouse=True, restore_clipboard_flag=True
                ) as ctx:
                    self.assertEqual(ctx["prev_pid"], 1111)
                    self.assertEqual(ctx["prev_mouse"], (333.5, 444.5))
                    self.assertTrue(ctx["had_clipboard"])
                    raise RuntimeError("boom")

        self.assertEqual(calls, ["clip:keep-me", "mouse:333.5,444.5", "focus:1111"])

    def test_preserve_user_context_skips_activate_if_focus_never_left_or_already_wecom(self) -> None:
        # Case 1: focus stayed on user app (zero-focus operation succeeded)
        with (
            mock.patch.dict(os.environ, {"WECOM_AGENT_RESTORE_USER_CONTEXT": "1"}, clear=False),
            mock.patch.object(real_ax, "get_frontmost_pid", return_value=1111),
            mock.patch.object(real_ax, "activate_pid") as m_act,
        ):
            with real_ax.preserve_user_context(4242, restore_focus=True, restore_mouse=False):
                pass
            m_act.assert_not_called()

        # Case 2: user was already in WeCom
        with (
            mock.patch.dict(os.environ, {"WECOM_AGENT_RESTORE_USER_CONTEXT": "1"}, clear=False),
            mock.patch.object(real_ax, "get_frontmost_pid", return_value=4242),
            mock.patch.object(real_ax, "activate_pid") as m_act2,
        ):
            with real_ax.preserve_user_context(4242, restore_focus=True, restore_mouse=False):
                pass
            m_act2.assert_not_called()

    def test_preserve_user_context_respects_disable_env(self) -> None:
        with (
            mock.patch.dict(os.environ, {"WECOM_AGENT_RESTORE_USER_CONTEXT": "0"}, clear=False),
            mock.patch.object(real_ax, "get_frontmost_pid") as m_front,
            mock.patch.object(real_ax, "get_mouse_location") as m_mouse,
            mock.patch.object(real_ax, "snapshot_clipboard") as m_clip,
        ):
            with real_ax.preserve_user_context(4242, restore_focus=True, restore_mouse=True, restore_clipboard_flag=True):
                pass
            m_front.assert_not_called()
            m_mouse.assert_not_called()
            m_clip.assert_not_called()

    def test_click_context_menu_item_prefers_zero_mouse_axshowmenu(self) -> None:
        with (
            mock.patch.object(real_ax, "get_action_names", return_value=["AXShowMenu"]),
            mock.patch.object(real_ax, "perform_action", return_value=0) as m_perf,
            mock.patch.object(real_ax, "find_open_menu_items", return_value=[("引用", 777, "custom_row")]),
            mock.patch.object(real_ax, "get_mouse_location", return_value=(10.0, 20.0)),
            mock.patch.object(real_ax, "warp_mouse", return_value=True) as m_warp,
            mock.patch.object(real_ax, "click_point") as m_click,
            mock.patch.object(real_ax.time, "sleep"),
        ):
            chosen = real_ax.click_context_menu_item(100, 200, ["引用"], pid=42)
            self.assertEqual(chosen, "引用")
            m_click.assert_not_called()
            self.assertEqual(m_perf.call_args_list[0].args, (200, "AXShowMenu"))
            self.assertEqual(m_perf.call_args_list[1].args, (777, "AXPress"))
            m_warp.assert_called_once_with(10.0, 20.0)

    def test_click_context_menu_at_restores_mouse_cursor_even_when_not_found(self) -> None:
        with (
            mock.patch.object(real_ax, "get_mouse_location", return_value=(512.0, 384.0)),
            mock.patch.object(real_ax, "click_point") as m_click,
            mock.patch.object(real_ax, "find_open_menu_items", return_value=[]),
            mock.patch.object(real_ax, "send_key_to_pid") as m_esc,
            mock.patch.object(real_ax, "warp_mouse", return_value=True) as m_warp,
            mock.patch.object(real_ax.time, "sleep"),
        ):
            res = real_ax.click_context_menu_at(100, 800.0, 600.0, ["引用"], pid=42)
            self.assertIsNone(res)
            m_click.assert_called_once_with(800.0, 600.0, right_click=True)
            m_esc.assert_called_once_with(42, real_ax.KEYCODE_ESCAPE)
            m_warp.assert_called_once_with(512.0, 384.0)

    def test_press_menu_bar_item_releases_cf_ref_and_respects_enabled(self) -> None:
        # Mock tree: mb(10) -> top(11 "编辑") -> sub(12) -> mi(13 "粘贴")
        children_map = {10: [11], 11: [12], 12: [13]}
        titles = {11: "编辑", 13: "粘贴"}
        with (
            mock.patch.object(real_ax, "get_attr_raw", return_value=(0, 10)),
            mock.patch.object(real_ax, "get_children", side_effect=lambda x: children_map.get(x, [])),
            mock.patch.object(real_ax, "get_str", side_effect=lambda x, a: titles.get(x) if a == "AXTitle" else None),
            mock.patch.object(real_ax, "get_bool", return_value=True),
            mock.patch.object(real_ax, "perform_action", return_value=0) as m_perf,
            mock.patch.object(real_ax._cf, "CFRelease") as m_rel,
        ):
            self.assertTrue(real_ax.press_menu_bar_item(1, ["编辑", "Edit"], ["粘贴", "Paste"]))
            m_perf.assert_called_once_with(13, "AXPress")
            m_rel.assert_called_once_with(10)

        # Disabled menu item must return False and still release CF ref
        with (
            mock.patch.object(real_ax, "get_attr_raw", return_value=(0, 10)),
            mock.patch.object(real_ax, "get_children", side_effect=lambda x: children_map.get(x, [])),
            mock.patch.object(real_ax, "get_str", side_effect=lambda x, a: titles.get(x) if a == "AXTitle" else None),
            mock.patch.object(real_ax, "get_bool", return_value=False),
            mock.patch.object(real_ax, "perform_action") as m_perf2,
            mock.patch.object(real_ax._cf, "CFRelease") as m_rel2,
        ):
            self.assertFalse(real_ax.press_menu_bar_item(1, ["编辑"], ["粘贴"]))
            m_perf2.assert_not_called()
            m_rel2.assert_called_once_with(10)

    def test_sniff_media_file_detects_silk_and_amr_and_extensionless_jpeg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p_silk = Path(tmp) / "voice.dat"
            p_silk.write_bytes(b"\x02#!SILK_V3" + b"\x00" * 200)
            self.assertEqual(real_ax.sniff_media_file(p_silk), ("audio", "audio/silk", ".silk"))
            self.assertTrue(has_valid_media_magic(p_silk, "audio"))

            p_amr = Path(tmp) / "voice.amr"
            p_amr.write_bytes(b"#!AMR\n" + b"\x00" * 100)
            self.assertEqual(real_ax.sniff_media_file(p_amr), ("audio", "audio/amr", ".amr"))
            self.assertTrue(has_valid_media_magic(p_amr, "audio"))

            p_jpg = Path(tmp) / "no_ext_hash_123"
            p_jpg.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 600)
            self.assertEqual(real_ax.sniff_media_file(p_jpg), ("image", "image/jpeg", ".jpg"))
            self.assertTrue(has_valid_media_magic(p_jpg, "image"))


class TestFourTypeLocalCacheExtraction(unittest.TestCase):
    def test_extensionless_image_and_silk_voice_cache_extraction_zero_ui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Documents"
            prof = root / "Profiles" / "TESTPROF"
            img_dir = prof / "Caches" / "Images" / "2026-12"
            voice_dir = prof / "Caches" / "Voices" / "2026-12"
            img_dir.mkdir(parents=True)
            voice_dir.mkdir(parents=True)
            (root / "Profiles" / "setting.json").write_text('{"CurrentProfile": "TESTPROF"}', encoding="utf-8")

            # Extensionless JPEG in Caches/Images/
            img_file = img_dir / "abc123def456"
            img_file.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 1024)
            # Corrupt/truncated voice file (should be skipped) + valid SILK_V3 .dat
            bad_voice = voice_dir / "000_bad.dat"
            bad_voice.write_bytes(b"NOT_AUDIO" * 30)
            good_voice = voice_dir / "voice_ok.dat"
            good_voice.write_bytes(b"\x02#!SILK_V3" + b"\x11" * 512)

            now = time.time()
            os.utime(bad_voice, (now - 5, now - 5))
            os.utime(good_voice, (now - 1, now - 1))
            os.utime(img_file, (now - 1, now - 1))

            idx = WeComPlaintextIndex(documents_root=root)

            # 1. Plaintext index resolves both image and voice directly
            img_hit = idx.resolve_recent_image(since_ts=now - 60)
            self.assertIsNotNone(img_hit)
            assert img_hit is not None
            self.assertEqual(Path(img_hit["path"]).resolve(), img_file.resolve())
            self.assertEqual(img_hit["kind"], "image")

            voice_hit = idx.resolve_recent_voice(since_ts=now - 60)
            self.assertIsNotNone(voice_hit)
            assert voice_hit is not None
            self.assertEqual(Path(voice_hit["path"]).resolve(), good_voice.resolve())
            self.assertEqual(voice_hit["kind"], "audio")

            # 2. Adapter.extract_message_media extracts BOTH with allow_ui_fallback=False (0 UI calls!)
            fake_ax = ExtendedFakeAX()
            adapter, _ = _make_adapter(fake_ax, [])
            adapter._local_index = idx
            out_dir = Path(tmp) / "out"

            with mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax):
                res_img = adapter.extract_message_media(
                    msg_index=0,
                    out_dir=str(out_dir),
                    expected_content="[圖片 320×240]",
                    allow_ui_fallback=False,
                    since_ts=now - 60,
                )
                self.assertEqual(res_img["kind"], "image")
                self.assertEqual(res_img["source"], "local_image_cache")
                self.assertTrue(res_img["name"].endswith(".jpg"))
                self.assertEqual(res_img["mime"], "image/jpeg")
                self.assertTrue(Path(res_img["path"]).is_file())

                res_voice = adapter.extract_message_media(
                    msg_index=1,
                    out_dir=str(out_dir),
                    expected_content='[語音 5"]',
                    allow_ui_fallback=False,
                    since_ts=now - 60,
                )
                self.assertEqual(res_voice["kind"], "audio")
                self.assertEqual(res_voice["source"], "local_voice_cache")
                self.assertEqual(res_voice["mime"], "audio/silk")
                self.assertTrue(Path(res_voice["path"]).is_file())
                self.assertEqual(fake_ax.events, [])


class TestAdapterZeroFocusBehaviors(unittest.TestCase):
    def test_copy_message_text_zero_focus_for_textarea_and_static_card_and_preserves_ctx_on_fallback(self) -> None:
        row_ta = _make_row([FakeAXNode(role="AXTextArea", value="hello direct")])
        row_card = _make_row([FakeAXNode(role="AXStaticText", value="spec.pdf"), FakeAXNode(role="AXStaticText", value="1.2M")])
        row_empty = _make_row([FakeAXNode(role="AXImage", pos=(1400.0, 410.0), size=(120.0, 80.0))])
        fake_ax = ExtendedFakeAX()
        adapter, _ = _make_adapter(fake_ax, [row_ta, row_card, row_empty])

        with (
            mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax),
            mock.patch.object(adapter, "activate_window") as m_act,
            mock.patch("wecom_agent.adapters.wecom_mac.adapter.time.sleep"),
        ):
            self.assertEqual(adapter.copy_message_text(0), "hello direct")
            self.assertEqual(adapter.copy_message_text(1), "spec.pdf\n1.2M")
            m_act.assert_not_called()
            self.assertEqual(fake_ax.events, [])

            # Fallback row preserves focus+mouse+clipboard
            self.assertEqual(adapter.copy_message_text(2), "copied text")
            m_act.assert_called_once()
            self.assertEqual(fake_ax.events[0], "ctx_enter:f=1,m=1,c=1")
            self.assertEqual(fake_ax.events[-1], "ctx_exit:f=1,m=1,c=1")

            # Strict WECOM_AGENT_NO_FOCUS_STEAL=1 blocks fallback cleanly
            with mock.patch.dict(os.environ, {"WECOM_AGENT_NO_FOCUS_STEAL": "1"}, clear=False):
                with self.assertRaises(IMAdapterError) as cm:
                    adapter.copy_message_text(2)
                self.assertEqual(cm.exception.code, "FOCUS_STEAL_BLOCKED")

    def test_transcribe_voice_skips_focus_when_already_transcribed_and_restores_before_asr_sleep(self) -> None:
        row_done = _make_row([FakeAXNode(role="AXTextArea", value="已經轉好的語音文字")])
        row_pending = _make_row([FakeAXNode(role="AXStaticText", value='5"'), FakeAXNode(role="AXImage", description="voice", pos=(1400.0, 410.0), size=(80.0, 32.0))])
        fake_ax = ExtendedFakeAX()
        adapter, _ = _make_adapter(fake_ax, [row_done, row_pending])

        def _fake_sleep(sec: float) -> None:
            if sec >= 1.0:
                fake_ax.events.append("asr_sleep")
                row_pending.children[0].children.append(FakeAXNode(role="AXTextArea", value="轉寫結果"))

        with (
            mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax),
            mock.patch.object(adapter, "activate_window") as m_act,
            mock.patch("wecom_agent.adapters.wecom_mac.adapter.time.sleep", side_effect=_fake_sleep),
        ):
            # 1. Already transcribed -> ZERO focus steal
            self.assertEqual(adapter.transcribe_voice_message(0), "已經轉好的語音文字")
            m_act.assert_not_called()

            # 2. Un-transcribed -> user context exits BEFORE 1.2s ASR sleep!
            out = adapter.transcribe_voice_message(1)
            self.assertEqual(out, "轉寫結果")
            m_act.assert_called_once()
            self.assertLess(fake_ax.events.index("ctx_exit:f=1,m=1,c=0"), fake_ax.events.index("asr_sleep"))

    def test_send_at_message_background_first_and_brief_focus_fallback(self) -> None:
        fake_ax = ExtendedFakeAX()
        adapter, _ = _make_adapter(fake_ax, [])
        fake_ax.input_node = adapter._locate_panes()["input_area"]

        with (
            mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax),
            mock.patch.object(adapter, "activate_window") as m_act,
            mock.patch.object(adapter, "_commit_send"),
            mock.patch("wecom_agent.adapters.wecom_mac.adapter.time.sleep"),
        ):
            # 1. Background-first succeeds without activate_window
            res = adapter.send_at_message("請確認", ["Alice"], target="KE.S")
            self.assertTrue(res.ok)
            self.assertIn("background_pid", res.detail)
            m_act.assert_not_called()

            # 2. When background CGEvent leaves input empty, fallback activates inside user_context
            fake_ax.typing_populates_input = False
            fake_ax.events.clear()
            res2 = adapter.send_at_message("請確認", ["Alice"], target="KE.S")
            self.assertTrue(res2.ok)
            self.assertIn("brief_focus_fallback", res2.detail)
            m_act.assert_called_once()
            self.assertIn("ctx_enter:f=1,m=0,c=0", fake_ax.events)
            self.assertIn("ctx_exit:f=1,m=0,c=0", fake_ax.events)

    def test_send_image_and_send_files_menubar_background_and_no_focus_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "shot.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
            doc = Path(tmp) / "spec.pdf"
            doc.write_bytes(b"%PDF-1.4\n")

            fake_ax = ExtendedFakeAX()
            adapter, _ = _make_adapter(fake_ax, [])

            with (
                mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax),
                mock.patch.object(adapter, "activate_window") as m_act,
                mock.patch("wecom_agent.adapters.wecom_mac.adapter.time.sleep"),
            ):
                # 1. Background AXMenuBar Paste succeeds -> 0 activate_window calls, clipboard preserved!
                res_img = adapter.send_image(str(img), target="KE.S")
                self.assertIn("background_menubar_paste", res_img.detail)
                res_files = adapter.send_files([str(doc)], target="KE.S")
                self.assertIn("background_menubar_paste", res_files.detail)
                m_act.assert_not_called()
                self.assertIn("ctx_enter:f=1,m=0,c=1", fake_ax.events)
                self.assertIn("ctx_exit:f=1,m=0,c=1", fake_ax.events)

                # 2a. MenuBar Paste unavailable + WeCom ALREADY frontmost -> frontmost_cmd_v, 0 activate
                fake_ax.menubar_paste_ok = False
                fake_ax.frontmost_pid = adapter.pid
                with mock.patch.dict(os.environ, {"WECOM_AGENT_NO_FOCUS_STEAL": "1"}, clear=False):
                    res_fm = adapter.send_image(str(img), target="KE.S")
                    self.assertIn("frontmost_cmd_v", res_fm.detail)
                    m_act.assert_not_called()

                # 2b. MenuBar Paste unavailable + WeCom in BACKGROUND + WECOM_AGENT_NO_FOCUS_STEAL=1 -> honest FOCUS_STEAL_BLOCKED
                fake_ax.frontmost_pid = 1111
                with mock.patch.dict(os.environ, {"WECOM_AGENT_NO_FOCUS_STEAL": "1"}, clear=False):
                    with self.assertRaises(IMAdapterError) as cm_img:
                        adapter.send_image(str(img), target="KE.S")
                    self.assertEqual(cm_img.exception.code, "FOCUS_STEAL_BLOCKED")
                    m_act.assert_not_called()

                # 3. MenuBar Paste unavailable + normal mode -> brief focus fallback + clipboard & focus restore
                fake_ax.events.clear()
                res_fb = adapter.send_files([str(doc)], target="KE.S")
                self.assertIn("brief_focus_cmd_v", res_fb.detail)
                m_act.assert_called_once()
                self.assertEqual(fake_ax.events[0], "ctx_enter:f=1,m=0,c=1")
                self.assertEqual(fake_ax.events[-1], "ctx_exit:f=1,m=0,c=1")

    def test_send_at_fallback_plain_text_and_no_focus_guard(self) -> None:
        fake_ax = ExtendedFakeAX()
        fake_ax.typing_populates_input = False
        adapter, inp = _make_adapter(fake_ax, [])
        fake_ax.input_node = inp

        with (
            mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax),
            mock.patch.object(adapter, "activate_window") as m_act,
            mock.patch.object(adapter, "_commit_send"),
            mock.patch("wecom_agent.adapters.wecom_mac.adapter.time.sleep"),
        ):
            # 1. fallback_plain_text=True succeeds in background via AXValue with 0 activate_window
            with mock.patch.dict(os.environ, {"WECOM_AGENT_NO_FOCUS_STEAL": "1"}, clear=False):
                res = adapter.send_at_message("請確認", ["Alice"], target="KE.S", fallback_plain_text=True)
                self.assertTrue(res.ok)
                self.assertIn("background_plain_text", res.detail)
                self.assertEqual(inp.value, "@Alice 請確認")
                m_act.assert_not_called()

            # 2. Without fallback_plain_text under WECOM_AGENT_NO_FOCUS_STEAL=1 -> honest FOCUS_STEAL_BLOCKED (no empty send!)
            with mock.patch.dict(os.environ, {"WECOM_AGENT_NO_FOCUS_STEAL": "1"}, clear=False):
                with self.assertRaises(IMAdapterError) as cm:
                    adapter.send_at_message("請確認", ["Alice"], target="KE.S", fallback_plain_text=False)
                self.assertEqual(cm.exception.code, "FOCUS_STEAL_BLOCKED")
                m_act.assert_not_called()

    def test_mark_session_read_zero_focus_and_quote_reply_ax_selected_text(self) -> None:
        ta = FakeAXNode(role="AXTextArea", value="原文", pos=(1450.0, 410.0), size=(200.0, 30.0))
        row = _make_row([ta])
        fake_ax = ExtendedFakeAX()
        fake_ax.selected_text_works = True
        adapter, inp = _make_adapter(fake_ax, [row])
        switched: List[str] = []

        def _fake_switch(target: str, exact: bool = False, row_index: Optional[int] = None) -> bool:
            switched.append(target)
            return True

        adapter.switch_chat = _fake_switch  # type: ignore[method-assign]
        with (
            mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax),
            mock.patch.object(adapter, "activate_window") as m_act,
            mock.patch("wecom_agent.adapters.wecom_mac.adapter.time.sleep"),
        ):
            # mark_session_read(read=True) uses background switch_chat + restore -> 0 activate_window!
            self.assertTrue(adapter.mark_session_read("產品群", read=True))
            self.assertEqual(switched, ["產品群", "KE.S"])
            m_act.assert_not_called()

            # quote_reply uses AXSelectedText when supported -> no dropped background type_unicode_to_pid!
            inp.value = "@KE.S "
            adapter._ensure_msg_row_visible = lambda idx: (row, 1960.0)  # type: ignore[method-assign]
            adapter._find_row_bubble_point = lambda r, mx: (1460.0, 420.0)  # type: ignore[method-assign]
            adapter._commit_send = lambda el, expected_clear_text="": None  # type: ignore[method-assign]
            res = adapter.quote_reply(0, "@KE.S 收到已處理")
            self.assertTrue(res.ok)
            self.assertEqual(inp.value, "@KE.S 收到已處理")
            self.assertEqual(fake_ax.typed_calls, [])

    def test_copy_deep_card_and_bg_snapshot_and_active_user_guards(self) -> None:
        nested_card = FakeAXNode(
            role="AXGroup",
            children=[FakeAXNode(role="AXButton", title="專案週報連結", description="Q4 週報摘要")],
        )
        row_nested = _make_row([nested_card])
        row_img = _make_row([FakeAXNode(role="AXImage", pos=(1420.0, 410.0), size=(160.0, 120.0))])
        fake_ax = ExtendedFakeAX()
        fake_ax.screen_capture_ok = True
        adapter, _ = _make_adapter(fake_ax, [row_nested, row_img])

        with (
            mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax),
            mock.patch.object(adapter, "activate_window") as m_act,
            mock.patch("wecom_agent.adapters.wecom_mac.adapter.time.sleep"),
        ):
            # 1. Deep card scan extracts nested AXTitle/AXDescription with 0 focus steal
            copied = adapter.copy_message_text(0)
            self.assertIn("專案週報連結", copied)
            m_act.assert_not_called()

            # 2. extract_message_media under WECOM_AGENT_NO_FOCUS_STEAL=1 uses background window snapshot!
            with tempfile.TemporaryDirectory() as tmp:
                with mock.patch.dict(os.environ, {"WECOM_AGENT_NO_FOCUS_STEAL": "1"}, clear=False):
                    res = adapter.extract_message_media(1, tmp, allow_ui_fallback=True)
                    self.assertEqual(res["kind"], "snapshot")
                    self.assertEqual(res["source"], "background_window_snapshot")
                    self.assertTrue(Path(res["path"]).is_file())
                    m_act.assert_not_called()

            # 3. _is_user_actively_in_wecom guard detects active typing in WeCom
            fake_ax.frontmost_pid = adapter.pid
            fake_ax.idle_seconds = 0.5
            self.assertTrue(adapter._is_user_actively_in_wecom(idle_threshold_s=3.0))
            fake_ax.idle_seconds = 8.0
            self.assertFalse(adapter._is_user_actively_in_wecom(idle_threshold_s=3.0))
            fake_ax.frontmost_pid = 1111
            fake_ax.idle_seconds = 0.1
            self.assertFalse(adapter._is_user_actively_in_wecom(idle_threshold_s=3.0))

    def test_offline_voice_asr_and_prefer_offline_zero_focus(self) -> None:
        from wecom_agent.adapters.wecom_mac import voice_asr

        with tempfile.TemporaryDirectory() as tmp:
            silk_file = Path(tmp) / "voice.dat"
            silk_file.write_bytes(b"\x02#!SILK_V3" + b"\x11\x22\x33")
            self.assertTrue(voice_asr.is_silk_v3_file(silk_file))
            stripped = voice_asr.strip_wechat_silk_header(silk_file, Path(tmp) / "clean.silk")
            self.assertTrue(stripped.read_bytes().startswith(b"#!SILK_V3"))

            wav_in = Path(tmp) / "in.wav"
            wav_in.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 40)
            wav_out = Path(tmp) / "out.wav"
            dec = voice_asr.decode_voice_to_wav(wav_in, wav_out)
            self.assertTrue(dec["ok"])
            self.assertEqual(dec["decoder"], "passthrough_wav")

            row_voice = _make_row([FakeAXNode(role="AXStaticText", value='4"')])
            fake_ax = ExtendedFakeAX()
            adapter, _ = _make_adapter(fake_ax, [row_voice])
            fake_idx = mock.MagicMock()
            fake_idx.resolve_recent_voice.return_value = {"path": str(wav_in), "kind": "audio"}
            adapter._local_index = fake_idx

            with (
                mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax),
                mock.patch.object(adapter, "activate_window") as m_act,
                mock.patch.object(
                    voice_asr,
                    "transcribe_voice_file",
                    return_value={"text": "這是離線轉寫的語音內容", "engine": "macos_speech_on_device"},
                ),
            ):
                txt = adapter.transcribe_voice_message(0, prefer_offline=True)
                self.assertEqual(txt, "這是離線轉寫的語音內容")
                m_act.assert_not_called()

    def test_start_listening_protects_active_user_and_restores_open_chat(self) -> None:
        from wecom_agent.core.models import ChatMessage, ChatSession

        fake_ax = ExtendedFakeAX()
        adapter, _ = _make_adapter(fake_ax, [], chat_title="KE.S")
        adapter._listeners = {}
        adapter._last_seen = {}
        adapter._listen_mode = "whitelist"
        adapter._filter_mute = True
        adapter._global_callback = None
        adapter._listening = False
        adapter._listen_thread = None
        adapter._stop_event = threading.Event()
        switched: List[str] = []
        events_got: List[Any] = []

        # Sequence of session snapshots: initial baseline, then new message in 產品群 while user busy, then another while user idle
        snaps = iter(
            [
                [ChatSession(index=0, name="產品群", preview="old", time="10:00")],
                [ChatSession(index=0, name="產品群", preview="new_while_busy", time="10:01")],
                [ChatSession(index=0, name="產品群", preview="new_while_idle", time="10:02")],
            ]
        )
        cur_snap = [ChatSession(index=0, name="產品群", preview="old", time="10:00")]

        def _fake_list_sessions(limit: int = 30, offset: int = 0, _bg: bool = False):
            nonlocal cur_snap
            try:
                cur_snap = next(snaps)
            except StopIteration:
                pass
            return cur_snap

        def _fake_switch(target: str, exact: bool = False, row_index: Optional[int] = None) -> bool:
            switched.append(target)
            return True

        adapter.list_sessions = _fake_list_sessions  # type: ignore[method-assign]
        adapter.switch_chat = _fake_switch  # type: ignore[method-assign]
        adapter.get_messages = lambda target=None, limit=30, _bg=False: [  # type: ignore[method-assign]
            ChatMessage(index=0, msg_type="text", content="full_msg_body", time="10:02")
        ]

        with mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax):
            adapter.add_listener("產品群", lambda ev: events_got.append(ev))
            # 1. User is actively typing inside WeCom -> listener MUST NOT switch chats!
            fake_ax.frontmost_pid = adapter.pid
            fake_ax.idle_seconds = 0.2
            adapter.start_listening(interval=0.04)
            deadline = time.perf_counter() + 2.0
            while len(events_got) < 1 and time.perf_counter() < deadline:
                time.sleep(0.02)
            self.assertEqual(len(events_got), 1)
            self.assertEqual(events_got[0].message.content, "new_while_busy")
            self.assertEqual(switched, [])

            # 2. User leaves WeCom -> listener switches to read full body AND restores KE.S!
            fake_ax.frontmost_pid = 1111
            fake_ax.idle_seconds = 10.0
            deadline = time.perf_counter() + 2.0
            while len(events_got) < 2 and time.perf_counter() < deadline:
                time.sleep(0.02)
            adapter.stop_listening()
            self.assertEqual(len(events_got), 2)
            self.assertEqual(events_got[1].message.content, "full_msg_body")
            self.assertEqual(switched, ["產品群", "KE.S"])

    def test_no_focus_steal_blocks_context_menu_actions_and_open_media_restores_mouse(self) -> None:
        ta = FakeAXNode(role="AXTextArea", value="hello", pos=(1450.0, 410.0), size=(200.0, 30.0))
        row = _make_row([ta])
        fake_ax = ExtendedFakeAX()
        fake_ax.action_names[id(ta)] = ["AXShowMenu"]
        adapter, _ = _make_adapter(fake_ax, [row])

        with (
            mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax),
            mock.patch.object(adapter, "activate_window") as m_act,
            mock.patch("wecom_agent.adapters.wecom_mac.adapter.time.sleep"),
        ):
            # Strict WECOM_AGENT_NO_FOCUS_STEAL=1 blocks quote_reply, forward_message, recall_message, open_message_media
            with mock.patch.dict(os.environ, {"WECOM_AGENT_NO_FOCUS_STEAL": "1"}, clear=False):
                for fn in (
                    lambda: adapter.quote_reply(0, "reply"),
                    lambda: adapter.forward_message(0, ["Alice"]),
                    lambda: adapter.recall_message(0, confirm=True),
                    lambda: adapter.open_message_media(0),
                ):
                    with self.assertRaises(IMAdapterError) as cm:
                        fn()
                    self.assertEqual(cm.exception.code, "FOCUS_STEAL_BLOCKED")
            m_act.assert_not_called()

            # Normal open_message_media preserves mouse cursor (restore_focus=False, restore_mouse=True)
            fake_ax.events.clear()
            self.assertTrue(adapter.open_message_media(0))
            self.assertEqual(fake_ax.events[0], "ctx_enter:f=0,m=1,c=0")
            self.assertEqual(fake_ax.events[-1], "ctx_exit:f=0,m=1,c=0")

            # _open_row_context_menu uses AXShowMenu element path instead of coordinate click
            fake_ax.events.clear()
            chosen = adapter._open_row_context_menu(row, 1960.0, ["引用"])
            self.assertEqual(chosen, "引用")
            self.assertEqual(len(fake_ax.ax_show_menu_calls), 1)
            self.assertEqual(fake_ax.menu_calls, [])


class TestBusRestoreChatAndIdleWait(unittest.TestCase):
    def test_restore_chat_across_all_write_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "a.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            doc = Path(tmp) / "b.pdf"
            doc.write_bytes(b"%PDF-1.4\n")

            adapter = MockAdapter()
            adapter.switch_chat("文件传输助手")
            policy = PolicyEngine(PolicyConfig(allow_external_write=True))
            bus = CommandBus(adapter=adapter, policy=policy)

            cases = [
                ("message.send", {"target": "研發測試群", "content": "hi", "restore_chat": True}),
                ("message.send_at", {"target": "研發測試群", "content": "hi", "at_members": ["Alice"], "restore_chat": True}),
                ("message.send_image", {"target": "研發測試群", "image_path": str(img), "restore_chat": True}),
                ("message.send_files", {"target": "研發測試群", "filepaths": [str(doc)], "restore_chat": True}),
                ("message.quote_reply", {"target": "研發測試群", "msg_index": 0, "content": "noted", "restore_chat": True}),
                ("message.forward", {"target": "研發測試群", "msg_index": 0, "targets": ["文件传输助手"], "restore_chat": True}),
            ]
            for action_id, params in cases:
                self.assertEqual(adapter.get_current_chat(), "文件传输助手")
                resp = bus.execute(action_id, params)
                self.assertTrue(resp["ok"], f"{action_id} failed: {resp}")
                self.assertEqual(adapter.get_current_chat(), "文件传输助手", f"{action_id} did not restore_chat")

    def test_wait_idle_seconds_runs_outside_exec_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adapter = MockAdapter()
            policy = PolicyEngine(PolicyConfig(allow_external_write=True))
            bus = CommandBus(adapter=adapter, policy=policy)

            idle_flag = {"ready": False}
            adapter.user_idle_seconds = lambda: 5.0 if idle_flag["ready"] else 0.0  # type: ignore[method-assign]

            res_holder: Dict[str, Any] = {}

            def _writer() -> None:
                res_holder["send"] = bus.execute(
                    "message.send_at",
                    {
                        "target": "研發測試群",
                        "content": "ping",
                        "at_members": ["Alice"],
                        "wait_idle_seconds": 2.0,
                        "idle_timeout_seconds": 5.0,
                    },
                )

            t = threading.Thread(target=_writer)
            t.start()
            time.sleep(0.08)

            # While writer is waiting for user idle, another action acquires _exec_lock immediately!
            t0 = time.perf_counter()
            r_concurrent = bus.execute("session.current", {})
            dt = time.perf_counter() - t0
            self.assertTrue(r_concurrent["ok"])
            self.assertLess(dt, 0.5)

            idle_flag["ready"] = True
            t.join(timeout=3.0)
            self.assertFalse(t.is_alive())
            self.assertTrue(res_holder["send"]["ok"], res_holder["send"])

    def test_media_extract_infers_expected_content_from_shadow_without_switching_chat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            shadow = ShadowStore(db_path=Path(tmp) / "shadow.db")
            try:
                shadow.replace_chat_messages(
                    "專案群",
                    [{"index": 7, "msg_type": "file", "content": "[檔案] spec.pdf (1.1M)", "sender": "Alice"}],
                )
                adapter = MockAdapter()
                adapter.switch_chat("文件传输助手")
                switch_calls: List[str] = []
                orig_switch = adapter.switch_chat

                def _spy_switch(target: str, exact: bool = False) -> bool:
                    switch_calls.append(target)
                    return orig_switch(target, exact=exact)

                adapter.switch_chat = _spy_switch  # type: ignore[method-assign]
                seen_expected: List[str] = []

                def _fake_local_extract(expected_content: str, out_dir: str, *, since_ts: Optional[float] = None):
                    seen_expected.append(expected_content)
                    return {"kind": "file", "path": "/tmp/spec.pdf", "filename": "spec.pdf", "source": "local_storage_index"}

                adapter._try_extract_from_local_index = _fake_local_extract  # type: ignore[attr-defined]
                bus = CommandBus(adapter=adapter, policy=PolicyEngine(PolicyConfig(allow_external_write=True)), shadow=shadow)

                resp = bus.execute(
                    "message.media.extract",
                    {"target": "專案群", "msg_index": 7, "allow_ui_fallback": False},
                )
                self.assertTrue(resp["ok"], resp)
                self.assertEqual(seen_expected, ["[檔案] spec.pdf (1.1M)"])
                self.assertEqual(switch_calls, [])
                self.assertEqual(adapter.get_current_chat(), "文件传输助手")
            finally:
                shadow.close()

    def test_webhook_image_file_upload_and_mentions_zero_ui(self) -> None:
        import base64
        import hashlib
        import json
        from http.server import BaseHTTPRequestHandler, HTTPServer

        received: List[Tuple[str, bytes, str]] = []

        class _MockWeComRobot(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(n)
                ct = self.headers.get("Content-Type", "")
                received.append((self.path, body, ct))
                if "/webhook/upload_media" in self.path:
                    resp = json.dumps({"errcode": 0, "errmsg": "ok", "type": "file", "media_id": "MEDIA_TEST_999"}).encode()
                else:
                    resp = json.dumps({"errcode": 0, "errmsg": "ok"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        srv = HTTPServer(("127.0.0.1", 0), _MockWeComRobot)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                img = Path(tmp) / "chart.png"
                img_bytes = b"\x89PNG\r\n\x1a\n" + b"\xAB" * 64
                img.write_bytes(img_bytes)
                doc = Path(tmp) / "report.pdf"
                doc_bytes = b"%PDF-1.4\nhello report"
                doc.write_bytes(doc_bytes)

                wh_url = f"http://127.0.0.1:{port}/cgi-bin/webhook/send?key=TESTKEY"
                bus = CommandBus(
                    adapter=MockAdapter(),
                    policy=PolicyEngine(PolicyConfig(allow_external_write=True)),
                )

                # 1. Image webhook (dry_run + live base64/md5 verification)
                r_img_dry = bus.execute("notify.webhook.send", {"webhook_url": wh_url, "image_path": str(img), "dry_run": True})
                self.assertTrue(r_img_dry["ok"], r_img_dry)
                self.assertEqual(r_img_dry["data"]["md5"], hashlib.md5(img_bytes).hexdigest())
                self.assertEqual(len(received), 0)

                r_img = bus.execute("notify.webhook.send", {"webhook_url": wh_url, "image_path": str(img)})
                self.assertTrue(r_img["ok"], r_img)
                img_payload = json.loads(received[-1][1].decode("utf-8"))
                self.assertEqual(img_payload["msgtype"], "image")
                self.assertEqual(img_payload["image"]["md5"], hashlib.md5(img_bytes).hexdigest())
                self.assertEqual(base64.b64decode(img_payload["image"]["base64"]), img_bytes)

                # 2. File webhook (dry_run + live 2-step upload_media -> send file)
                r_file_dry = bus.execute("notify.webhook.send", {"webhook_url": wh_url, "file_path": str(doc), "dry_run": True})
                self.assertTrue(r_file_dry["ok"], r_file_dry)
                self.assertIn("/webhook/upload_media", r_file_dry["data"]["upload_endpoint"])

                r_file = bus.execute("notify.webhook.send", {"webhook_url": wh_url, "file_path": str(doc)})
                self.assertTrue(r_file["ok"], r_file)
                self.assertEqual(r_file["data"]["media_id"], "MEDIA_TEST_999")
                up_path, up_body, up_ct = received[-2]
                self.assertIn("/cgi-bin/webhook/upload_media", up_path)
                self.assertIn("type=file", up_path)
                self.assertIn("key=TESTKEY", up_path)
                self.assertIn("multipart/form-data", up_ct)
                self.assertIn(doc_bytes, up_body)
                send_file_payload = json.loads(received[-1][1].decode("utf-8"))
                self.assertEqual(send_file_payload, {"msgtype": "file", "file": {"media_id": "MEDIA_TEST_999"}})

                # 3. Text @mention webhook (mentioned_list + mentioned_mobile_list)
                r_at = bus.execute(
                    "notify.webhook.send",
                    {
                        "webhook_url": wh_url,
                        "content": "請查收報告",
                        "mentioned_list": ["@all"],
                        "mentioned_mobile_list": ["13800138000"],
                    },
                )
                self.assertTrue(r_at["ok"], r_at)
                at_payload = json.loads(received[-1][1].decode("utf-8"))
                self.assertEqual(at_payload["msgtype"], "text")
                self.assertEqual(at_payload["text"]["mentioned_list"], ["@all"])
                self.assertEqual(at_payload["text"]["mentioned_mobile_list"], ["13800138000"])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
