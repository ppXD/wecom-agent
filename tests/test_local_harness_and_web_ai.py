"""Unit & HTTP integration tests for Local AI Harness discovery, runner, config persistence, and Web AI endpoints."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

from wecom_agent.adapters.mock import MockAdapter
from wecom_agent.core.bus import CommandBus
from wecom_agent.core.policy import PolicyConfig, PolicyEngine
from wecom_agent.core.shadow import ShadowStore
from wecom_agent.harnesses import local_runner, media_ai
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

    def test_media_ai_xlsx_docx_pdf_and_video_pipeline(self) -> None:
        import zipfile

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Real .xlsx extraction (sharedStrings + numbers + inline string)
            xlsx_p = Path(tmp) / "budget.xlsx"
            with zipfile.ZipFile(str(xlsx_p), "w") as zf:
                zf.writestr(
                    "xl/sharedStrings.xml",
                    '<?xml version="1.0"?><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                    "<si><t>專案名稱</t></si><si><t>Uranus AI 升級</t></si></sst>",
                )
                zf.writestr(
                    "xl/worksheets/sheet1.xml",
                    '<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                    '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="inlineStr"><is><t>預算</t></is></c></row>'
                    '<row r="2"><c r="A2" t="s"><v>1</v></c><c r="B2"><v>88000</v></c></row>'
                    "</sheetData></worksheet>",
                )
            xlsx_txt = media_ai.extract_document_text(str(xlsx_p))
            self.assertIn("專案名稱", xlsx_txt)
            self.assertIn("Uranus AI 升級", xlsx_txt)
            self.assertIn("88000", xlsx_txt)

            # 2. Real .docx extraction
            docx_p = Path(tmp) / "spec.docx"
            with zipfile.ZipFile(str(docx_p), "w") as zf:
                zf.writestr(
                    "word/document.xml",
                    '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    "<w:body><w:p><w:r><w:t>零滑鼠 AI 多媒體架構規格</w:t></w:r></w:p></w:body></w:document>",
                )
            self.assertIn("零滑鼠 AI 多媒體架構規格", media_ai.extract_document_text(str(docx_p)))

            # 3. .pdf extraction (mocked pdftotext)
            pdf_p = Path(tmp) / "report.pdf"
            pdf_p.write_bytes(b"%PDF-1.4 dummy")
            fake_pdf_proc = mock.MagicMock(returncode=0, stdout="Q4 季度營收成長 32%\n", stderr="")
            with (
                mock.patch.object(media_ai.shutil, "which", side_effect=lambda n: "/opt/homebrew/bin/pdftotext" if n == "pdftotext" else None),
                mock.patch.object(media_ai.subprocess, "run", return_value=fake_pdf_proc),
            ):
                self.assertIn("Q4 季度營收成長 32%", media_ai.extract_document_text(str(pdf_p)))

            # 4. Video pipeline (mocked ffprobe + ffmpeg + ASR + batched Vision OCR)
            vid_p = Path(tmp) / "demo.mp4"
            vid_p.write_bytes(b"\x00\x00\x00\x18ftypmp42")
            ffprobe_json = json.dumps(
                {
                    "format": {"duration": "32.5"},
                    "streams": [
                        {"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720},
                        {"codec_type": "audio", "codec_name": "aac"},
                    ],
                }
            )

            def _fake_subproc(cmd, **kwargs):
                exe = Path(cmd[0]).name
                m = mock.MagicMock(returncode=0, stdout="", stderr="")
                if exe == "ffprobe":
                    m.stdout = ffprobe_json
                elif exe == "ffmpeg":
                    out_p = Path(cmd[-1])
                    out_p.write_bytes(b"RIFF" + b"\x00" * 512)
                return m

            with (
                mock.patch.object(media_ai.shutil, "which", side_effect=lambda n: f"/opt/homebrew/bin/{n}" if n in ("ffprobe", "ffmpeg") else None),
                mock.patch.object(media_ai.subprocess, "run", side_effect=_fake_subproc),
                mock.patch("wecom_agent.adapters.wecom_mac.voice_asr.transcribe_wav_whisper", return_value=None),
                mock.patch("wecom_agent.adapters.wecom_mac.voice_asr.transcribe_wav_macos_speech", return_value={"ok": True, "text": "這是一段產品發布會錄屏講解", "engine": "macos_speech"}),
                mock.patch.object(
                    media_ai,
                    "batch_ocr_images_local",
                    side_effect=lambda paths, **kw: [
                        {"path": p, "ok": True, "text": "發布清單 v2.4" if i == 0 else "發布清單 v2.4" if i == 1 else "Q&A 聯絡窗口", "engine": "macos_vision"}
                        for i, p in enumerate(paths)
                    ],
                ),
            ):
                ctx = media_ai.extract_video_context(str(vid_p), max_frames=3)
            self.assertEqual(ctx["resolution"], "1280×720")
            self.assertTrue(ctx["has_audio"])
            self.assertIn("這是一段產品發布會錄屏講解", ctx["transcript"])
            # Duplicate OCR frames are deduplicated (3 frames -> 2 unique OCR entries)
            self.assertEqual(len(ctx["keyframe_ocr"]), 2)
            self.assertIn("發布清單 v2.4", ctx["combined_context"])
            self.assertIn("Q&A 聯絡窗口", ctx["combined_context"])

    def test_multimedia_modes_history_and_openai_vision_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "ai_config.json"
            vid_p = Path(tmp) / "clip.mp4"
            vid_p.write_bytes(b"0" * 64)
            img_p = Path(tmp) / "shot.png"
            img_p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

            fake_vid_ctx = {
                "filename": "clip.mp4",
                "duration_seconds": 18.0,
                "resolution": "1920×1080",
                "has_audio": True,
                "transcript": "今天我們同步上線排程",
                "asr_engine": "macos_speech",
                "keyframe_ocr": [{"timestamp": "00:05", "text": "週五 18:00 灰階上線"}],
                "combined_context": "檔案：clip.mp4\n【語音轉寫】今天我們同步上線排程\n【畫面文字】週五 18:00 灰階上線",
            }
            with (
                mock.patch.object(media_ai, "extract_video_context", return_value=fake_vid_ctx),
                mock.patch.object(media_ai, "ocr_image_local", return_value={"ok": True, "text": "帳單總額 NT$12,500", "engine": "macos_vision"}),
            ):
                # 1. analyze_video & transcribe_video (builtin + media_meta returned)
                r_vid = local_runner.execute_web_ai(
                    mode="analyze_video", chat="Uranus", messages=[], engine="builtin", file_path=str(vid_p), config_path=cfg_path
                )
                self.assertIn("clip.mp4", r_vid["text"])
                self.assertEqual(r_vid["media_meta"]["transcript"], "今天我們同步上線排程")
                self.assertEqual(len(r_vid["media_meta"]["keyframe_ocr"]), 1)

                r_vtx = local_runner.execute_web_ai(
                    mode="transcribe_video", chat="Uranus", messages=[], engine="builtin", file_path=str(vid_p), config_path=cfg_path
                )
                self.assertIn("今天我們同步上線排程", r_vtx["text"])

                # 2. analyze_image & analyze_voice & daily_report & cross_chat_qa (builtin)
                r_img = local_runner.execute_web_ai(
                    mode="analyze_image", chat="Uranus", messages=[], engine="builtin", file_path=str(img_p), config_path=cfg_path
                )
                self.assertIn("帳單總額 NT$12,500", r_img["text"])

                r_voice = local_runner.execute_web_ai(
                    mode="analyze_voice",
                    chat="Uranus",
                    messages=[],
                    engine="builtin",
                    target_message={"sender": "KE.S", "msg_type": "voice", "_transcript": "明天十點開評審會"},
                    config_path=cfg_path,
                )
                self.assertIn("明天十點開評審會", r_voice["text"])

                r_daily = local_runner.execute_web_ai(
                    mode="daily_report",
                    chat="",
                    messages=[],
                    engine="builtin",
                    daily_chats=[{"chat": "Uranus", "messages": [{"sender": "BANS.C", "content": "完成壓測報告"}]}],
                    config_path=cfg_path,
                )
                self.assertIn("工作日報", r_daily["text"])
                self.assertIn("Uranus", r_daily["text"])

                r_cross = local_runner.execute_web_ai(
                    mode="cross_chat_qa",
                    chat="",
                    messages=[],
                    prompt="壓測",
                    engine="builtin",
                    shadow_hits=[{"chat_name": "Uranus", "sender": "BANS.C", "content": "壓測 QPS 達標"}],
                    config_path=cfg_path,
                )
                self.assertIn("壓測 QPS 達標", r_cross["text"])

                # 3. Multi-turn history included in prompt builder
                _, usr_p = local_runner.build_ai_prompts(
                    mode="ask",
                    chat="Uranus",
                    messages=[],
                    prompt="那下一步是什麼？",
                    history=[
                        {"role": "user", "content": "先幫我整理重點"},
                        {"role": "assistant", "content": "重點是週五上線"},
                    ],
                )
                self.assertIn("<prior_ai_conversation>", usr_p)
                self.assertIn("重點是週五上線", usr_p)

                # 4. OpenAI Vision multimodal request falls back gracefully to text-only OCR on HTTP 400
                payloads_seen: List[Dict[str, Any]] = []

                def _fake_urlopen(req, timeout=60.0):
                    body = json.loads(req.data.decode("utf-8"))
                    payloads_seen.append(body)
                    if len(payloads_seen) == 1:
                        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, None)
                    cm = mock.MagicMock()
                    cm.__enter__.return_value = cm
                    cm.read.return_value = json.dumps({"choices": [{"message": {"content": "已根據 OCR 分析帳單：NT$12,500"}}]}).encode("utf-8")
                    return cm

                with mock.patch.object(local_runner.urllib.request, "urlopen", side_effect=_fake_urlopen):
                    r_oai = local_runner.execute_web_ai(
                        mode="analyze_image",
                        chat="Uranus",
                        messages=[],
                        engine="openai_api",
                        llm_override={"base_url": "https://api.example.com/v1", "api_key": "sk-test", "model": "text-only-model"},
                        file_path=str(img_p),
                        history=[{"role": "user", "content": "幫我看這張圖"}],
                        config_path=cfg_path,
                    )
                self.assertEqual(len(payloads_seen), 2)
                # First call sent multipart image_url content, second retried with plain text
                self.assertIsInstance(payloads_seen[0]["messages"][-1]["content"], list)
                self.assertIsInstance(payloads_seen[1]["messages"][-1]["content"], str)
                self.assertIn("NT$12,500", r_oai["text"])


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

                    # 3b. Daily report, cross-chat QA, voice summary, and file analysis guards
                    shadow.upsert_sessions([{"name": "KE.S", "preview": "HKPF 合同", "unread": "1", "time": "10:00"}])
                    r_daily = _req("POST", "/api/ai/run", {"mode": "daily_report", "engine": "builtin"})
                    self.assertTrue(r_daily["ok"])
                    self.assertIn("工作日報", r_daily["data"]["text"])
                    self.assertIn("KE.S", r_daily["data"]["text"])

                    r_cross = _req("POST", "/api/ai/run", {"mode": "cross_chat_qa", "prompt": "HKPF", "engine": "builtin"})
                    self.assertTrue(r_cross["ok"])
                    self.assertIn("HKPF", r_cross["data"]["text"])

                    r_voice = _req(
                        "POST",
                        "/api/ai/run",
                        {
                            "mode": "analyze_voice",
                            "chat": "KE.S",
                            "engine": "builtin",
                            "target_message": {"sender": "Alice", "msg_type": "voice", "_transcript": "明天下午三點對齊需求"},
                        },
                    )
                    self.assertTrue(r_voice["ok"])
                    self.assertIn("明天下午三點對齊需求", r_voice["data"]["text"])

                    # Analyze a temp text file under tempfile dir -> 200 OK
                    tmp_note = Path(tmp) / "notes.md"
                    tmp_note.write_text("# 會議重點\n確認週五發布版本", encoding="utf-8")
                    r_file = _req("POST", "/api/ai/run", {"mode": "analyze_file", "file_path": str(tmp_note), "engine": "builtin"})
                    self.assertTrue(r_file["ok"])
                    self.assertIn("確認週五發布版本", r_file["data"]["text"])

                    # Path outside home/tmp -> 403 FORBIDDEN_PATH
                    with self.assertRaises(urllib.error.HTTPError) as ctx_403:
                        _req("POST", "/api/ai/run", {"mode": "analyze_file", "file_path": "/etc/hosts", "engine": "builtin"})
                    self.assertEqual(ctx_403.exception.code, 403)
                    ctx_403.exception.close()

                    # Empty file_path + uncached media -> 404 MEDIA_NOT_CACHED
                    with self.assertRaises(urllib.error.HTTPError) as ctx_404:
                        _req("POST", "/api/ai/run", {"mode": "analyze_video", "file_path": "", "engine": "builtin"})
                    self.assertEqual(ctx_404.exception.code, 404)
                    ctx_404.exception.close()

                    # 4. Verify index.html serves cleanly with the upgraded Local Harness Studio UI
                    req_html = urllib.request.Request(f"http://127.0.0.1:{port}/")
                    with urllib.request.urlopen(req_html, timeout=10.0) as resp_html:
                        html_txt = resp_html.read().decode("utf-8")
                    for marker in (
                        "quickHarnessSelect",
                        "cmdkModal",
                        "smartRepliesBar",
                        "modal-foot-sticky",
                        "modalPendingEngineHint",
                        "aiThreadSelect",
                        "aiSkillsTray",
                        "wecom_ai_threads_v2",
                    ):
                        self.assertIn(marker, html_txt)
            finally:
                srv.shutdown()
                srv.server_close()
                shadow.close()


if __name__ == "__main__":
    unittest.main()
