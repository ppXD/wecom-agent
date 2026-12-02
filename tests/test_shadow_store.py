"""Unit tests for ShadowStore, RealtimeShadowSyncer, dirty-aware CommandBus, and HTTP shadow APIs."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from wecom_agent.adapters.mock import MockAdapter
from wecom_agent.core.bus import CommandBus
from wecom_agent.core.models import ChatMessage, ChatSession
from wecom_agent.core.shadow import RealtimeShadowSyncer, ShadowStore
from wecom_agent.transports import http_server


class TestShadowStore(unittest.TestCase):
    def test_wal_persistence_dirty_flags_and_transcript_retention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "shadow.db"
            store = ShadowStore(db_path=db_path, max_assets=5)
            try:
                s1 = [
                    ChatSession(index=0, name="Alice", preview="hello", time="10:00", unread="1"),
                    ChatSession(index=1, name="Bob", preview="yo", time="09:50", unread=""),
                ]
                changed = store.upsert_sessions(s1, is_top_slice=True)
                self.assertEqual(len(changed), 2)
                self.assertTrue(store.get_session_state("Alice")["dirty"])

                msgs = [
                    ChatMessage(index=0, msg_type="text", content="old1", sender="Alice", time="09:00", is_self=False),
                    ChatMessage(index=1, msg_type="text", content="old2", sender="Alice", time="09:05", is_self=False),
                    ChatMessage(index=2, msg_type="voice", content="[語音 5秒]", sender="Alice", time="10:00", is_self=False),
                ]
                store.replace_chat_messages("Alice", msgs, mark_clean=True)
                self.assertFalse(store.get_session_state("Alice")["dirty"])
                self.assertTrue(store.is_chat_fresh("Alice", max_age_s=5.0))

                # Save transcript and verify it persists across a shorter tail merge AND older msgs survive
                store.save_transcript("Alice", 2, "你好這是語音轉文字")
                tail_update = [
                    ChatMessage(index=1, msg_type="text", content="old2", sender="Alice", time="09:05", is_self=False),
                    ChatMessage(index=2, msg_type="voice", content="[語音 5秒]", sender="Alice", time="10:00", is_self=False),
                    ChatMessage(index=3, msg_type="text", content="brand new", sender="Alice", time="10:01", is_self=False),
                ]
                new_tail = store.replace_chat_messages("Alice", tail_update, mark_clean=True)
                self.assertEqual([m["content"] for m in new_tail], ["brand new"])

                stored_msgs = store.get_messages("Alice", limit=20)
                self.assertEqual([m["content"] for m in stored_msgs], ["old1", "old2", "[語音 5秒]", "brand new"])
                self.assertEqual(stored_msgs[2].get("_transcript"), "你好這是語音轉文字")

                # Search across both text and voice transcripts (FTS5 trigram >=3 chars + 2-char CJK fallback)
                hits = store.search_messages("語音轉文字")
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0]["chat"], "Alice")
                hits_short = store.search_messages("你好")
                self.assertEqual(len(hits_short), 1)
                # Special punctuation must never trigger FTS5 syntax errors
                self.assertEqual(store.search_messages("foo:bar-baz*\"test\""), [])

                # Changed preview marks session dirty again
                s2 = [
                    ChatSession(index=0, name="Alice", preview="another msg", time="10:02", unread="2"),
                    ChatSession(index=1, name="Bob", preview="yo", time="09:50", unread=""),
                ]
                changed2 = store.upsert_sessions(s2, is_top_slice=True)
                self.assertEqual([c["name"] for c in changed2], ["Alice"])
                self.assertTrue(store.get_session_state("Alice")["dirty"])

                # Asset persistence + LRU pruning
                for i in range(8):
                    store.put_asset(f"sess:u{i}", f"png{i}".encode("utf-8"))
                self.assertLessEqual(store.stats()["assets"], 5)
                self.assertEqual(store.get_asset("sess:u7")[0], b"png7")

                # Sliding 20-row window with 3 consecutive identical stickers still detects new_tail and purges mthumb cache!
                window_20 = [
                    ChatMessage(index=i, msg_type="text", content=f"m{i}", sender="Bob", time="", is_self=False)
                    for i in range(18)
                ] + [
                    ChatMessage(index=18, msg_type="image", content="[圖片 122×122]", sender="Bob", time="", is_self=False),
                    ChatMessage(index=19, msg_type="image", content="[圖片 122×122]", sender="Bob", time="", is_self=False),
                ]
                store.replace_chat_messages("Bob", window_20, mark_clean=True)
                store.put_asset("mthumb:Bob:19", b"OLD_STICKER_PNG")
                shifted_20 = [
                    ChatMessage(index=i, msg_type="text", content=f"m{i+1}", sender="Bob", time="", is_self=False)
                    for i in range(17)
                ] + [
                    ChatMessage(index=17, msg_type="image", content="[圖片 122×122]", sender="Bob", time="", is_self=False),
                    ChatMessage(index=18, msg_type="image", content="[圖片 122×122]", sender="Bob", time="", is_self=False),
                    ChatMessage(index=19, msg_type="image", content="[圖片 122×122]", sender="Bob", time="", is_self=False),
                ]
                new_slide = store.replace_chat_messages("Bob", shifted_20, mark_clean=True)
                self.assertEqual(len(new_slide), 1)
                self.assertEqual(new_slide[0]["index"], 19)
                self.assertIsNone(store.get_asset("mthumb:Bob:19"))
            finally:
                store.close()

            # Reopen and verify everything persisted on disk
            store2 = ShadowStore(db_path=db_path)
            try:
                self.assertEqual(len(store2.list_sessions(limit=10)), 2)
                self.assertEqual(len(store2.get_messages("Alice", limit=10)), 4)
                self.assertEqual(store2.get_asset("sess:u7")[0], b"png7")
            finally:
                store2.close()

    def test_apply_verified_ownership_updates_sig_and_ignores_system(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "shadow_own.db"
            store = ShadowStore(db_path=db_path)
            try:
                msgs = [
                    ChatMessage(index=0, msg_type="system", content="你撤回了一条消息", sender="", time="", is_self=None),
                    ChatMessage(index=1, msg_type="media", content="[圖片 / 媒體卡片]", sender="", time="13:45", is_self=False),
                    ChatMessage(index=2, msg_type="text", content="ok", sender="", time="", is_self=True),
                ]
                store.replace_chat_messages("KE.S", msgs, mark_clean=True)
                updated = store.apply_verified_ownership(
                    "KE.S",
                    {
                        0: {"is_self": True, "sender": ""},
                        1: {"is_self": True, "sender": ""},
                        2: {"is_self": False, "sender": ""},
                    },
                )
                self.assertEqual(updated, 2)
                after = store.get_messages("KE.S", limit=10)
                self.assertIsNone(after[0]["is_self"])  # system message untouched
                self.assertTrue(after[1]["is_self"])
                self.assertFalse(after[2]["is_self"])
                # Second identical pass must be a 0-write no-op
                self.assertEqual(
                    store.apply_verified_ownership("KE.S", {1: {"is_self": True, "sender": ""}, 2: {"is_self": False, "sender": ""}}),
                    0,
                )
            finally:
                store.close()


class TestRealtimeSyncerAndDirtyBus(unittest.TestCase):
    def test_mtime_wakeup_emits_realtime_events_and_prevents_stale_reads(self) -> None:
        adapter = MockAdapter()
        bus = CommandBus(adapter)
        mtime = {"val": 100}
        bus.enable_shadow(
            db_path=":memory:",
            start_syncer=True,
            mtime_probe=lambda: mtime["val"],
            wakeup_poll_s=0.04,
            heartbeat_s=10.0,
        )
        assert bus.shadow is not None and bus.syncer is not None
        syncer = bus.syncer
        sub = bus.events.subscribe()

        def push_incoming(chat: str, text: str, sender: str = "Teammate") -> None:
            lst = adapter._messages.setdefault(chat, [])
            lst.append(ChatMessage(index=len(lst), msg_type="text", content=text, sender=sender, time="10:05", is_self=False))
            for s in adapter._sessions:
                if s.name == chat:
                    s.preview = f"{sender}: {text}"
                    s.time = "10:05"
                    s.unread = "1"

        def drain_events() -> list[dict]:
            out = []
            while True:
                try:
                    out.append(sub.get_nowait())
                except Exception:
                    break
            return out

        try:
            # Initial sync populates shadow cleanly and publishes via real EventBus.publish()
            deadline = time.time() + 2.0
            while syncer._sync_count < 1 and time.time() < deadline:
                time.sleep(0.02)
            self.assertGreaterEqual(syncer._sync_count, 1)
            initial_evs = drain_events()
            self.assertTrue(any(e.get("type") == "session.updated" for e in initial_evs))

            # While clean & mtime unchanged, auto freshness serves from shadow (<5ms)
            res_sess = bus.execute("session.list", {"limit": 10, "offset": 0, "freshness": "auto"})
            self.assertTrue(res_sess["ok"])
            self.assertIn("shadow", bus.audit_log(1)[0]["summary"])

            active_chat = adapter.get_current_chat()
            res_msg = bus.execute("message.list", {"target": active_chat, "limit": 20, "freshness": "auto"})
            self.assertTrue(res_msg["ok"])
            self.assertEqual(res_msg["data"].get("source"), "shadow-fresh")

            # Simulate an incoming message on active chat + mtime bump
            push_incoming(active_chat, "realtime hello!")
            mtime["val"] = 200

            # Immediately before syncer finishes, auto freshness MUST NOT return stale shadow because mtime bumped!
            res_live = bus.execute("message.list", {"target": active_chat, "limit": 20, "freshness": "auto"})
            self.assertTrue(res_live["ok"])
            self.assertTrue(any(m["content"] == "realtime hello!" for m in res_live["data"]["messages"]))

            # Inject a second incoming message and let syncer wake via mtime and emit SSE events through EventBus
            drain_events()
            push_incoming(active_chat, "pushed via sse!")
            mtime["val"] = 300
            seen: list[dict] = []
            deadline = time.time() + 2.0
            while not any(e.get("type") == "message.created" for e in seen) and time.time() < deadline:
                seen.extend(drain_events())
                time.sleep(0.02)
            self.assertTrue(any(e.get("type") == "message.created" and e["message"]["content"] == "pushed via sse!" for e in seen))

            # Inject an IDENTICAL duplicate consecutive message ("pushed via sse!" again in same minute)
            drain_events()
            push_incoming(active_chat, "pushed via sse!")
            mtime["val"] = 400
            seen2: list[dict] = []
            deadline = time.time() + 2.0
            while not any(e.get("type") == "message.created" for e in seen2) and time.time() < deadline:
                seen2.extend(drain_events())
                time.sleep(0.02)
            self.assertTrue(any(e.get("type") == "message.created" and e["message"]["content"] == "pushed via sse!" for e in seen2))

            # Foreground preemption check: when has_foreground_waiters() is True, sync_once yields cleanly
            orig_fg = adapter.has_foreground_waiters
            adapter.has_foreground_waiters = lambda: True  # type: ignore[method-assign]
            try:
                self.assertTrue(syncer.sync_once()["skipped"])
            finally:
                adapter.has_foreground_waiters = orig_fg  # type: ignore[method-assign]

            # MCP CQRS Shadow tools: shadow.status & shadow.search
            st_res = bus.execute("shadow.status", {})
            self.assertTrue(st_res["ok"])
            self.assertTrue(st_res["data"]["running"])
            self.assertGreaterEqual(st_res["data"]["store"]["messages"], 1)

            srch_res = bus.execute("shadow.search", {"query": "pushed via sse", "limit": 10})
            self.assertTrue(srch_res["ok"])
            self.assertGreaterEqual(srch_res["data"]["count"], 1)

            # Idle dirty-chat hydration (opt-in): hydrates unread background chat ('研發測試群') and restores original chat!
            orig_chat = adapter.get_current_chat()
            syncer.enable_idle_hydration = True
            syncer.idle_hydrate_after_s = 0.0
            syncer._last_fg_at = time.time() - 120.0
            syncer._last_idle_hydrate_at = 0.0
            hydrated_name = syncer.idle_hydrate_one()
            self.assertEqual(hydrated_name, "研發測試群")
            self.assertEqual(adapter.get_current_chat(), orig_chat)
            self.assertFalse(bus.shadow.get_session_state("研發測試群")["dirty"])
            self.assertGreaterEqual(len(bus.shadow.get_messages("研發測試群", limit=10)), 1)
        finally:
            bus.events.unsubscribe(sub)
            bus.close_shadow()


class TestHttpShadowEndpoints(unittest.TestCase):
    def test_shadow_endpoints_and_persistent_asset_cache(self) -> None:
        adapter = MockAdapter()
        bus = CommandBus(adapter)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "http_shadow.db"
            bus.enable_shadow(db_path=db_path, start_syncer=False)
            assert bus.shadow is not None
            bus.execute("session.list", {"limit": 10, "offset": 0, "freshness": "live"})
            cur = adapter.get_current_chat()
            bus.execute("message.list", {"target": cur, "limit": 20, "freshness": "live"})
            bus.shadow.put_asset("sess:persist_test", b"\x89PNG\r\n\x1a\nFAKEPNG")
            with http_server._MEDIA_CACHE_LOCK:
                http_server._MEDIA_CACHE.pop("sess:persist_test", None)

            srv = http_server.create_http_server(bus, host="127.0.0.1", port=0, enable_web_ui=False)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{base}/api/shadow/stats") as r:
                    st = json.loads(r.read().decode("utf-8"))
                self.assertTrue(st["ok"])
                self.assertGreaterEqual(st["data"]["store"]["sessions"], 1)

                with urllib.request.urlopen(f"{base}/api/shadow/sessions?limit=10") as r:
                    ss = json.loads(r.read().decode("utf-8"))
                self.assertEqual(ss["data"]["source"], "shadow")
                self.assertGreaterEqual(ss["data"]["count"], 1)

                with urllib.request.urlopen(f"{base}/api/shadow/messages?chat={urllib.request.quote(cur)}&limit=10") as r:
                    ms = json.loads(r.read().decode("utf-8"))
                self.assertEqual(ms["data"]["source"], "shadow")
                self.assertGreaterEqual(len(ms["data"]["messages"]), 1)

                # Persistent PNG asset served from SQLite even when RAM cache is empty!
                with urllib.request.urlopen(f"{base}/api/media/crop?key=sess:persist_test") as r:
                    raw = r.read()
                self.assertEqual(raw, b"\x89PNG\r\n\x1a\nFAKEPNG")

                # /v1/health endpoint (<1ms, zero AX touch)
                with urllib.request.urlopen(f"{base}/v1/health") as r:
                    h = json.loads(r.read().decode("utf-8"))
                self.assertTrue(h["ok"])
                self.assertEqual(h["data"]["status"], "healthy")

                # SSE Last-Event-ID replay: publish 2 events, reconnect with Last-Event-ID: 1 -> replays event #2!
                ev1 = bus.events.publish({"type": "session.updated", "chat": "A", "timestamp": time.time()})
                ev2 = bus.events.publish({"type": "message.created", "chat": "A", "message": {"content": "replayed!"}, "timestamp": time.time()})
                self.assertEqual(ev2["seq"], ev1["seq"] + 1)
                req_sse = urllib.request.Request(
                    f"{base}/v1/events/stream",
                    headers={"Last-Event-ID": str(ev1["seq"])},
                )
                with urllib.request.urlopen(req_sse, timeout=3.0) as r:
                    lines = []
                    for _ in range(6):
                        line = r.readline().decode("utf-8", errors="ignore").strip()
                        lines.append(line)
                        if line.startswith("data: "):
                            break
                data_line = next((l for l in lines if l.startswith("data: ")), "")
                self.assertIn("replayed!", data_line)
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2.0)
                bus.close_shadow()


if __name__ == "__main__":
    unittest.main()
