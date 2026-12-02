"""Pattern 2 Rigorous Tests: All 14 Harnesses Idempotency/Rollback & Real Subprocess MCP + Daemon Proxy."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from wecom_agent import (
    WeComAgent,
    get_harness_registry,
    run_doctor,
    setup_harnesses,
    uninstall_harnesses,
)
from wecom_agent.transports import create_http_server

REPO_ROOT = Path(__file__).resolve().parent.parent


def _repo_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing}" if existing else str(REPO_ROOT)
    return env


def _mcp_rpc(proc: subprocess.Popen, payload: dict) -> dict:
    assert proc.stdin and proc.stdout
    proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, "MCP server closed stdout unexpectedly"
    return json.loads(line)


class TestPattern2HarnessesAndMCP(unittest.TestCase):
    def test_all_14_harnesses_idempotent_setup_backup_doctor_uninstall(self) -> None:
        all_clients = list(get_harness_registry().keys())
        self.assertEqual(len(all_clients), 14)

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            reg = get_harness_registry(home_override=home)

            # Seed pre-existing unrelated settings in every single harness config
            for cid, spec in reg.items():
                spec.mcp_config.parent.mkdir(parents=True, exist_ok=True)
                if spec.config_format == "toml_codex":
                    spec.mcp_config.write_text('model = "gpt-5"\n[mcp_servers.existing]\ncommand = "echo"\n', encoding="utf-8")
                elif spec.config_format == "yaml_dsh_cordis":
                    spec.mcp_config.write_text("- insert:\n  - id: existing\n    name: '@deepseek-ai/dsh-mcp-client'\n", encoding="utf-8")
                elif spec.config_format == "json_opencode":
                    spec.mcp_config.write_text(json.dumps({"mcp": {"existing": {"type": "local", "command": ["echo"]}}}), encoding="utf-8")
                elif spec.config_format == "json_vscode_servers":
                    spec.mcp_config.write_text(json.dumps({"servers": {"existing": {"type": "stdio", "command": "echo"}}}), encoding="utf-8")
                elif spec.config_format == "json_zed":
                    spec.mcp_config.write_text(json.dumps({"context_servers": {"existing": {"command": {"path": "echo", "args": [], "env": {}}}}}), encoding="utf-8")
                else:
                    spec.mcp_config.write_text(json.dumps({"mcpServers": {"existing": {"command": "echo"}}}), encoding="utf-8")

            # Run setup TWICE to prove strict idempotency (no duplicate blocks/keys)
            setup_harnesses(all_clients, dry_run=False, home_override=home)
            setup_harnesses(all_clients, dry_run=False, home_override=home)

            # Codex TOML & DeepSeek Harness Cordis YAML must contain exactly ONE block and preserve existing config
            codex_text = reg["codex"].mcp_config.read_text(encoding="utf-8")
            self.assertEqual(codex_text.count("[mcp_servers.wecom-agent]"), 1)
            self.assertIn("[mcp_servers.existing]", codex_text)

            dsh_text = reg["deepseek_harness"].mcp_config.read_text(encoding="utf-8")
            self.assertEqual(dsh_text.count("id: mcp-wecom-agent"), 1)
            self.assertIn("id: existing", dsh_text)
            self.assertIn("@deepseek-ai/dsh-mcp-client", dsh_text)
            self.assertTrue((reg["deepseek_harness"].skill_dir / "SKILL.md").is_file())

            # VS Code Copilot & Zed schemas must use their native top-level keys
            vsc_data = json.loads(reg["vscode_copilot"].mcp_config.read_text(encoding="utf-8"))
            self.assertIn("wecom-agent", vsc_data["servers"])
            self.assertEqual(vsc_data["servers"]["wecom-agent"]["type"], "stdio")
            zed_data = json.loads(reg["zed"].mcp_config.read_text(encoding="utf-8"))
            self.assertIn("wecom-agent", zed_data["context_servers"])
            self.assertIn("path", zed_data["context_servers"]["wecom-agent"]["command"])

            # Doctor must report ALL 14 clients aligned
            doc = run_doctor(client_filter=all_clients, daemon_url="http://127.0.0.1:1", home_override=home)
            for r in doc["registrations"]:
                self.assertEqual(r["state"], "aligned", f"Harness {r['client']} not aligned: {r}")

            # Uninstall ALL 14 cleanly and verify unrelated configs survive untouched
            un = uninstall_harnesses(all_clients, dry_run=False, home_override=home)
            self.assertEqual(len(un["clients"]), 14)
            for cid, spec in reg.items():
                raw = spec.mcp_config.read_text(encoding="utf-8")
                self.assertNotIn("wecom-agent", raw, f"wecom-agent leftover in {cid}")
                self.assertIn("existing", raw, f"Unrelated config lost in {cid}")
                if spec.skill_dir:
                    self.assertFalse(spec.skill_dir.exists())

            doc_after = run_doctor(client_filter=all_clients, daemon_url="http://127.0.0.1:1", home_override=home)
            for r in doc_after["registrations"]:
                self.assertEqual(r["state"], "missing")

    def test_real_subprocess_mcp_stdio_standalone_and_scoping(self) -> None:
        # Spawn actual `python3 -m wecom_agent.cli --adapter mock mcp --standalone --tool-families read`
        proc = subprocess.Popen(
            [sys.executable, "-m", "wecom_agent.cli", "--adapter", "mock", "mcp", "--standalone", "--tool-families", "read"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_repo_env(),
        )
        try:
            init = _mcp_rpc(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
            self.assertEqual(init["result"]["serverInfo"]["name"], "wecom-agent")

            # Notification (no response expected) + ping
            assert proc.stdin
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            proc.stdin.flush()
            pong = _mcp_rpc(proc, {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}})
            self.assertEqual(pong["id"], 2)

            # tools/list should contain ONLY read-only tools
            listed = _mcp_rpc(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
            tools = listed["result"]["tools"]
            self.assertGreaterEqual(len(tools), 8)
            self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in tools))

            # Allowed read call succeeds
            sess_res = _mcp_rpc(proc, {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "wecom_list_sessions", "arguments": {"limit": 5}}})
            self.assertFalse(sess_res["result"]["isError"])
            body = json.loads(sess_res["result"]["content"][0]["text"])
            self.assertTrue(body["ok"])
            self.assertEqual(len(body["data"]), 2)

            # Out-of-scope write call is rejected cleanly with JSON-RPC -32601
            denied = _mcp_rpc(proc, {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "wecom_send_message", "arguments": {"content": "hi"}}})
            self.assertIn("error", denied)
            self.assertEqual(denied["error"]["code"], -32601)
        finally:
            proc.terminate()
            proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    stream.close()

    def test_real_subprocess_mcp_proxying_to_shared_daemon(self) -> None:
        # Start a headless daemon holding shared state & audit log
        agent = WeComAgent(adapter="mock")
        srv = create_http_server(agent.bus, host="127.0.0.1", port=0, enable_web_ui=False)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        proc = subprocess.Popen(
            [sys.executable, "-m", "wecom_agent.cli", "--adapter", "mock", "mcp", "--daemon-url", f"http://127.0.0.1:{port}"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_repo_env(),
        )
        try:
            _mcp_rpc(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            call = _mcp_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "wecom_send_message", "arguments": {"target": "文件传输助手", "content": "via mcp proxy"}},
                },
            )
            self.assertFalse(call["result"]["isError"])

            # Verify the message landed in the daemon's shared adapter & audit log recorded source='mcp'!
            msgs = agent.messages(target="文件传输助手")["data"]["messages"]
            self.assertEqual(msgs[-1]["content"], "via mcp proxy")
            sources = [a["source"] for a in agent.bus.audit_log(10)]
            self.assertIn("mcp", sources)
        finally:
            proc.terminate()
            proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    stream.close()
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
