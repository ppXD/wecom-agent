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


if __name__ == "__main__":
    unittest.main()
