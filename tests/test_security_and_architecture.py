"""Security, Concurrency & Generic Architecture Tests (P0/P1/P2 Hardening)."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from wecom_agent.adapters.mock import MockAdapter
from wecom_agent.core.adapter import (
    BackgroundSyncable,
    EventListenable,
    GroupReadable,
    MediaCapable,
    MessageReadable,
    MessageWritable,
    SessionManageable,
    SessionReadable,
)
from wecom_agent.core.bus import CommandBus, EventBus
from wecom_agent.core.models import ChatMessage, ListenerEvent
from wecom_agent.core.policy import PolicyConfig, PolicyEngine
from wecom_agent.core.shadow import RealtimeShadowSyncer, ShadowStore
from wecom_agent.transports import MCPStdioServer, create_http_server


class TestSecurityAndArchitectureHardening(unittest.TestCase):
    def test_isp_capability_protocols_runtime_checkable(self) -> None:
        ad = MockAdapter()
        for proto in (
            SessionReadable,
            SessionManageable,
            MessageReadable,
            MessageWritable,
            MediaCapable,
            GroupReadable,
            EventListenable,
            BackgroundSyncable,
        ):
            self.assertIsInstance(ad, proto)

    def test_policy_config_layering_and_post_switch_whitelist_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pf = Path(tmp) / "policy.json"
            pf.write_text(
                json.dumps({"allowed_write_targets": ["張三"], "force_dry_run": False}),
                encoding="utf-8",
            )
            cfg = PolicyConfig.from_env_and_file(policy_file=pf)
            self.assertEqual(cfg.allowed_write_targets, {"張三"})
            self.assertTrue(cfg.allow_external_write)

            # Env var read_only overrides policy.json
            old_ro = os.environ.get("WECOM_AGENT_READ_ONLY")
            try:
                os.environ["WECOM_AGENT_READ_ONLY"] = "1"
                cfg_ro = PolicyConfig.from_env_and_file(policy_file=pf)
                self.assertFalse(cfg_ro.allow_external_write)
            finally:
                if old_ro is None:
                    os.environ.pop("WECOM_AGENT_READ_ONLY", None)
                else:
                    os.environ["WECOM_AGENT_READ_ONLY"] = old_ro

            # Post-switch verification blocks substring sneak into "張三-客戶群"
            pol = PolicyEngine(PolicyConfig(allowed_write_targets={"張三"}))
            with self.assertRaises(Exception) as ctx:
                pol.verify_resolved_target("message.send", "張三-客戶群", dry_run=False)
            self.assertIn("not in allowed_write_targets", str(ctx.exception))

    def test_wait_reply_does_not_block_concurrent_command_bus_requests(self) -> None:
        """Regression test: message.wait_reply MUST release _exec_lock while waiting."""
        ad = MockAdapter()
        bus = CommandBus(ad)
        wait_result: list[dict] = []

        def run_wait() -> None:
            res = bus.execute("message.wait_reply", {"target": "文件传输助手", "timeout_seconds": 1.2, "poll_interval": 0.2})
            wait_result.append(res)

        t = threading.Thread(target=run_wait, daemon=True)
        t.start()
        time.sleep(0.08)

        # While wait_reply is waiting (1.2s), another request MUST complete immediately (< 0.25s)!
        t0 = time.perf_counter()
        st = bus.execute("system.status", {})
        elapsed = time.perf_counter() - t0
        self.assertTrue(st["ok"])
        self.assertLess(elapsed, 0.25, f"wait_reply starved concurrent request for {elapsed:.2f}s")

        # Inject incoming reply -> wait_reply wakes up early without waiting for full timeout!
        msgs = ad._messages["文件传输助手"]
        msgs.append(ChatMessage(index=len(msgs), msg_type="text", content="ping-reply", sender="Alice", is_self=False))
        t.join(timeout=2.0)
        self.assertEqual(len(wait_result), 1)
        self.assertTrue(wait_result[0]["ok"])
        self.assertFalse(wait_result[0]["data"]["timed_out"])

    def test_event_bus_overflow_emits_resync_required_before_pruning(self) -> None:
        eb = EventBus(max_history=50)
        slow_q = eb.subscribe()
        for i in range(110):
            eb.publish(
                ListenerEvent(
                    event_id=f"e_{i}",
                    type="message.received",
                    adapter="mock",
                    chat="test",
                    message=ChatMessage(index=i, msg_type="text", content=f"m{i}"),
                )
            )
        self.assertNotIn(slow_q, eb._subscribers)
        drained = []
        while not slow_q.empty():
            drained.append(slow_q.get_nowait())
        self.assertTrue(any(ev.get("type") == "resync_required" for ev in drained))

    def test_mcp_strips_ui_coordinates_and_emits_compact_json(self) -> None:
        ad = MockAdapter()
        ad.send_message("hello-lean", target="文件传输助手")
        bus = CommandBus(ad)
        mcp = MCPStdioServer(adapter_name="mock", daemon_url=None, bus=bus)
        resp = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "wecom_get_messages", "arguments": {"target": "文件传输助手", "limit": 5}},
            }
        )
        assert resp is not None
        text = resp["result"]["content"][0]["text"]
        # Compact JSON (no multi-line pretty indent) and zero UI screen rects
        self.assertNotIn("\n  ", text)
        self.assertNotIn("media_rect", text)
        self.assertNotIn("avatar_rect", text)
        parsed = json.loads(text)
        self.assertTrue(parsed["ok"])

    def test_http_csrf_host_content_type_and_bearer_auth(self) -> None:
        ad = MockAdapter()
        bus = CommandBus(ad)
        token = "test-secret-token-1234567890abcdef"
        srv = create_http_server(bus, host="127.0.0.1", port=0, enable_web_ui=True, auth_token=token)
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # 1. GET / sets HttpOnly SameSite=Strict cookie & injects token for same-origin UI
            with urllib.request.urlopen(f"{base}/", timeout=5) as r_idx:
                self.assertEqual(r_idx.status, 200)
                set_cookie = r_idx.headers.get("Set-Cookie", "")
                self.assertIn("HttpOnly", set_cookie)
                self.assertIn("SameSite=Strict", set_cookie)
                html = r_idx.read().decode("utf-8")
                self.assertIn("__WECOM_AUTH_TOKEN__", html)

            # 2. Browser POST with text/plain (simple CSRF attempt) -> 415
            with self.assertRaises(urllib.error.HTTPError) as ctx_ct:
                req_ct = urllib.request.Request(
                    f"{base}/v1/execute",
                    data=b'{"action":"system.status"}',
                    headers={
                        "Origin": f"http://127.0.0.1:{port}",
                        "Content-Type": "text/plain",
                        "Authorization": f"Bearer {token}",
                    },
                    method="POST",
                )
                urllib.request.urlopen(req_ct, timeout=5)
            self.assertEqual(ctx_ct.exception.code, 415)
            ctx_ct.exception.close()

            # 3. Sec-Fetch-Site: cross-site -> 403
            with self.assertRaises(urllib.error.HTTPError) as ctx_sfs:
                req_sfs = urllib.request.Request(
                    f"{base}/v1/execute",
                    data=b'{"action":"system.status"}',
                    headers={
                        "Sec-Fetch-Site": "cross-site",
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {token}",
                    },
                    method="POST",
                )
                urllib.request.urlopen(req_sfs, timeout=5)
            self.assertEqual(ctx_sfs.exception.code, 403)
            ctx_sfs.exception.close()

            # 4. Valid same-origin + Bearer token -> 200
            req_ok = urllib.request.Request(
                f"{base}/v1/execute",
                data=b'{"action":"system.status","params":{}}',
                headers={
                    "Origin": f"http://127.0.0.1:{port}",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req_ok, timeout=5) as r_ok:
                self.assertEqual(r_ok.status, 200)
                self.assertTrue(json.loads(r_ok.read().decode("utf-8"))["ok"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_shadow_syncer_opt_in_idle_hydration_and_bus_lock_yield(self) -> None:
        ad = MockAdapter()
        lock = threading.RLock()
        with tempfile.TemporaryDirectory() as tmp:
            store = ShadowStore(db_path=Path(tmp) / "sh.db")
            try:
                syncer = RealtimeShadowSyncer(adapter=ad, store=store, bus_lock=lock)
                # Default MUST be opt-in (False) so reading never silently marks unread chats read!
                self.assertFalse(syncer.enable_idle_hydration)

                # While another thread holds bus_lock, sync_once() MUST yield immediately without blocking
                held = threading.Event()
                release = threading.Event()

                def hold_lock() -> None:
                    with lock:
                        held.set()
                        release.wait(timeout=3.0)

                holder = threading.Thread(target=hold_lock, daemon=True)
                holder.start()
                self.assertTrue(held.wait(timeout=2.0))
                try:
                    res = syncer.sync_once(force_active=True)
                    self.assertTrue(res["skipped"])
                finally:
                    release.set()
                    holder.join(timeout=2.0)
            finally:
                store.close()

    def test_video_pipeline_actions_filter_extract_export_and_event_poll(self) -> None:
        """End-to-end test of the 4 new generic actions: message.filter, message.media.extract, message.export, event.poll."""
        import ast

        ad = MockAdapter()
        ad._messages["研發測試群"] = [
            ChatMessage(index=0, msg_type="text", content="早安同步一下", sender="Alice", time="10:00", is_self=False),
            ChatMessage(index=1, msg_type="video", content="[影片 01:24]", sender="Bob", time="10:05", is_self=False),
            ChatMessage(
                index=2,
                msg_type="file",
                content="[檔案] demo.mov (12.4M)",
                sender="Bob",
                time="10:06",
                is_self=False,
                card={"kind": "file", "title": "demo.mov", "subtitle": "12.4M", "file_type": "video"},
            ),
            ChatMessage(
                index=3,
                msg_type="file",
                content="[檔案] spec.pdf (1.1M)",
                sender="Alice",
                time="10:07",
                is_self=False,
                card={"kind": "file", "title": "spec.pdf", "subtitle": "1.1M", "file_type": "pdf"},
            ),
        ]
        bus = CommandBus(ad, policy=PolicyEngine(PolicyConfig(allowed_write_targets={"文件传输助手"})))

        with tempfile.TemporaryDirectory() as tmp:
            # 1. message.filter for videos picks up BOTH msg_type='video' AND video file cards (.mov)!
            f_res = bus.execute("message.filter", {"target": "研發測試群", "msg_types": ["video"]})
            self.assertTrue(f_res["ok"])
            self.assertEqual(f_res["data"]["count"], 2)
            self.assertEqual([m["index"] for m in f_res["data"]["messages"]], [1, 2])

            # 2. message.media.extract extracts real MP4 bytes & restores original chat cleanly
            ad.switch_chat("文件传输助手")
            ext_res = bus.execute(
                "message.media.extract",
                {
                    "target": "研發測試群",
                    "msg_index": 1,
                    "out_dir": tmp,
                    "expected_content": "[影片 01:24]",
                    "restore_chat": True,
                },
            )
            self.assertTrue(ext_res["ok"])
            self.assertEqual(ext_res["data"]["kind"], "video")
            self.assertTrue(Path(ext_res["data"]["path"]).is_file())
            self.assertEqual(ad.get_current_chat(), "文件传输助手")

            # 3. message.export writes clean Markdown archive
            md_path = Path(tmp) / "standup.md"
            exp_res = bus.execute(
                "message.export",
                {"target": "研發測試群", "format": "markdown", "out_path": str(md_path)},
            )
            self.assertTrue(exp_res["ok"])
            self.assertTrue(md_path.is_file())
            md_txt = md_path.read_text(encoding="utf-8")
            self.assertIn("# 研發測試群", md_txt)
            self.assertIn("[影片 01:24]", md_txt)

            # 4. event.poll non-blocking long-poll wakes immediately on matching chat event without locking bus
            poll_out: list[dict] = []

            def run_poll() -> None:
                poll_out.append(
                    bus.execute(
                        "event.poll",
                        {"since_seq": 0, "chats": ["研發測試群"], "event_types": ["message.created"], "wait_seconds": 2.0},
                    )
                )

            pt = threading.Thread(target=run_poll, daemon=True)
            pt.start()
            time.sleep(0.06)
            # Concurrent status check MUST NOT block while event.poll is waiting
            t0 = time.perf_counter()
            self.assertTrue(bus.execute("system.status", {})["ok"])
            self.assertLess(time.perf_counter() - t0, 0.2)

            bus.events.publish({"type": "message.created", "chat": "研發測試群", "message": {"msg_type": "video", "content": "[影片 00:30]"}})
            pt.join(timeout=2.0)
            self.assertEqual(len(poll_out), 1)
            self.assertTrue(poll_out[0]["ok"])
            self.assertEqual(poll_out[0]["data"]["count"], 1)
            self.assertEqual(poll_out[0]["data"]["events"][0]["message"]["msg_type"], "video")

            # 5. Validate example script AST compiles cleanly
            ex_path = Path(__file__).resolve().parent.parent / "examples" / "video_watch_and_summarize.py"
            ast.parse(ex_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
