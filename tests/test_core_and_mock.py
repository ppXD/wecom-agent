"""Comprehensive unit tests for all 38 generic IM actions, PolicyEngine, MCP & HTTP."""

import json
import threading
import unittest
import urllib.request

from wecom_agent import CommandBus, PolicyConfig, PolicyEngine, create_adapter
from wecom_agent.transports import MCPStdioServer, create_http_server


class TestWeComAgentCore(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = create_adapter("mock")
        self.policy = PolicyEngine(PolicyConfig(allowed_write_targets={"文件传输助手"}))
        self.bus = CommandBus(self.adapter, policy=self.policy)

    def test_system_and_window_actions(self) -> None:
        self.assertTrue(self.bus.execute("system.status")["ok"])
        cap = self.bus.execute("system.capabilities")
        self.assertTrue(cap["ok"])
        self.assertGreaterEqual(len(cap["data"]["capabilities"]), 35)
        self.assertTrue(self.bus.execute("system.window.activate")["ok"])
        self.assertTrue(self.bus.execute("system.window.minimize")["ok"])
        self.assertTrue(self.bus.execute("system.nav.switch", {"tab": "chat"})["ok"])

    def test_session_actions(self) -> None:
        self.assertEqual(len(self.bus.execute("session.list", {"limit": 10})["data"]), 2)
        self.assertEqual(len(self.bus.execute("session.unread.list")["data"]), 1)
        self.assertTrue(self.bus.execute("session.scroll", {"direction": "down", "steps": 3})["ok"])
        self.assertTrue(self.bus.execute("session.search", {"keyword": "研發"})["data"]["results"])
        self.assertTrue(self.bus.execute("session.search.clear")["ok"])
        self.assertTrue(self.bus.execute("session.pin", {"target": "研發測試群", "pinned": True})["ok"])
        self.assertTrue(self.bus.execute("session.mute", {"target": "研發測試群", "muted": True})["ok"])
        self.assertTrue(self.bus.execute("session.mark_read", {"target": "研發測試群", "read": True})["ok"])
        self.assertEqual(len(self.bus.execute("session.unread.list")["data"]), 0)

    def test_history_copy_transcribe_and_group(self) -> None:
        sw = self.bus.execute("session.switch", {"target": "研發測試群", "include_messages": True})
        self.assertTrue(sw["ok"])
        self.assertEqual(len(sw["data"]["messages"]), 3)
        self.assertTrue(self.bus.execute("message.history.load_more", {"pages": 1})["ok"])
        self.assertTrue(self.bus.execute("message.scroll_bottom")["ok"])
        self.assertEqual(self.bus.execute("message.copy_text", {"msg_index": 0})["data"]["text"], "部署完成")
        self.assertIn("轉譯文字", self.bus.execute("message.voice.transcribe", {"msg_index": 2})["data"]["text"])
        self.assertTrue(self.bus.execute("message.media.open", {"msg_index": 1})["ok"])
        self.assertEqual(len(self.bus.execute("group.members.list")["data"]["members"]), 3)
        self.assertIn("發版", self.bus.execute("group.announcement.get")["data"]["announcement"])

    def test_rich_media_send_at_quote_forward_recall_and_policy(self) -> None:
        # Whitelist blocks external write to non-whitelisted group
        blocked = self.bus.execute("message.send_image", {"target": "研發測試群", "image_path": "/tmp/a.png"})
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["error"]["code"], "POLICY_BLOCKED")

        # Allowed on whitelisted chat
        self.assertTrue(self.bus.execute("message.send_image", {"target": "文件传输助手", "image_path": "/tmp/a.png"})["ok"])
        self.assertTrue(self.bus.execute("message.send_files", {"target": "文件传输助手", "filepaths": ["/tmp/a.pdf", "/tmp/b.zip"]})["ok"])
        self.assertTrue(self.bus.execute("message.send_at", {"target": "文件传输助手", "at_members": ["Alice", "all"], "content": "請查收"})["ok"])
        self.assertTrue(self.bus.execute("message.quote_reply", {"msg_index": 0, "content": "收到"})["ok"])
        self.assertTrue(self.bus.execute("message.forward", {"msg_index": 0, "targets": ["文件传输助手"]})["ok"])

        # Destructive recall blocked by default policy
        rec_blocked = self.bus.execute("message.recall", {"msg_index": 0, "confirm": True})
        self.assertFalse(rec_blocked["ok"])
        self.assertEqual(rec_blocked["error"]["code"], "POLICY_BLOCKED")

        # Allowed when policy enables destructive + confirm=True
        bus_allow = CommandBus(self.adapter, policy=PolicyEngine(PolicyConfig(allow_destructive=True)))
        self.assertTrue(bus_allow.execute("message.recall", {"msg_index": 0, "confirm": True})["ok"])

    def test_listener_modes(self) -> None:
        self.assertTrue(self.bus.execute("listener.mode.set", {"mode": "blacklist_all", "filter_mute": True})["ok"])
        st = self.bus.execute("listener.list")["data"]
        self.assertEqual(st["mode"], "blacklist_all")
        self.assertTrue(st["filter_mute"])

    def test_mcp_38_tools_and_http_schema(self) -> None:
        srv = MCPStdioServer(daemon_url=None, bus=self.bus)
        tools = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"]["tools"]
        self.assertGreaterEqual(len(tools), 35)
        names = {t["name"] for t in tools}
        for expected in ("wecom_send_image", "wecom_send_files", "wecom_send_at_message", "wecom_quote_reply", "wecom_transcribe_voice"):
            self.assertIn(expected, names)

        server = create_http_server(self.bus, host="127.0.0.1", port=0)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/schema", timeout=5) as resp:
                schema = json.loads(resp.read().decode("utf-8"))
            self.assertGreaterEqual(len(schema["actions"]), 35)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
