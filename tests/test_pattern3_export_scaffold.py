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
        self.assertEqual(len(actions), 48)

        ids = [a["id"] for a in actions]
        mcp_names = [a["mcp_name"] for a in actions]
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
            probe_params = {"timeout_seconds": 0.05, "poll_interval": 0.02} if aid == "message.wait_reply" else {}
            res = agent.call(aid, probe_params)
            if not res["ok"]:
                self.assertNotEqual(res["error"]["code"], "UNKNOWN_ACTION", f"Bus missing dispatch for {aid}")

    def test_all_5_framework_exporters_structural_contracts(self) -> None:
        oa = export_tools("openai")
        self.assertEqual(len(oa["tools"]), 48)
        self.assertEqual(oa["tools"][0]["type"], "function")
        self.assertIn("parameters", oa["tools"][0]["function"])

        gm = export_tools("gemini")
        self.assertEqual(len(gm["function_declarations"]), 48)
        self.assertIn("parameters", gm["function_declarations"][0])

        an = export_tools("anthropic")
        self.assertEqual(len(an["tools"]), 48)
        self.assertIn("input_schema", an["tools"][0])

        mc = export_tools("mcp")
        self.assertEqual(len(mc["tools"]), 48)
        self.assertIn("annotations", mc["tools"][0])

        oapi = export_tools("openapi")
        self.assertEqual(oapi["openapi"], "3.1.0")
        self.assertIn("/v1/execute", oapi["paths"])
        self.assertEqual(len(oapi["x-actions"]), 48)

        # Tool-family filtering reduces exact count
        oa_read = export_tools("openai", tool_families=["read"])
        self.assertLess(len(oa_read["tools"]), 48)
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

            # 4. Custom bot: verify valid Python AST
            init_plugin("custom_bot", str(root / "my-bot"))
            bot_src = (root / "my-bot" / "bot.py").read_text(encoding="utf-8")
            ast.parse(bot_src)
            self.assertIn("WeComAgent", bot_src)

            # 5. Custom adapter: actually EXECUTE it as a subprocess (works even without `pip install -e .`)!
            init_plugin("custom_adapter", str(root / "my-adapter"))
            out = subprocess.check_output(
                [sys.executable, str(root / "my-adapter" / "my_adapter.py")],
                text=True,
                timeout=10,
                env=_repo_env(),
            )
            self.assertIn("MyCustomIMAdapter", out)


if __name__ == "__main__":
    unittest.main()
