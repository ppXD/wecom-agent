"""Tests for WeComAgent SDK, middleware, custom adapters, 10-harness setup/doctor/uninstall, exporters & scaffolder."""

import json
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from wecom_agent import (
    MockAdapter,
    WeComAgent,
    export_tools,
    get_harness_registry,
    init_plugin,
    register_adapter,
    run_doctor,
    setup_harnesses,
    uninstall_harnesses,
)
from wecom_agent.transports import MCPStdioServer, create_http_server


class TestSDKAndHarnesses(unittest.TestCase):
    def test_sdk_middleware_events_and_custom_adapter(self) -> None:
        class DemoAdapter(MockAdapter):
            @property
            def adapter_id(self) -> str:
                return "demo_im"

        register_adapter("demo_im", DemoAdapter)
        agent = WeComAgent(adapter="demo_im", allowed_write_targets={"文件传输助手"})

        trace = []
        received = []

        @agent.middleware
        def mw(action_id, params, next_fn):
            trace.append(action_id)
            return next_fn(action_id, params)

        @agent.on("message.received")
        def on_msg(ev):
            received.append(ev)

        agent.listen(["文件传输助手"])
        res = agent.send("hello sdk", target="文件传输助手")
        self.assertTrue(res["ok"])
        self.assertIn("message.send", trace)

        # Wait briefly for async event dispatcher thread
        for _ in range(20):
            if received:
                break
            time.sleep(0.03)
        agent.stop()
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["message"]["content"], "hello sdk")

    def test_13_harnesses_setup_doctor_and_uninstall_json_and_toml(self) -> None:
        self.assertEqual(len(get_harness_registry()), 13)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            # Pre-seed unrelated user config to verify preservation
            (home / ".gemini" / "config").mkdir(parents=True)
            (home / ".gemini" / "config" / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"other-server": {"command": "foo"}}}),
                encoding="utf-8",
            )
            (home / ".codex").mkdir(parents=True)
            (home / ".codex" / "config.toml").write_text('model = "gpt-5"\n', encoding="utf-8")

            # Dry-run first
            plan = setup_harnesses(["antigravity", "codex", "opencode", "vscode_copilot", "zed"], dry_run=True, home_override=home)
            self.assertTrue(plan["dry_run"])
            self.assertEqual(len(plan["clients"]), 5)

            # Real setup
            applied = setup_harnesses(["antigravity", "codex", "opencode", "vscode_copilot", "zed"], dry_run=False, home_override=home)
            self.assertFalse(applied["dry_run"])

            # Verify unrelated config preserved
            agy_cfg = json.loads((home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertIn("other-server", agy_cfg["mcpServers"])
            self.assertIn("wecom-agent", agy_cfg["mcpServers"])
            self.assertTrue((home / ".gemini" / "config" / "skills" / "wecom-agent" / "SKILL.md").is_file())

            codex_raw = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
            self.assertIn('model = "gpt-5"', codex_raw)
            self.assertIn("[mcp_servers.wecom-agent]", codex_raw)

            # Doctor reports aligned for all 5
            doc = run_doctor(client_filter=["antigravity", "codex", "opencode", "vscode_copilot", "zed"], daemon_url="http://127.0.0.1:1", home_override=home)
            self.assertEqual({r["state"] for r in doc["registrations"]}, {"aligned"})

            # Uninstall cleanly removes wecom-agent while keeping other-server and model
            un = uninstall_harnesses(["antigravity", "codex", "opencode", "vscode_copilot", "zed"], home_override=home)
            self.assertTrue(all(c["removed_mcp"] for c in un["clients"]))
            agy_after = json.loads((home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertIn("other-server", agy_after["mcpServers"])
            self.assertNotIn("wecom-agent", agy_after["mcpServers"])
            self.assertFalse((home / ".gemini" / "config" / "skills" / "wecom-agent").exists())
            codex_after = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
            self.assertIn('model = "gpt-5"', codex_after)
            self.assertNotIn("[mcp_servers.wecom-agent]", codex_after)

    def test_mcp_tool_family_scoping_and_exporters(self) -> None:
        agent = WeComAgent(adapter="mock")
        srv_read = MCPStdioServer(daemon_url=None, bus=agent.bus, tool_families=["read"])
        tools = srv_read.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"]["tools"]
        self.assertGreater(len(tools), 5)
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in tools))
        names = {t["name"] for t in tools}
        self.assertNotIn("wecom_send_message", names)

        for fmt in ("openai", "gemini", "anthropic", "mcp", "openapi"):
            out = export_tools(fmt=fmt, tool_families=["read"])
            self.assertTrue(out)

    def test_init_plugin_scaffolder_and_headless_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for ptype in ("antigravity", "claude_code", "cursor", "custom_bot", "custom_adapter"):
                res = init_plugin(ptype, str(Path(tmp) / ptype))
                self.assertTrue(res["created_files"])
                for f in res["created_files"]:
                    self.assertTrue(Path(f).is_file())

        agent = WeComAgent(adapter="mock")
        srv = create_http_server(agent.bus, host="127.0.0.1", port=0, enable_web_ui=False)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(body["mode"], "headless_daemon")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
