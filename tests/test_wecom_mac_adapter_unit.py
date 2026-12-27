"""Unit tests directly exercising REAL WeComMacAdapter logic via an in-memory Fake-AX tree."""

from __future__ import annotations

import unittest
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from wecom_agent.adapters.wecom_mac import ax as real_ax
from wecom_agent.adapters.wecom_mac.adapter import WeComMacAdapter
from wecom_agent.core.models import IMAdapterError


@dataclass
class FakeAXNode:
    role: str
    value: Any = ""
    title: str = ""
    description: str = ""
    pos: Optional[Tuple[float, float]] = None
    size: Optional[Tuple[float, float]] = None
    children: List["FakeAXNode"] = field(default_factory=list)
    rows: List["FakeAXNode"] = field(default_factory=list)
    selected_rows: List["FakeAXNode"] = field(default_factory=list)
    parent: Optional["FakeAXNode"] = None


class FakeAXBackend:
    """Minimal deterministic AX backend so WeComMacAdapter runs 100% in-memory in unit tests."""

    KEYCODE_RETURN = real_ax.KEYCODE_RETURN
    KEYCODE_V = real_ax.KEYCODE_V
    FLAG_COMMAND = real_ax.FLAG_COMMAND

    def __init__(self) -> None:
        self.typed_calls: List[Tuple[int, str]] = []
        self.key_calls: List[Tuple[int, int, int]] = []
        self.menu_calls: List[Tuple[float, float, List[str]]] = []
        self.active_chat: str = "KE.S"

    def get_children(self, node: FakeAXNode) -> List[FakeAXNode]:
        return list(node.children)

    def get_rows(self, node: FakeAXNode) -> List[FakeAXNode]:
        return list(node.rows)

    def get_point(self, node: FakeAXNode) -> Optional[Tuple[float, float]]:
        return node.pos

    def get_size(self, node: FakeAXNode) -> Optional[Tuple[float, float]]:
        return node.size

    def get_str(self, node: FakeAXNode, attr: str) -> Optional[str]:
        if attr == "AXRole":
            return node.role
        if attr == "AXValue":
            return str(node.value) if node.value is not None else ""
        if attr == "AXTitle":
            return node.title
        if attr == "AXDescription":
            return node.description
        return None

    def get_multi_attrs(self, node: FakeAXNode, attrs: Tuple[str, ...]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for a in attrs:
            if a == "AXRole":
                out[a] = node.role
            elif a == "AXValue":
                out[a] = node.value
            elif a == "AXTitle":
                out[a] = node.title
            elif a == "AXDescription":
                out[a] = node.description
            elif a == "AXPosition":
                out[a] = node.pos
            elif a == "AXSize":
                out[a] = node.size
        return out

    def get_array(self, node: FakeAXNode, attr: str) -> List[FakeAXNode]:
        if attr == "AXSelectedRows":
            return list(node.selected_rows)
        return []

    def get_attr_raw(self, node: FakeAXNode, attr: str) -> Tuple[int, Any]:
        return (-1, None)

    def set_bool(self, node: FakeAXNode, attr: str, val: bool) -> int:
        return 0

    def set_str(self, node: FakeAXNode, attr: str, val: str) -> int:
        if attr == "AXValue":
            node.value = val
        return 0

    def set_float(self, node: FakeAXNode, attr: str, val: float) -> int:
        return 0

    def get_float(self, node: FakeAXNode, attr: str) -> Optional[float]:
        return 1.0

    def type_unicode_to_pid(self, pid: int, text: str) -> None:
        self.typed_calls.append((pid, text))

    def send_key_to_pid(self, pid: int, keycode: int, flags: int = 0) -> None:
        self.key_calls.append((pid, keycode, flags))

    def click_context_menu_at(self, app: Any, x: float, y: float, keywords: List[str], pid: int = 0) -> Optional[str]:
        self.menu_calls.append((x, y, list(keywords)))
        return keywords[0] if keywords else "ok"


def _make_row(children: List[FakeAXNode], y: float = 400.0, h: float = 64.0) -> FakeAXNode:
    cell = FakeAXNode(role="AXCell", pos=(1360.0, y), size=(1200.0, h), children=children)
    return FakeAXNode(role="AXRow", pos=(1360.0, y), size=(1200.0, h), children=[cell])


def _make_adapter(fake_ax: FakeAXBackend, msg_rows: List[FakeAXNode], *, chat_title: str = "KE.S", is_group: bool = False) -> tuple[WeComMacAdapter, FakeAXNode]:
    ad = WeComMacAdapter.__new__(WeComMacAdapter)
    ad.pid = 9999
    ad._app = 1
    ad._ui_lock = __import__("threading").RLock()
    ad._fg_counter_lock = __import__("threading").Lock()
    ad._fg_waiting = 0
    ad._panes_cache = None
    ad._panes_cache_ts = 0.0
    ad._panes_cache_ttl = 4.0

    window = FakeAXNode(role="AXWindow", pos=(1360.0, 200.0), size=(1200.0, 800.0))
    msg_table = FakeAXNode(role="AXTable", pos=(1360.0, 220.0), size=(1200.0, 780.0), rows=msg_rows)
    title_field = FakeAXNode(role="AXTextField", value=chat_title)
    input_area = FakeAXNode(role="AXTextArea", value="", pos=(1380.0, 960.0), size=(1100.0, 60.0))
    panes: Dict[str, Any] = {
        "window": window,
        "msg_table": msg_table,
        "chat_title_field": title_field,
        "input_area": input_area,
    }
    if is_group:
        panes["member_table"] = FakeAXNode(role="AXTable")

    ad._locate_panes = lambda force_refresh=False: panes  # type: ignore[method-assign]
    ad._table_viewport_y = lambda table, win: (220.0, 1000.0)  # type: ignore[method-assign]
    ad.activate_window = lambda: True  # type: ignore[method-assign]
    return ad, input_area


class TestWeComMacAdapterRealLogic(unittest.TestCase):
    def test_1on1_offscreen_recycled_avatar_x_and_file_download_button(self) -> None:
        """Exact reproduction of KE.S bug: offscreen recycled avatar_x=2514 MUST NOT flip other->self."""
        fake_ax = FakeAXBackend()
        rows = [
            # [0] Offscreen SELF text with recycled LEFT avatar_x=1380, but has 15x15 read-receipt -> SELF!
            _make_row(
                [
                    FakeAXNode("AXImage", pos=(1380.0, -200.0), size=(30.0, 30.0)),
                    FakeAXNode("AXButton", title="", pos=(1540.0, -190.0), size=(15.0, 15.0)),
                    FakeAXNode("AXTextArea", value="好", pos=(1420.0, -195.0), size=(40.0, 24.0)),
                ],
                y=-210.0,
            ),
            # [1] Offscreen OTHER text ('ok') with recycled RIGHT avatar_x=2514, NO 15x15 button -> OTHER!
            _make_row(
                [
                    FakeAXNode("AXImage", pos=(2514.0, -120.0), size=(30.0, 30.0)),
                    FakeAXNode("AXTextArea", value="ok", pos=(1420.0, -115.0), size=(40.0, 24.0)),
                ],
                y=-130.0,
            ),
            # [2] Offscreen OTHER file card (.mov) with 18x18 green download button -> OTHER (NOT self!)
            _make_row(
                [
                    FakeAXNode("AXImage", pos=(2514.0, -50.0), size=(30.0, 30.0)),
                    FakeAXNode("AXButton", title="", pos=(1690.0, -40.0), size=(18.0, 18.0)),
                    FakeAXNode("AXStaticText", value="9.24 1：12.mov"),
                    FakeAXNode("AXStaticText", value="89.9M"),
                ],
                y=-60.0,
            ),
            # [3] On-screen OTHER text -> exact avatar_x < mid_x -> OTHER
            _make_row(
                [
                    FakeAXNode("AXImage", pos=(1380.0, 500.0), size=(30.0, 30.0)),
                    FakeAXNode("AXTextArea", value="收到", pos=(1420.0, 505.0), size=(50.0, 24.0)),
                ],
                y=490.0,
            ),
            # [4] On-screen SELF text -> exact avatar_x > mid_x + 15x15 -> SELF
            _make_row(
                [
                    FakeAXNode("AXImage", pos=(2514.0, 620.0), size=(30.0, 30.0)),
                    FakeAXNode("AXButton", title="", pos=(2440.0, 630.0), size=(15.0, 15.0)),
                    FakeAXNode("AXTextArea", value="👍", pos=(2460.0, 625.0), size=(35.0, 24.0)),
                ],
                y=610.0,
            ),
        ]
        ad, _ = _make_adapter(fake_ax, rows, chat_title="KE.S", is_group=False)
        with mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax):
            msgs = ad.get_messages(limit=0)

        self.assertEqual(len(msgs), 5)
        self.assertTrue(msgs[0].is_self)      # '好'
        self.assertFalse(msgs[1].is_self)     # 'ok' (recycled av_x=2514 ignored!)
        self.assertFalse(msgs[2].is_self)     # '.mov' file card (18x18 download != 15x15 receipt!)
        self.assertEqual(msgs[2].msg_type, "file")
        self.assertFalse(msgs[3].is_self)     # '收到'
        self.assertTrue(msgs[4].is_self)      # '👍'

    def test_group_unmaterialized_2x2_sender_btn_and_self_chat(self) -> None:
        fake_ax = FakeAXBackend()
        group_rows = [
            # Unmaterialized (2x2) sender button for NACHO.L even with recycled av_x=2514 -> OTHER + sender='NACHO.L'
            _make_row(
                [
                    FakeAXNode("AXImage", pos=(2514.0, -400.0), size=(30.0, 30.0)),
                    FakeAXNode("AXButton", title="NACHO.L", pos=(1364.0, -400.0), size=(2.0, 2.0)),
                    FakeAXNode("AXTextArea", value="不是，功能发布后创建的"),
                ],
                y=-410.0,
            ),
            # Offscreen SELF in group with recycled LEFT av_x=1380 and (20, 16) group receipt -> SELF
            _make_row(
                [
                    FakeAXNode("AXImage", pos=(1380.0, -200.0), size=(30.0, 30.0)),
                    FakeAXNode("AXButton", title="", pos=(2200.0, -190.0), size=(20.0, 16.0)),
                    FakeAXNode("AXTextArea", value="approved"),
                ],
                y=-210.0,
            ),
        ]
        ad_g, _ = _make_adapter(fake_ax, group_rows, chat_title="SOLAR Group", is_group=True)
        with mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax):
            gmsgs = ad_g.get_messages(limit=0)
        self.assertFalse(gmsgs[0].is_self)
        self.assertEqual(gmsgs[0].sender, "NACHO.L")
        self.assertTrue(gmsgs[1].is_self)
        self.assertEqual(gmsgs[1].sender, "")

        # Self-chat (e.g. MARS.PENG): visible rows on right, NO 15x15 receipt -> ALL non-system rows SELF
        self_rows = [
            _make_row(
                [
                    FakeAXNode("AXImage", pos=(1380.0, -300.0), size=(30.0, 30.0)),  # recycled left offscreen
                    FakeAXNode("AXTextArea", value="old note"),
                ],
                y=-310.0,
            ),
            _make_row(
                [
                    FakeAXNode("AXImage", pos=(2514.0, 500.0), size=(30.0, 30.0)),
                    FakeAXNode("AXTextArea", value="recent note"),
                ],
                y=490.0,
            ),
        ]
        ad_s, _ = _make_adapter(fake_ax, self_rows, chat_title="MARS.PENG", is_group=False)
        with mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax):
            smsgs = ad_s.get_messages(limit=0)
        self.assertTrue(all(m.is_self is True for m in smsgs))

    def test_quote_reply_native_at_path_calls_type_unicode_to_pid(self) -> None:
        """Regression test for AttributeError: ax.type_unicode_text (must call type_unicode_to_pid)."""
        fake_ax = FakeAXBackend()
        rows = [
            _make_row(
                [
                    FakeAXNode("AXImage", pos=(1380.0, 500.0), size=(30.0, 30.0)),
                    FakeAXNode("AXTextArea", value="請看一下 PR", pos=(1420.0, 505.0), size=(120.0, 24.0)),
                ],
                y=490.0,
            )
        ]
        ad, input_area = _make_adapter(fake_ax, rows, chat_title="KE.S", is_group=False)
        # Simulate WeCom auto-inserting "@KE.S " into composer after clicking Quote
        input_area.value = "@KE.S "
        ad._ensure_msg_row_visible = lambda idx: (rows[idx], 1960.0)  # type: ignore[method-assign]
        ad._find_row_bubble_point = lambda row, mid_x: (1460.0, 515.0)  # type: ignore[method-assign]
        ad._commit_send = lambda inp, expected_clear_text="": None  # type: ignore[method-assign]

        with mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax):
            res = ad.quote_reply(msg_index=0, content="@KE.S 好的馬上處理", expected_content="請看一下 PR")

        self.assertTrue(res.ok)
        self.assertEqual(res.target, "KE.S")
        self.assertEqual(fake_ax.typed_calls, [(9999, "好的馬上處理")])

    def test_exact_target_mismatch_aborts_send_and_expected_content_relocates_row(self) -> None:
        fake_ax = FakeAXBackend()
        rows = [
            _make_row([FakeAXNode("AXTextArea", value="msg A")]),
            _make_row([FakeAXNode("AXTextArea", value="msg B")]),
            _make_row([FakeAXNode("AXTextArea", value="target quote text")]),
        ]
        # Window actually opened "張三-客戶群" instead of "張三"!
        ad, input_area = _make_adapter(fake_ax, rows, chat_title="張三-客戶群", is_group=True)
        ad.switch_chat = lambda target, exact=False, row_index=None: True  # type: ignore[method-assign]

        with mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax):
            with self.assertRaises(IMAdapterError) as ctx:
                ad.send_message(content="機密資料", target="張三")
            self.assertEqual(ctx.exception.code, "TARGET_MISMATCH")
            # Input box must remain untouched!
            self.assertEqual(input_area.value, "")

            # Optimistic row verification: requested index=0, actually shifted to index=2 -> relocates cleanly!
            relocated = ad._resolve_verified_msg_index(0, "target quote text")
            self.assertEqual(relocated, 2)

            # Non-existent expected_content -> STALE_MESSAGE_INDEX abort!
            with self.assertRaises(IMAdapterError) as ctx_stale:
                ad._resolve_verified_msg_index(0, "completely different message")
            self.assertEqual(ctx_stale.exception.code, "STALE_MESSAGE_INDEX")

    def test_quoted_file_message_preserves_reply_text_and_ppt_card(self) -> None:
        """Regression test: quoting a .pptx file must preserve reply text (@BANS.C OK) and embed the file card in quote."""
        fake_ax = FakeAXBackend()
        rows = [
            # Row 0: Standalone .pptx file card
            _make_row(
                [
                    FakeAXNode("AXImage", pos=(1380.0, 300.0), size=(30.0, 30.0)),
                    FakeAXNode("AXButton", title="BANS.C", pos=(1420.0, 295.0), size=(60.0, 16.0)),
                    FakeAXNode("AXImage", description="file_ppt", pos=(1580.0, 320.0), size=(36.0, 36.0)),
                    FakeAXNode("AXStaticText", value="Uranus组项目周汇报 - 1203.pptx"),
                    FakeAXNode("AXStaticText", value="27K"),
                ],
                y=290.0,
            ),
            # Row 1: KE.S quotes BANS.C's .pptx file and replies "@BANS.C OK"
            _make_row(
                [
                    FakeAXNode("AXImage", pos=(1380.0, 460.0), size=(30.0, 30.0)),
                    FakeAXNode("AXButton", title="KE.S", pos=(1420.0, 455.0), size=(50.0, 16.0)),
                    FakeAXNode("AXImage", description="file_ppt", pos=(1580.0, 480.0), size=(32.0, 32.0)),
                    FakeAXNode("AXStaticText", value="BANS.C:"),
                    FakeAXNode("AXStaticText", value="Uranus组项目周汇报 - 1203.pptx"),
                    FakeAXNode("AXStaticText", value="27K"),
                    FakeAXNode("AXTextArea", value="@BANS.C OK", pos=(1420.0, 540.0), size=(110.0, 22.0)),
                ],
                y=450.0,
            ),
        ]
        ad, _ = _make_adapter(fake_ax, rows, chat_title="NB SOLAR YESMEAL LINE", is_group=True)
        with mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax):
            msgs = ad.get_messages(limit=0)
        self.assertEqual(len(msgs), 2)
        # Standalone PPT file card
        self.assertEqual(msgs[0].msg_type, "file")
        self.assertEqual(msgs[0].card["file_type"], "ppt")
        self.assertEqual(msgs[0].card["title"], "Uranus组项目周汇报 - 1203.pptx")
        self.assertEqual(msgs[0].card["subtitle"], "27K")
        # Quoted PPT file + reply text
        self.assertEqual(msgs[1].msg_type, "text")
        self.assertEqual(msgs[1].sender, "KE.S")
        self.assertEqual(msgs[1].content, "@BANS.C OK")
        self.assertIsNotNone(msgs[1].quote)
        self.assertEqual(msgs[1].quote["author"], "BANS.C:")
        self.assertEqual(msgs[1].quote["card"]["kind"], "file")
        self.assertEqual(msgs[1].quote["card"]["title"], "Uranus组项目周汇报 - 1203.pptx")
        self.assertEqual(msgs[1].quote["card"]["subtitle"], "27K")
        self.assertEqual(msgs[1].quote["card"]["file_type"], "ppt")

    def test_same_minute_burst_videos_parse_duration_below_play_icon_and_refuse_blind_guess(self) -> None:
        """Exact reproduction of live MARS.PENG burst: 2nd video has no time divider, only '00:03' below play icon."""
        fake_ax = FakeAXBackend()
        rows = [
            # Row 0: First video with time divider '21:12' ABOVE play icon and duration '00:03' BELOW play icon
            _make_row(
                [
                    FakeAXNode("AXImage", pos=(2458.5, 503.0), size=(30.0, 30.0)),
                    FakeAXNode("AXStaticText", value="21:12", pos=(1890.5, 471.0), size=(31.5, 18.0)),
                    FakeAXNode("AXImage", description="wwsecurity play action play 40", pos=(2268.5, 603.0), size=(42.0, 42.0)),
                    FakeAXNode("AXStaticText", value="00:03", pos=(2404.5, 719.0), size=(36.0, 18.0)),
                ],
                y=464.0,
            ),
            # Row 1: Same-minute 2nd burst video — NO time divider, only '00:03' duration badge BELOW play icon!
            _make_row(
                [
                    FakeAXNode("AXImage", pos=(2458.5, 759.0), size=(30.0, 30.0)),
                    FakeAXNode("AXImage", description="wwsecurity play action play 40", pos=(2268.5, 859.0), size=(42.0, 42.0)),
                    FakeAXNode("AXStaticText", value="00:03", pos=(2404.5, 975.0), size=(36.0, 18.0)),
                ],
                y=752.0,
            ),
        ]
        ad, _ = _make_adapter(fake_ax, rows, chat_title="MARS.PENG(5M-IS-AI SaaS)", is_group=False)
        with mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax):
            msgs = ad.get_messages(limit=0)
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0].msg_type, "video")
        self.assertEqual(msgs[0].time, "21:12")
        self.assertEqual(msgs[0].content, "[影片 00:03]")
        # Critical regression assertion: Row 1 must put '00:03' in duration (NOT in time!)
        self.assertEqual(msgs[1].msg_type, "video")
        self.assertEqual(msgs[1].time, "")
        self.assertEqual(msgs[1].content, "[影片 00:03]")

        # Safety regression: `_try_extract_from_local_index` must NEVER blindly grab an unrelated video
        # when BOTH duration is missing ("[影片]") AND since_ts is None!
        mock_idx = mock.MagicMock()
        mock_idx.resolve_recent_video.return_value = {"path": "/tmp/unrelated_90s.mov", "kind": "video"}
        ad._local_index = mock_idx
        self.assertIsNone(ad._try_extract_from_local_index("[影片 ]", "/tmp/out", since_ts=None))
        mock_idx.resolve_recent_video.assert_not_called()

    def test_offscreen_long_video_duration_not_hijacked_as_timestamp(self) -> None:
        """Offscreen >=10:00 video rows without time dividers must put '10:21' / '25:10' in duration, NOT time."""
        from wecom_agent.core.timeparse import is_timestamp_text, parse_wecom_timestamp

        self.assertFalse(is_timestamp_text("25:10"))
        self.assertIsNone(parse_wecom_timestamp("25:10"))

        fake_ax = FakeAXBackend()
        rows = [
            # Row 0: Previous Thursday video with explicit timestamp banner
            _make_row(
                [
                    FakeAXNode("AXImage", pos=(1380.0, -500.0), size=(30.0, 30.0)),
                    FakeAXNode("AXButton", title="Alice", pos=(1420.0, -500.0), size=(50.0, 16.0)),
                    FakeAXNode("AXStaticText", value="星期四 3:50", pos=(0.0, 0.0), size=(0.0, 0.0)),
                    FakeAXNode("AXImage", description="wwsecurity play action play 40", pos=(0.0, 0.0), size=(0.0, 0.0)),
                    FakeAXNode("AXStaticText", value="02:49", pos=(0.0, 0.0), size=(0.0, 0.0)),
                ],
                y=-510.0,
            ),
            # Row 1: Offscreen 10:21 video with NO time divider and unlaid-out (0,0) coordinates!
            _make_row(
                [
                    FakeAXNode("AXImage", pos=(1380.0, -300.0), size=(30.0, 30.0)),
                    FakeAXNode("AXButton", title="Alice", pos=(1420.0, -300.0), size=(50.0, 16.0)),
                    FakeAXNode("AXImage", description="wwsecurity play action play 40", pos=(0.0, 0.0), size=(0.0, 0.0)),
                    FakeAXNode("AXStaticText", value="10:21", pos=(0.0, 0.0), size=(0.0, 0.0)),
                ],
                y=-310.0,
            ),
            # Row 2: Offscreen 25:10 video with NO time divider
            _make_row(
                [
                    FakeAXNode("AXImage", pos=(1380.0, -100.0), size=(30.0, 30.0)),
                    FakeAXNode("AXButton", title="Alice", pos=(1420.0, -100.0), size=(50.0, 16.0)),
                    FakeAXNode("AXImage", description="wwsecurity play action play 40", pos=(0.0, 0.0), size=(0.0, 0.0)),
                    FakeAXNode("AXStaticText", value="25:10", pos=(0.0, 0.0), size=(0.0, 0.0)),
                ],
                y=-110.0,
            ),
        ]
        ad, _ = _make_adapter(fake_ax, rows, chat_title="管理測試群", is_group=True)
        with mock.patch("wecom_agent.adapters.wecom_mac.adapter.ax", fake_ax):
            msgs = ad.get_messages(limit=0)
        self.assertEqual(len(msgs), 3)
        self.assertEqual(msgs[0].time, "星期四 3:50")
        self.assertEqual(msgs[0].content, "[影片 02:49]")
        self.assertEqual(msgs[1].time, "")
        self.assertEqual(msgs[1].content, "[影片 10:21]")
        self.assertEqual(msgs[2].time, "")
        self.assertEqual(msgs[2].content, "[影片 25:10]")


if __name__ == "__main__":
    unittest.main()
