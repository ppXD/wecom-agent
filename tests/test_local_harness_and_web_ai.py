"""Unit & HTTP integration tests for Local AI Harness discovery, runner, config persistence, and Web AI endpoints."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

from wecom_agent.adapters.mock import MockAdapter
from wecom_agent.core.bus import CommandBus
from wecom_agent.core.policy import PolicyConfig, PolicyEngine
from wecom_agent.core.shadow import ShadowStore
from wecom_agent.harnesses import local_runner
from wecom_agent.transports import http_server


class TestLocalHarnessRunner(unittest.TestCase):
    def test_config_save_load_and_api_key_masking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "ai_config.json"
            saved = local_runner.save_ai_config(
                {
                    "engine": "claude_code",
                    "model": "sonnet",
                    "tone": "concise",
                    "language": "zh-Hant",
                    "custom_command": "llm -m claude",
                    "llm": {"base_url": "https://api.example.com/v1", "api_key": "sk-secret-123", "model": "gpt-4o-mini"},
                },
                config_path=cfg_path,
            )
            self.assertEqual(saved["engine"], "claude_code")
            self.assertEqual(saved["llm"]["api_key"], "sk-secret-123")
            self.assertEqual(os.stat(cfg_path).st_mode & 0o777, 0o600)

            pub = local_runner.public_ai_config(saved)
            self.assertTrue(pub["llm"]["has_api_key"])
            self.assertEqual(pub["llm"]["api_key"], "••••••••")

            # Re-saving with masked sentinel preserves the real secret key
            saved2 = local_runner.save_ai_config(
                {"engine": "codex", "llm": {"base_url": "https://api.example.com/v1", "api_key": "••••••••", "model": "o4-mini"}},
                config_path=cfg_path,
            )
            self.assertEqual(saved2["engine"], "codex")
            self.assertEqual(saved2["llm"]["api_key"], "sk-secret-123")
            self.assertEqual(saved2["llm"]["model"], "o4-mini")

    def test_claude_codex_copilot_and_custom_cli_invocations_shell_false(self) -> None:
        captured: List[Dict[str, Any]] = []

        def _fake_run(cmd, **kwargs):
            captured.append({"cmd": list(cmd), "input": kwargs.get("input"), "shell": kwargs.get("shell", False)})
            # For codex -o <file>, write clean output file too
            if "-o" in cmd:
                out_p = Path(cmd[cmd.index("-o") + 1])
                out_p.write_text("\x1b[32mCodex 總結結果\x1b[0m", encoding="utf-8")
            m = mock.MagicMock()
            m.returncode = 0
            m.stdout = "\x1b[36mHarness 輸出結果\x1b[0m\n"
            m.stderr = ""
            return m

        with (
            mock.patch.object(local_runner, "_find_binary", side_effect=lambda names: f"/usr/local/bin/{names[0]}"),
            mock.patch.object(local_runner.subprocess, "run", side_effect=_fake_run),
        ):
            # 1. Claude Code
            out_cc = local_runner.run_local_harness_cli("claude_code", "SYS", "USR", model="sonnet")
            self.assertEqual(out_cc, "Harness 輸出結果")
            self.assertFalse(captured[-1]["shell"])
            self.assertIn("--no-session-persistence", captured[-1]["cmd"])
            self.assertIn("--strict-mcp-config", captured[-1]["cmd"])
            self.assertIn("--tools", captured[-1]["cmd"])
            self.assertEqual(captured[-1]["input"], "USR")

            # 2. Codex CLI (ephemeral read-only + --ignore-user-config + -o last_msg.txt)
            out_cx = local_runner.run_local_harness_cli("codex", "SYS", "USR", model="o4-mini")
            self.assertEqual(out_cx, "Codex 總結結果")
            self.assertIn("exec", captured[-1]["cmd"])
            self.assertIn("--ignore-user-config", captured[-1]["cmd"])
            self.assertIn("--sandbox", captured[-1]["cmd"])
            self.assertIn("read-only", captured[-1]["cmd"])
            self.assertIn("SYS", captured[-1]["input"])

            # 3. GitHub Copilot CLI (-p -s --no-custom-instructions --disable-builtin-mcps)
            out_cp = local_runner.run_local_harness_cli("copilot", "SYS", "USR")
            self.assertEqual(out_cp, "Harness 輸出結果")
            self.assertIn("-s", captured[-1]["cmd"])
            self.assertIn("--no-custom-instructions", captured[-1]["cmd"])
            self.assertIn("--disable-builtin-mcps", captured[-1]["cmd"])

            # 3b. Google Antigravity CLI (agy --output-format text --disable-slash-commands -p <prompt>)
            out_ag = local_runner.run_local_harness_cli("antigravity_cli", "SYS", "USR", model="gemini-3-pro")
            self.assertEqual(out_ag, "Harness 輸出結果")
            self.assertIn("--output-format", captured[-1]["cmd"])
            self.assertIn("--disable-slash-commands", captured[-1]["cmd"])
            self.assertIn("-p", captured[-1]["cmd"])
            self.assertGreater(captured[-1]["cmd"].index("-p"), captured[-1]["cmd"].index("--output-format"))
            self.assertIn("--model", captured[-1]["cmd"])

            # 4. Custom local CLI command via shlex.split (shell=False)
            out_cu = local_runner.run_local_harness_cli("custom_cmd", "SYS", "USR", custom_command="my-agent --quiet")
            self.assertEqual(out_cu, "Harness 輸出結果")
            self.assertEqual(captured[-1]["cmd"], ["my-agent", "--quiet"])
            self.assertFalse(captured[-1]["shell"])

    def test_parse_quick_replies_handles_json_and_fenced_and_bullets(self) -> None:
        raw = '```json\n[{"label":"確認","text":"收到馬上處理"},{"label":"延後","text":"晚點回覆"}]\n```'
        parsed = local_runner.parse_quick_replies(raw)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["label"], "確認")
        self.assertEqual(parsed[0]["text"], "收到馬上處理")

        bullets = "- 收到，我馬上確認\n- 好的，下午三點同步給你"
        parsed2 = local_runner.parse_quick_replies(bullets)
        self.assertEqual(len(parsed2), 2)
        self.assertEqual(parsed2[0]["text"], "收到，我馬上確認")

    def test_execute_web_ai_all_modes_with_mocked_local_harness_and_builtin(self) -> None:
        msgs = [
            {"time": "10:00", "sender": "Alice", "is_self": False, "msg_type": "text", "content": "明天前請確認 HKPF 合同定價"},
            {"time": "10:02", "sender": "", "is_self": True, "msg_type": "text", "content": "好的我來跟進"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "ai_config.json"
            # Builtin fallback works across all modes with zero external tools
            for mode in ("summarize", "todos", "draft", "quick_replies", "polish", "unread_brief", "ask"):
                res = local_runner.execute_web_ai(
                    mode=mode,
                    chat="KE.S",
                    messages=msgs,
                    prompt="請確認",
                    engine="builtin",
                    target_message={"content": "明天前確認"},
                    unread_chats=[{"chat": "KE.S", "unread": "2", "messages": msgs}],
                    config_path=cfg_path,
                )
                self.assertEqual(res["engine"], "builtin")
                self.assertTrue(res["text"])
                if mode == "quick_replies":
                    self.assertEqual(len(res["quick_replies"]), 3)

            # Local harness execution path (mocked claude_code)
            with mock.patch.object(local_runner, "run_local_harness_cli", return_value='[{"label":"收到","text":"好的馬上處理"}]') as m_cli:
                res_qr = local_runner.execute_web_ai(
                    mode="quick_replies",
                    chat="KE.S",
                    messages=msgs,
                    engine="claude_code",
                    config_path=cfg_path,
                )
                self.assertEqual(res_qr["engine"], "claude_code")
                self.assertEqual(res_qr["kind"], "local_harness")
                self.assertEqual(res_qr["quick_replies"][0]["label"], "收到")
                m_cli.assert_called_once()

    def test_auth_error_rejection_and_auto_cascade_fallback(self) -> None:
        # 1. _check_cli_result must reject non-zero exit & unauthenticated login prompts
        proc_ok = mock.MagicMock(returncode=0, stdout="Not logged in · Please run /login", stderr="")
        with self.assertRaises(RuntimeError) as ctx_auth:
            local_runner._check_cli_result("Claude Code", proc_ok, "Not logged in · Please run /login")
        self.assertIn("未登入", str(ctx_auth.exception))

        proc_err = mock.MagicMock(returncode=1, stdout="", stderr="permission denied")
        with self.assertRaises(RuntimeError) as ctx_rc:
            local_runner._check_cli_result("Codex CLI", proc_err, "")
        self.assertIn("exit=1", str(ctx_rc.exception))

        # 2. engine="auto" automatically cascades when first installed harness fails auth
        fake_disc = {
            "harnesses": [
                {"id": "claude_code", "name": "Claude Code", "available": True, "kind": "local_harness", "priority": 10},
                {"id": "codex", "name": "Codex CLI", "available": True, "kind": "local_harness", "priority": 20},
                {"id": "builtin", "name": "內建極速摘要", "available": True, "kind": "builtin", "priority": 99},
            ],
            "installed_local_count": 2,
            "recommended": "claude_code",
            "selected": "auto",
            "resolved": "claude_code",
        }
        calls: List[str] = []

        def _fake_cli(harness_id, sys_p, usr_p, **kwargs):
            calls.append(harness_id)
            if harness_id == "claude_code":
                raise RuntimeError("Claude Code 尚未登入或授權失效")
            return "## Codex 摘要\n- 測試成功"

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "ai_config.json"
            with (
                mock.patch.object(local_runner, "discover_local_harnesses", return_value=fake_disc),
                mock.patch.object(local_runner, "run_local_harness_cli", side_effect=_fake_cli),
            ):
                res = local_runner.execute_web_ai(
                    mode="summarize",
                    chat="KE.S",
                    messages=[{"sender": "Alice", "msg_type": "text", "content": "Hello"}],
                    engine="auto",
                    config_path=cfg_path,
                )
        self.assertEqual(calls, ["claude_code", "codex"])
        self.assertEqual(res["engine"], "codex")
        self.assertEqual(res["kind"], "local_harness")
        self.assertTrue(res.get("fallback"))
        self.assertIn("Codex 摘要", res["text"])

    def test_cline_grade_openai_params_profiles_think_extraction_and_pptx_analysis(self) -> None:
        import zipfile

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "ai_config.json"
            saved = local_runner.save_ai_config(
                {
                    "engine": "openai_api",
                    "persona": "tech_review",
                    "auto_quick_replies": True,
                    "llm": {
                        "provider_preset": "openrouter",
                        "base_url": "https://openrouter.ai/api/v1",
                        "api_key": "sk-or-secret-999",
                        "model": "deepseek/deepseek-r1",
                        "temperature": 0.65,
                        "top_p": 0.9,
                        "max_tokens": 4096,
                        "frequency_penalty": 0.2,
                        "presence_penalty": 0.1,
                        "reasoning_effort": "high",
                        "custom_headers": {"HTTP-Referer": "http://127.0.0.1:8766", "X-Title": "wecom-agent"},
                        "system_prompt_prefix": "請直接給出結論",
                        "context_messages": 100,
                        "profiles": [
                            {
                                "id": "prof_1",
                                "name": "OpenRouter R1",
                                "provider_preset": "openrouter",
                                "base_url": "https://openrouter.ai/api/v1",
                                "api_key": "sk-prof-secret",
                                "model": "deepseek/deepseek-r1",
                            }
                        ],
                    },
                },
                config_path=cfg_path,
            )
            pub = local_runner.public_ai_config(saved)
            self.assertEqual(pub["llm"]["api_key"], "••••••••")
            self.assertEqual(pub["llm"]["profiles"][0]["api_key"], "••••••••")
            self.assertEqual(pub["llm"]["reasoning_effort"], "high")
            self.assertEqual(pub["llm"]["max_tokens"], 4096)

            # Re-saving with masked profile key preserves real profile key
            saved2 = local_runner.save_ai_config(
                {"llm": {"profiles": [{"id": "prof_1", "name": "OpenRouter R1", "api_key": "••••••••", "model": "deepseek/deepseek-r1"}]}},
                config_path=cfg_path,
            )
            self.assertEqual(saved2["llm"]["profiles"][0]["api_key"], "sk-prof-secret")

            # Test <think> extraction
            ans, reason = local_runner._extract_thinking("<think>先分析進度</think>\n### 核心結論\n一切正常")
            self.assertEqual(reason, "先分析進度")
            self.assertIn("核心結論", ans)

            # Test stdlib-only .pptx text extraction + analyze_file mode
            pptx_p = Path(tmp) / "weekly.pptx"
            with zipfile.ZipFile(str(pptx_p), "w") as zf:
                zf.writestr(
                    "ppt/slides/slide1.xml",
                    '<?xml version="1.0"?><p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"><a:t>Uranus 週報核心目標</a:t></p:sld>',
                )
            txt = local_runner.extract_local_file_text(str(pptx_p))
            self.assertIn("Uranus 週報核心目標", txt)

            res_file = local_runner.execute_web_ai(
                mode="analyze_file",
                chat="YESMEAL",
                messages=[],
                engine="builtin",
                file_path=str(pptx_p),
                config_path=cfg_path,
            )
            self.assertIn("Uranus 週報核心目標", res_file["text"])

            # Verify new AI modes work in builtin mode too
            for m_mode in ("risk_radar", "meeting_notes", "explain"):
                r = local_runner.execute_web_ai(
                    mode=m_mode,
                    chat="YESMEAL",
                    messages=[{"sender": "KE.S", "msg_type": "text", "content": "@BANS.C 阻塞問題需確認"}],
                    target_message={"sender": "KE.S", "content": "@BANS.C 阻塞問題需確認"},
                    engine="builtin",
                    config_path=cfg_path,
                )
                self.assertTrue(r["text"])

    def test_harness_install_recipe_whitelist_and_rejects_unknown(self) -> None:
        with self.assertRaises(ValueError):
            local_runner.start_harness_install("rm -rf /")
        with mock.patch.object(local_runner, "_find_binary", side_effect=lambda names: "/usr/local/bin/npm" if "npm" in names else None):
            method, argv, preview = local_runner._resolve_install_recipe("gemini_cli")
            self.assertEqual(method, "npm")
            self.assertEqual(argv, ["/usr/local/bin/npm", "install", "-g", "@google/gemini-cli"])
            self.assertIn("@google/gemini-cli", preview)


class TestHttpLocalHarnessEndpoints(unittest.TestCase):
    def test_http_ai_harnesses_config_and_run_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "ai_config.json"
            shadow = ShadowStore(db_path=Path(tmp) / "shadow.db")
            shadow.replace_chat_messages(
                "KE.S",
                [{"index": 0, "msg_type": "text", "sender": "Alice", "content": "HKPF 合同已交給 Adam 評估"}],
            )
            adapter = MockAdapter()
            bus = CommandBus(adapter=adapter, policy=PolicyEngine(PolicyConfig(allow_external_write=True)), shadow=shadow)
            srv = http_server.create_http_server(bus, host="127.0.0.1", port=0, enable_web_ui=True, auth_token="tok_ai_test")
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()

            def _req(method: str, path: str, body: Dict[str, Any] | None = None) -> Dict[str, Any]:
                headers = {"Authorization": "Bearer tok_ai_test"}
                data = None
                if body is not None:
                    headers["Content-Type"] = "application/json"
                    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
                with urllib.request.urlopen(req, timeout=15.0) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            try:
                with mock.patch.object(local_runner, "default_ai_config_path", return_value=cfg_path):
                    # 1. GET /api/ai/harnesses (includes 13+ local harnesses & 13 Cline-grade API presets)
                    h_resp = _req("GET", "/api/ai/harnesses")
                    self.assertTrue(h_resp["ok"])
                    ids = [h["id"] for h in h_resp["data"]["harnesses"]]
                    for expected_id in ("claude_code", "antigravity_cli", "codex", "copilot", "gemini_cli", "cursor_agent", "opencode", "qwen_code", "kimi_cli", "cline_cli", "aider", "ollama", "lmstudio", "builtin"):
                        self.assertIn(expected_id, ids)
                    preset_ids = [p["id"] for p in h_resp["data"]["presets"]]
                    self.assertIn("openrouter", preset_ids)
                    self.assertIn("deepseek", preset_ids)

                    # 1b. POST /api/ai/test (builtin zero-latency health check) & /api/ai/models (preset fallback)
                    t_resp = _req("POST", "/api/ai/test", {"engine": "builtin"})
                    self.assertTrue(t_resp["ok"])
                    self.assertTrue(t_resp["data"]["ok"])
                    m_resp = _req("POST", "/api/ai/models", {"base_url": "", "provider_preset": "deepseek"})
                    self.assertTrue(m_resp["ok"])
                    self.assertIn("deepseek-chat", m_resp["data"]["models"])

                    # 2. POST /api/ai/config & GET /api/ai/config
                    c_resp = _req("POST", "/api/ai/config", {"engine": "builtin", "tone": "concise", "language": "zh-Hant"})
                    self.assertTrue(c_resp["ok"])
                    self.assertEqual(c_resp["data"]["config"]["engine"], "builtin")
                    self.assertEqual(c_resp["data"]["config"]["tone"], "concise")

                    # 3. POST /api/ai/run (todos + ask with Shadow recall + unread_brief)
                    r_todos = _req(
                        "POST",
                        "/api/ai/run",
                        {
                            "mode": "todos",
                            "chat": "KE.S",
                            "messages": [{"sender": "Alice", "msg_type": "text", "content": "明天前請確認進度"}],
                            "engine": "builtin",
                        },
                    )
                    self.assertTrue(r_todos["ok"])
                    self.assertIn("待辦", r_todos["data"]["text"])

                    r_ask = _req("POST", "/api/ai/run", {"mode": "ask", "chat": "KE.S", "prompt": "HKPF", "messages": [], "engine": "builtin"})
                    self.assertTrue(r_ask["ok"])

                    r_unread = _req("POST", "/api/ai/run", {"mode": "unread_brief", "engine": "builtin"})
                    self.assertTrue(r_unread["ok"])
                    self.assertIn("未讀早報", r_unread["data"]["text"])

                    # 4. Verify index.html serves cleanly with the upgraded Local Harness Studio UI
                    req_html = urllib.request.Request(f"http://127.0.0.1:{port}/")
                    with urllib.request.urlopen(req_html, timeout=10.0) as resp_html:
                        html_txt = resp_html.read().decode("utf-8")
                    self.assertIn("quickHarnessSelect", html_txt)
                    self.assertIn("cmdkModal", html_txt)
                    self.assertIn("smartRepliesBar", html_txt)
            finally:
                srv.shutdown()
                srv.server_close()
                shadow.close()


if __name__ == "__main__":
    unittest.main()
