"""Pattern 3 Rigorous Tests: Schema-to-Bus Integrity, All 5 Framework Exporters & Live Scaffold Execution."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from wecom_agent import WeComAgent, export_tools, init_plugin

REPO_ROOT = Path(__file__).resolve().parent.parent
SPEC_PATH = REPO_ROOT / "wecom_agent" / "spec" / "actions.schema.json"


def _repo_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing}" if existing else str(REPO_ROOT)
    return env


class TestPattern3ExportAndScaffold(unittest.TestCase):
    def test_schema_integrity_and_bus_coverage(self) -> None:
        raw = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
        actions = raw["actions"]
        self.assertEqual(len(actions), 53)

        ids = [a["id"] for a in actions]
        mcp_names = [a["mcp_name"] for a in actions]
        self.assertIn("message.media.extract_batch", ids)
        self.assertIn("wecom_extract_media_batch", mcp_names)
        self.assertEqual(len(ids), len(set(ids)), "Duplicate action IDs found")
        self.assertEqual(len(mcp_names), len(set(mcp_names)), "Duplicate mcp_names found")

        valid_risks = {"read", "mutate_local", "external_write", "destructive"}
        for a in actions:
            self.assertIn(a["risk"], valid_risks)
            self.assertEqual(a["input_schema"]["type"], "object")
            self.assertTrue(a["description"].strip())

        # Every single action in schema must be recognized by CommandBus (not UNKNOWN_ACTION)
        agent = WeComAgent(adapter="mock", allow_destructive=True)
        for aid in ids:
            if aid == "message.wait_reply":
                probe_params = {"timeout_seconds": 0.05, "poll_interval": 0.02}
            elif aid == "media.cache.wait":
                probe_params = {"wait_seconds": 0.02, "poll_interval": 0.02}
            elif aid == "message.media.extract_batch":
                probe_params = {"wait_seconds": 0.0, "allow_ui_fallback": False}
            else:
                probe_params = {}
            res = agent.call(aid, probe_params)
            if not res["ok"]:
                self.assertNotEqual(res["error"]["code"], "UNKNOWN_ACTION", f"Bus missing dispatch for {aid}")

    def test_all_5_framework_exporters_structural_contracts(self) -> None:
        oa = export_tools("openai")
        self.assertEqual(len(oa["tools"]), 53)
        self.assertEqual(oa["tools"][0]["type"], "function")
        self.assertIn("parameters", oa["tools"][0]["function"])

        gm = export_tools("gemini")
        self.assertEqual(len(gm["function_declarations"]), 53)
        self.assertIn("parameters", gm["function_declarations"][0])

        an = export_tools("anthropic")
        self.assertEqual(len(an["tools"]), 53)
        self.assertIn("input_schema", an["tools"][0])

        mc = export_tools("mcp")
        self.assertEqual(len(mc["tools"]), 53)
        self.assertIn("annotations", mc["tools"][0])

        oapi = export_tools("openapi")
        self.assertEqual(oapi["openapi"], "3.1.0")
        self.assertIn("/v1/execute", oapi["paths"])
        self.assertEqual(len(oapi["x-actions"]), 53)

        # Tool-family filtering reduces exact count
        oa_read = export_tools("openai", tool_families=["read"])
        self.assertLess(len(oa_read["tools"]), 53)
        self.assertGreater(len(oa_read["tools"]), 5)

    def test_scaffolded_plugins_and_code_actually_validate_and_execute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Antigravity plugin JSONs & SKILL.md
            agy = init_plugin("antigravity", str(root / "agy-plug"), name="sales-wecom")
            self.assertEqual(json.loads((root / "agy-plug" / "plugin.json").read_text())["name"], "sales-wecom")
            self.assertIn("wecom-agent", json.loads((root / "agy-plug" / "mcp_config.json").read_text())["mcpServers"])
            self.assertTrue((root / "agy-plug" / "skills" / "sales-wecom" / "SKILL.md").is_file())

            # 2. Claude Code plugin JSONs & SKILL.md
            cc = init_plugin("claude_code", str(root / "cc-plug"), name="ops-wecom")
            self.assertEqual(json.loads((root / "cc-plug" / ".claude-plugin" / "plugin.json").read_text())["name"], "ops-wecom")
            self.assertIn("wecom-agent", json.loads((root / "cc-plug" / ".mcp.json").read_text())["mcpServers"])

            # 3. Cursor plugin & rule
            cur = init_plugin("cursor", str(root / "cur-plug"), name="dev-wecom")
            self.assertIn("wecom-agent", json.loads((root / "cur-plug" / "mcp.json").read_text())["mcpServers"])
            self.assertTrue((root / "cur-plug" / ".cursor" / "rules" / "dev-wecom.mdc").is_file())

            # 4. Codex, Gemini CLI, Windsurf, OpenCode, VS Code Copilot, Zed scaffolds
            init_plugin("codex", str(root / "codex-plug"), name="codex-wecom")
            self.assertIn("[mcp_servers.wecom-agent]", (root / "codex-plug" / "config.toml").read_text(encoding="utf-8"))
            self.assertTrue((root / "codex-plug" / "skills" / "codex-wecom" / "SKILL.md").is_file())

            init_plugin("gemini_cli", str(root / "gem-plug"), name="gem-wecom")
            self.assertIn("wecom-agent", json.loads((root / "gem-plug" / "settings.json").read_text())["mcpServers"])
            self.assertTrue((root / "gem-plug" / "skills" / "gem-wecom" / "SKILL.md").is_file())

            init_plugin("windsurf", str(root / "ws-plug"), name="ws-wecom")
            self.assertIn("wecom-agent", json.loads((root / "ws-plug" / "mcp_config.json").read_text())["mcpServers"])
            self.assertTrue((root / "ws-plug" / "skills" / "ws-wecom" / "SKILL.md").is_file())

            init_plugin("opencode", str(root / "oc-plug"), name="oc-wecom")
            self.assertIn("wecom-agent", json.loads((root / "oc-plug" / "opencode.json").read_text())["mcp"])
            self.assertTrue((root / "oc-plug" / "skills" / "oc-wecom" / "SKILL.md").is_file())

            init_plugin("vscode_copilot", str(root / "vsc-plug"))
            self.assertIn("wecom-agent", json.loads((root / "vsc-plug" / ".vscode" / "mcp.json").read_text())["servers"])

            init_plugin("zed", str(root / "zed-plug"))
            self.assertIn("wecom-agent", json.loads((root / "zed-plug" / "settings.json").read_text())["context_servers"])

            init_plugin("deepseek_harness", str(root / "dsh-plug"), name="dsh-wecom")
            self.assertIn("@deepseek-ai/dsh-mcp-client", (root / "dsh-plug" / "profiles" / "web" / "cordis.patch.yml").read_text(encoding="utf-8"))
            self.assertTrue((root / "dsh-plug" / "skills" / "dsh-wecom" / "SKILL.md").is_file())

            # 5. Custom bot: verify valid Python AST
            init_plugin("custom_bot", str(root / "my-bot"))
            bot_src = (root / "my-bot" / "bot.py").read_text(encoding="utf-8")
            ast.parse(bot_src)
            self.assertIn("WeComAgent", bot_src)

            # 6. Custom adapter: actually EXECUTE it as a subprocess (works even without `pip install -e .`)!
            init_plugin("custom_adapter", str(root / "my-adapter"))
            out = subprocess.check_output(
                [sys.executable, str(root / "my-adapter" / "my_adapter.py")],
                text=True,
                timeout=10,
                env=_repo_env(),
            )
            self.assertIn("MyCustomIMAdapter", out)

    def test_repo_harnesses_dropin_packages_are_complete_and_valid(self) -> None:
        harnesses_dir = REPO_ROOT / "harnesses"
        expected_dirs = {
            "antigravity-plugin",
            "claude-code-plugin",
            "claude-desktop",
            "cursor-plugin",
            "codex",
            "gemini-cli",
            "windsurf",
            "cline-vscode",
            "opencode",
            "trae",
            "vscode-copilot",
            "roo-code",
            "zed",
            "deepseek-harness",
        }
        actual_dirs = {p.name for p in harnesses_dir.iterdir() if p.is_dir()}
        self.assertTrue(expected_dirs.issubset(actual_dirs), f"Missing harness dirs: {expected_dirs - actual_dirs}")
        self.assertTrue((harnesses_dir / "README.md").is_file())

        json_files = list(harnesses_dir.rglob("*.json"))
        self.assertGreaterEqual(len(json_files), 12)
        for jf in json_files:
            parsed = json.loads(jf.read_text(encoding="utf-8"))
            self.assertIsInstance(parsed, dict, f"{jf} must be a JSON object")

        codex_toml = (harnesses_dir / "codex" / "config.toml").read_text(encoding="utf-8")
        self.assertIn("[mcp_servers.wecom-agent]", codex_toml)

        dsh_patch = (harnesses_dir / "deepseek-harness" / "profiles" / "web" / "cordis.patch.yml").read_text(encoding="utf-8")
        self.assertIn("id: mcp-wecom-agent", dsh_patch)
        self.assertIn("@deepseek-ai/dsh-mcp-client", dsh_patch)
        self.assertTrue((harnesses_dir / "deepseek-harness" / "skills" / "wecom-agent" / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()
