"""Unit tests for wecom-agent core (CommandBus, PolicyEngine, MockAdapter, MCP, HTTP)."""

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

    def test_status_and_capabilities(self) -> None:
        st = self.bus.execute("system.status")
        self.assertTrue(st["ok"])
        self.assertEqual(st["adapter"], "mock")
        self.assertTrue(st["data"]["connected"])

        cap = self.bus.execute("system.capabilities")
        self.assertTrue(cap["ok"])
        self.assertGreaterEqual(len(cap["data"]["capabilities"]), 10)

    def test_sessions_switch_messages_and_members(self) -> None:
        sess = self.bus.execute("session.list", {"limit": 10})
        self.assertTrue(sess["ok"])
        self.assertEqual(len(sess["data"]), 2)

        sw = self.bus.execute("session.switch", {"target": "研發測試群", "include_messages": True})
        self.assertTrue(sw["ok"])
        self.assertEqual(sw["data"]["current_chat"], "研發測試群")
        self.assertEqual(len(sw["data"]["messages"]), 2)

        mem = self.bus.execute("group.members.list")
        self.assertTrue(mem["ok"])
        self.assertEqual(len(mem["data"]["members"]), 3)

    def test_policy_whitelist_and_dry_run(self) -> None:
        # Sending to non-whitelisted chat without dry_run is blocked
        blocked = self.bus.execute("message.send", {"target": "研發測試群", "content": "hi", "dry_run": False})
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["error"]["code"], "POLICY_BLOCKED")

        # Dry-run to non-whitelisted chat is allowed
        dry = self.bus.execute("message.send", {"target": "研發測試群", "content": "hi", "dry_run": True})
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["data"]["dry_run"])

        # Real send to whitelisted chat succeeds
        sent = self.bus.execute("message.send", {"target": "文件传输助手", "content": "hello", "dry_run": False})
        self.assertTrue(sent["ok"])
        msgs = self.bus.execute("message.list", {"target": "文件传输助手"})
        self.assertEqual(msgs["data"]["messages"][-1]["content"], "hello")

    def test_draft_get_and_set(self) -> None:
        res = self.bus.execute("message.draft.set", {"content": "待確認草稿"})
        self.assertTrue(res["ok"])
        got = self.bus.execute("message.draft.get")
        self.assertEqual(got["data"]["draft"], "待確認草稿")

    def test_mcp_stdio_protocol(self) -> None:
        srv = MCPStdioServer(daemon_url=None, bus=self.bus)
        init = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "wecom-agent")

        tools = srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        names = [t["name"] for t in tools["result"]["tools"]]
        self.assertIn("wecom_list_sessions", names)
        self.assertIn("wecom_send_message", names)

        call = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "wecom_list_sessions", "arguments": {"limit": 5}},
            }
        )
        self.assertFalse(call["result"]["isError"])
        payload = json.loads(call["result"]["content"][0]["text"])
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["data"]), 2)

    def test_http_gateway_v1_execute(self) -> None:
        server = create_http_server(self.bus, host="127.0.0.1", port=0)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/execute",
                data=json.dumps({"action": "session.list", "params": {"limit": 5}}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(body["ok"])
            self.assertEqual(len(body["data"]), 2)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
