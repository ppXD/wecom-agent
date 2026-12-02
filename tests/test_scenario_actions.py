"""Tests for real-world Agent scenario actions: list_since, unread_digest, transcribe_voices, wait_reply & timeparse."""

from __future__ import annotations

import threading
import time
import unittest
from datetime import datetime

from wecom_agent import ChatMessage, WeComAgent
from wecom_agent.core.timeparse import is_timestamp_text, parse_wecom_timestamp


class TestScenarioActions(unittest.TestCase):
    def test_wecom_timestamp_parser(self) -> None:
        now = datetime(2026, 12, 2, 10, 0)  # Wednesday
        self.assertTrue(is_timestamp_text("昨天 3:03"))
        self.assertTrue(is_timestamp_text("星期一 14:29"))
        self.assertTrue(is_timestamp_text("11月25日 14:02"))
        self.assertTrue(is_timestamp_text("2025年6月24日 10:03"))
        self.assertFalse(is_timestamp_text("Alice"))
        self.assertFalse(is_timestamp_text("MARS.PENG"))

        self.assertEqual(parse_wecom_timestamp("昨天 3:03", now=now), datetime(2026, 12, 1, 3, 3))
        self.assertEqual(parse_wecom_timestamp("星期一 14:29", now=now), datetime(2026, 11, 30, 14, 29))
        self.assertEqual(parse_wecom_timestamp("11月25日 14:02", now=now), datetime(2026, 11, 25, 14, 2))
        self.assertEqual(parse_wecom_timestamp("2025年6月24日 10:03", now=now), datetime(2025, 6, 24, 10, 3))

    def test_messages_since_date_cutoff_and_restore_chat(self) -> None:
        agent = WeComAgent(adapter="mock")
        # Inject old and recent messages into mock chat
        agent.adapter._messages["研發測試群"] = [
            ChatMessage(index=0, msg_type="text", content="去年的舊訊息", time="2025年1月1日 10:00", is_self=False),
            ChatMessage(index=1, msg_type="text", content="昨天的重點討論", time="昨天 15:00", is_self=False),
            ChatMessage(index=2, msg_type="text", content="今天的補充", time="今天 09:30", is_self=True),
        ]
        self.assertEqual(agent.adapter.get_current_chat(), "文件传输助手")

        res = agent.messages_since(target="研發測試群", days=7, restore_chat=True)
        self.assertTrue(res["ok"])
        data = res["data"]
        self.assertTrue(data["reached_cutoff"])
        contents = [m["content"] for m in data["messages"]]
        self.assertNotIn("去年的舊訊息", contents)
        self.assertEqual(contents, ["昨天的重點討論", "今天的補充"])
        # Original active chat must be restored!
        self.assertEqual(agent.adapter.get_current_chat(), "文件传输助手")

    def test_unread_digest_and_restore_chat(self) -> None:
        agent = WeComAgent(adapter="mock")
        self.assertEqual(agent.adapter.get_current_chat(), "文件传输助手")
        res = agent.unread_digest(max_chats=5, messages_per_chat=5, restore_chat=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["unread_count"], 1)
        self.assertEqual(res["data"]["chats"][0]["chat"], "研發測試群")
        self.assertEqual(len(res["data"]["chats"][0]["messages"]), 3)
        self.assertEqual(agent.adapter.get_current_chat(), "文件传输助手")

    def test_transcribe_voices_batch(self) -> None:
        agent = WeComAgent(adapter="mock")
        res = agent.transcribe_voices(target="研發測試群", max_count=5)
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["count"], 1)
        self.assertEqual(res["data"]["results"][0]["msg_index"], 2)
        self.assertTrue(res["data"]["results"][0]["ok"])

    def test_wait_reply_receives_incoming_and_handles_timeout(self) -> None:
        agent = WeComAgent(adapter="mock")
        # 1. Timeout when no reply arrives
        res_timeout = agent.wait_reply(target="文件传输助手", timeout_seconds=0.3, poll_interval=0.1)
        self.assertTrue(res_timeout["ok"])
        self.assertTrue(res_timeout["data"]["timed_out"])
        self.assertEqual(res_timeout["data"]["replies"], [])

        # 2. Receives incoming message injected asynchronously by another participant
        def inject_reply() -> None:
            time.sleep(0.15)
            msgs = agent.adapter._messages["文件传输助手"]
            msgs.append(ChatMessage(index=len(msgs), msg_type="text", content="好的，已確認！", sender="Alice", is_self=False))

        t = threading.Thread(target=inject_reply, daemon=True)
        t.start()
        res_ok = agent.wait_reply(target="文件传输助手", timeout_seconds=2.0, poll_interval=0.05)
        t.join(timeout=2.0)
        self.assertTrue(res_ok["ok"])
        self.assertFalse(res_ok["data"]["timed_out"])
        self.assertEqual(res_ok["data"]["replies"][0]["content"], "好的，已確認！")


if __name__ == "__main__":
    unittest.main()
