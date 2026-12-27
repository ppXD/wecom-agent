"""Tests for read-only plaintext WeCom SQLite index, O(k) ShadowStore appends, lock-free CQRS reads, and adaptive heartbeat."""

from __future__ import annotations

import json
import os
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from wecom_agent.adapters.mock import MockAdapter
from wecom_agent.adapters.wecom_mac.adapter import WeComMacAdapter
from wecom_agent.adapters.wecom_mac.local_index import (
    WeComPlaintextIndex,
    is_plaintext_sqlite,
    mp4_duration_seconds,
    open_readonly_sqlite,
    parse_bubble_duration_seconds,
    parse_human_size_bytes,
)
from wecom_agent.core.bus import CommandBus
from wecom_agent.core.models import ChatMessage, ChatSession, IMAdapterError
from wecom_agent.core.policy import PolicyConfig, PolicyEngine
from wecom_agent.core.shadow import ShadowStore
from wecom_agent.transports import http_server


def _make_minimal_mp4(duration_seconds: float, timescale: int = 1000) -> bytes:
    """Build a valid minimal plaintext MP4/MOV byte buffer with `ftyp` + `moov -> mvhd` (v0)."""
    ftyp = struct.pack(">I4s4sI4s", 20, b"ftyp", b"isom", 0, b"isom")
    # mvhd v0: 4 bytes ver/flags + 4 ctime + 4 mtime + 4 timescale + 4 duration + 80 padding = 100 bytes payload
    mvhd_body = struct.pack(">BBHIIII", 0, 0, 0, 0, 0, timescale, int(duration_seconds * timescale)) + (b"\x00" * 80)
    mvhd = struct.pack(">I4s", 8 + len(mvhd_body), b"mvhd") + mvhd_body
    moov = struct.pack(">I4s", 8 + len(mvhd), b"moov") + mvhd
    mdat = struct.pack(">I4s", 8 + 1024, b"mdat") + (b"\x00" * 1024)
    return ftyp + moov + mdat


def _build_synthetic_wecom_docs(root: Path) -> Path:
    """Create a realistic synthetic macOS WeCom Documents tree with plaintext indexes + a dummy encrypted DB."""
    prof = "AAAABBBBCCCCDDDD1111222233334444"
    prof_dir = root / "Profiles" / prof
    cache_dir = prof_dir / "Caches" / "Files" / "2026-12"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (root / "Profiles" / "setting.json").write_text(
        json.dumps({"CurrentProfile": prof}), encoding="utf-8"
    )

    # 1. Dummy encrypted DB (must strictly be refused by is_plaintext_sqlite & open_readonly_sqlite)
    msg_dir = prof_dir / "Messages1"
    msg_dir.mkdir(parents=True, exist_ok=True)
    (msg_dir / "Info.db").write_bytes(bytes.fromhex("a12bb55bf333cf202231872698e7da311000020200402020") + b"\x00" * 4072)

    # 2. Cached local files + plaintext `local_storage_index.db`
    pdf_file = cache_dir / "spec.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\n" + b"X" * 1_100_000)
    mov_file = cache_dir / "demo.mov"
    mov_file.write_bytes(b"\x00\x00\x00\x18ftypqt  " + b"Y" * 4096)

    lsi_db = root / "local_storage_index.db"
    conn = sqlite3.connect(str(lsi_db))
    conn.execute("CREATE TABLE MD5Record (md5 TEXT PRIMARY KEY, rel_path TEXT, size INTEGER)")
    conn.execute(
        "INSERT INTO MD5Record VALUES (?, ?, ?)",
        ("md5_pdf", f"Profiles/{prof}/Caches/Files/2026-12/spec.pdf", pdf_file.stat().st_size),
    )
    conn.execute(
        "INSERT INTO MD5Record VALUES (?, ?, ?)",
        ("md5_mov", f"Profiles/{prof}/Caches/Files/2026-12/demo.mov", mov_file.stat().st_size),
    )
    # Path traversal entry must be silently rejected
    conn.execute("INSERT INTO MD5Record VALUES (?, ?, ?)", ("md5_bad", "../../../etc/passwd", 123))
    conn.commit()
    conn.close()

    # 3. Plaintext `ai_chunks_embedding.db` mirroring real WeCom vec0 shadow tables
    ai_db = prof_dir / "ai_chunks_embedding.db"
    conn2 = sqlite3.connect(str(ai_db))
    conn2.executescript(
        """
        CREATE TABLE chunks_with_embedding_rowids (rowid INTEGER PRIMARY KEY, id, chunk_id INTEGER, chunk_offset INTEGER);
        CREATE TABLE chunks_with_embedding_metadatatext00 (rowid INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE chunks_with_embedding_metadatatext02 (rowid INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE chunks_with_embedding_metadatatext08 (rowid INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE chunks_with_embedding_metadatachunks01 (rowid INTEGER PRIMARY KEY, data BLOB NOT NULL);
        CREATE TABLE chunks_with_embedding_metadatachunks11 (rowid INTEGER PRIMARY KEY, data BLOB NOT NULL);
        CREATE TABLE chunks_with_embedding_metadatachunks14 (rowid INTEGER PRIMARY KEY, data BLOB NOT NULL);
        """
    )
    # Pack 4 rows in chunk_id=1 (offsets 0..3)
    ts_old = 1795000000
    ts_new = 1796000000
    chunk_types = struct.pack("<4q", 1, 1, 0, 1)
    chunk_about = struct.pack("<4q", 0, 1, 0, 0)
    chunk_times = struct.pack("<4q", ts_old, ts_new, ts_old + 500, ts_new - 100)
    conn2.execute("INSERT INTO chunks_with_embedding_metadatachunks01 VALUES (1, ?)", (chunk_types,))
    conn2.execute("INSERT INTO chunks_with_embedding_metadatachunks11 VALUES (1, ?)", (chunk_about,))
    conn2.execute("INSERT INTO chunks_with_embedding_metadatachunks14 VALUES (1, ?)", (chunk_times,))

    entries = [
        (1, 1, 0, "conv_dev", "研發架構群", "Alice,Bob"),
        (2, 1, 1, "conv_dev", "研發架構群", "Bob,Charlie"),
        (3, 1, 2, "conv_pm", "產品評審群", "Dana"),
        (4, 1, 3, "conv_ops", "運維值班群", "Eve"),
    ]
    for rid, cid, coff, cid_str, cname, senders in entries:
        conn2.execute("INSERT INTO chunks_with_embedding_rowids VALUES (?, NULL, ?, ?)", (rid, cid, coff))
        conn2.execute("INSERT INTO chunks_with_embedding_metadatatext00 VALUES (?, ?)", (rid, cid_str))
        conn2.execute("INSERT INTO chunks_with_embedding_metadatatext02 VALUES (?, ?)", (rid, cname))
        conn2.execute("INSERT INTO chunks_with_embedding_metadatatext08 VALUES (?, ?)", (rid, senders))
    conn2.commit()
    conn2.close()
    return prof_dir


class TestPlaintextLocalIndex(unittest.TestCase):
    def test_encrypted_db_strictly_rejected_and_plaintext_queries_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prof_dir = _build_synthetic_wecom_docs(root)
            idx = WeComPlaintextIndex(documents_root=root)

            # Encrypted DB is strictly rejected before sqlite3.connect()
            enc_db = prof_dir / "Messages1" / "Info.db"
            self.assertFalse(is_plaintext_sqlite(enc_db))
            with self.assertRaises(ValueError):
                with open_readonly_sqlite(enc_db):
                    pass

            self.assertTrue(idx.available())
            self.assertEqual(idx.discover_active_profile(), prof_dir.name)

            # Cached media search + traversal containment
            all_media = idx.find_cached_media(limit=20)
            self.assertEqual(len(all_media), 2)
            self.assertFalse(any("passwd" in m["path"] for m in all_media))

            pdfs = idx.find_cached_media(ext="pdf")
            self.assertEqual(len(pdfs), 1)
            self.assertEqual(pdfs[0]["filename"], "spec.pdf")

            # Exact file-card resolver with size tolerance
            approx = parse_human_size_bytes("1.1M")
            self.assertIsNotNone(approx)
            resolved = idx.resolve_cached_file("spec.pdf", approx_size_bytes=approx)
            self.assertIsNotNone(resolved)
            assert resolved is not None
            self.assertEqual(resolved["md5"], "md5_pdf")

            # Plaintext vec0 shadow conversation aggregation
            convs = idx.list_conversations(limit=10)
            self.assertEqual(len(convs), 3)
            self.assertEqual(convs[0]["conv_name"], "研發架構群")
            self.assertEqual(convs[0]["chunk_count"], 2)
            self.assertIn("Bob", convs[0]["senders_sample"])
            self.assertIn("Charlie", convs[0]["senders_sample"])

            filtered = idx.list_conversations(keyword="產品")
            self.assertEqual([c["conv_name"] for c in filtered], ["產品評審群"])

            st = idx.stats()
            self.assertTrue(st["available"])
            self.assertEqual(st["local_storage_index"]["records"], 3)
            self.assertEqual(st["ai_chunks_index"]["chunks"], 4)

    def test_mac_adapter_zero_ui_file_card_extraction_fast_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "docs"
            out_dir = Path(tmp) / "out"
            _build_synthetic_wecom_docs(root)

            # Construct WeComMacAdapter instance without touching live macOS AX / pgrep
            ad = WeComMacAdapter.__new__(WeComMacAdapter)
            ad._local_index = WeComPlaintextIndex(documents_root=root)

            res = ad.extract_message_media(
                msg_index=3,
                out_dir=str(out_dir),
                expected_content="[檔案] spec.pdf (1.1M)",
            )
            self.assertEqual(res["source"], "local_storage_index")
            self.assertEqual(res["kind"], "file")
            self.assertEqual(res["filename"], "spec.pdf")
            self.assertTrue(Path(res["path"]).is_file())
            self.assertGreater(res["size_bytes"], 1_000_000)


class TestShadowIncrementalAndLockFreeCQRS(unittest.TestCase):
    def test_incremental_ok_append_preserves_fts5_and_transcripts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ShadowStore(db_path=Path(tmp) / "inc.db")
            try:
                initial = [
                    ChatMessage(index=i, msg_type="text", content=f"history item {i}", sender="Alice", time="09:00", is_self=False)
                    for i in range(6)
                ]
                initial.append(ChatMessage(index=6, msg_type="voice", content="[語音 3秒]", sender="Bob", time="09:10", is_self=False))
                store.replace_chat_messages("Dev", initial, mark_clean=True)
                store.save_transcript("Dev", 6, "專案進度正常")
                self.assertEqual(store.stats()["full_rewrites"], 1)
                self.assertEqual(store.stats()["incremental_appends"], 0)

                # Pure tail append (overlapping slice [4..6] + 2 brand-new rows [7..8])
                tail = initial[4:] + [
                    ChatMessage(index=7, msg_type="text", content="fresh delta seven", sender="Alice", time="09:20", is_self=False),
                    ChatMessage(index=8, msg_type="text", content="fresh delta eight", sender="Bob", time="09:21", is_self=False),
                ]
                new_rows = store.replace_chat_messages("Dev", tail, mark_clean=True)
                self.assertEqual([m["content"] for m in new_rows], ["fresh delta seven", "fresh delta eight"])
                # Must have used O(k) incremental append instead of DELETE + full rewrite!
                self.assertEqual(store.stats()["incremental_appends"], 1)
                self.assertEqual(store.stats()["full_rewrites"], 1)

                all_msgs = store.get_messages("Dev", limit=20)
                self.assertEqual(len(all_msgs), 9)
                self.assertEqual(all_msgs[6].get("_transcript"), "專案進度正常")
                # FTS5 indexes both old and incrementally appended rows
                self.assertEqual(len(store.search_messages("專案進度正常")), 1)
                self.assertEqual(len(store.search_messages("fresh delta eight")), 1)
                self.assertEqual(len(store.search_messages("history item 0")), 1)

                # Mutating reaction on an existing overlapping row falls back cleanly to full rewrite
                mutated = list(tail)
                mutated[-1] = ChatMessage(
                    index=8,
                    msg_type="text",
                    content="fresh delta eight",
                    sender="Bob",
                    time="09:21",
                    is_self=False,
                    reactions=[{"label": "👍 1"}],
                )
                mutated.append(ChatMessage(index=9, msg_type="text", content="after react", sender="Alice", time="09:22", is_self=False))
                store.replace_chat_messages("Dev", mutated, mark_clean=True)
                self.assertEqual(store.stats()["full_rewrites"], 2)
                after = store.get_messages("Dev", limit=20)
                self.assertEqual(after[8]["reactions"], [{"label": "👍 1"}])
            finally:
                store.close()

    def test_lockfree_auto_reads_list_since_cache_and_adaptive_heartbeat(self) -> None:
        adapter = MockAdapter()
        now = datetime.now()
        old_day = (now - timedelta(days=10)).strftime("%Y/%m/%d %H:%M")
        recent_day = now.strftime("%H:%M")
        adapter._messages["文件传输助手"] = [
            ChatMessage(index=0, msg_type="text", content="ten days ago", sender="Alice", time=old_day, is_self=False),
            ChatMessage(index=1, msg_type="text", content="today summary point", sender="Bob", time=recent_day, is_self=False),
        ]
        adapter._sessions = [
            ChatSession(index=0, name="文件传输助手", preview="today summary point", time=recent_day, unread="2"),
            ChatSession(index=1, name="靜音群", preview="[3条] ping", time=recent_day, unread="•"),
            ChatSession(index=2, name="已讀群", preview="ok", time=recent_day, unread=""),
        ]

        call_counts = {"list_sessions": 0, "list_unread": 0, "get_messages": 0}
        orig_ls = adapter.list_sessions
        orig_lu = adapter.list_unread_sessions
        orig_gm = adapter.get_messages

        def counted_ls(*a: Any, **kw: Any) -> Any:
            call_counts["list_sessions"] += 1
            return orig_ls(*a, **kw)

        def counted_lu(*a: Any, **kw: Any) -> Any:
            call_counts["list_unread"] += 1
            return orig_lu(*a, **kw)

        def counted_gm(*a: Any, **kw: Any) -> Any:
            call_counts["get_messages"] += 1
            return orig_gm(*a, **kw)

        adapter.list_sessions = counted_ls  # type: ignore[method-assign]
        adapter.list_unread_sessions = counted_lu  # type: ignore[method-assign]
        adapter.get_messages = counted_gm  # type: ignore[method-assign]

        bus = CommandBus(adapter)
        mtime = {"val": 500}
        bus.enable_shadow(
            db_path=":memory:",
            start_syncer=True,
            mtime_probe=lambda: mtime["val"],
            wakeup_poll_s=0.02,
            heartbeat_s=0.05,
            quiet_heartbeat_s=4.0,
        )
        assert bus.shadow is not None and bus.syncer is not None
        try:
            # Wait for initial warm sync
            deadline = time.time() + 2.0
            while bus.syncer._sync_count < 1 and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(bus.syncer._sync_count, 1)

            # Verify adaptive quiet heartbeat skips redundant idle AX polls while mtime is unchanged
            time.sleep(0.18)
            self.assertEqual(bus.syncer._sync_count, 1)
            self.assertGreaterEqual(bus.syncer._ax_heartbeat_skipped, 1)

            snap_counts = dict(call_counts)

            # Hold bus._exec_lock in another thread -> ALL clean `freshness="auto"` reads MUST still finish
            # lock-free in <150ms with ZERO additional adapter/AX calls!
            held = threading.Event()
            release = threading.Event()

            def hold() -> None:
                with bus._exec_lock:
                    held.set()
                    release.wait(timeout=3.0)

            holder = threading.Thread(target=hold, daemon=True)
            holder.start()
            self.assertTrue(held.wait(timeout=2.0))
            try:
                t0 = time.perf_counter()
                r_sess = bus.execute("session.list", {"limit": 10, "freshness": "auto"})
                r_unr = bus.execute("session.unread.list", {"limit": 10, "include_muted": False, "freshness": "auto"})
                r_msg = bus.execute("message.list", {"limit": 10, "freshness": "auto"})
                r_since = bus.execute("message.list_since", {"target": "文件传输助手", "days": 7, "freshness": "auto"})
                elapsed = time.perf_counter() - t0

                self.assertLess(elapsed, 0.25, f"Lock-free auto reads blocked behind _exec_lock for {elapsed:.2f}s")
                self.assertTrue(r_sess["ok"])
                self.assertTrue(r_unr["ok"])
                self.assertEqual([s["name"] for s in r_unr["data"]], ["文件传输助手"])
                self.assertTrue(r_msg["ok"])
                self.assertEqual(r_msg["data"]["source"], "shadow-fresh")
                self.assertTrue(r_since["ok"])
                self.assertEqual(r_since["data"]["source"], "shadow-fresh")
                self.assertEqual(r_since["data"]["pages_scrolled"], 0)
                self.assertEqual([m["content"] for m in r_since["data"]["messages"]], ["today summary point"])
                # Zero adapter calls occurred during all 4 reads!
                self.assertEqual(call_counts, snap_counts)
                self.assertGreaterEqual(bus.shadow.stats()["cache_hits"], 4)
            finally:
                release.set()
                holder.join(timeout=2.0)

            # Bumping mtime immediately wakes syncer without waiting for quiet_heartbeat_s
            mtime["val"] = 600
            deadline = time.time() + 2.0
            while bus.syncer._sync_count < 2 and time.time() < deadline:
                time.sleep(0.02)
            self.assertGreaterEqual(bus.syncer._sync_count, 2)
        finally:
            bus.close_shadow()

    def test_http_plaintext_index_endpoints_and_shadow_search_enrichment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "docs"
            _build_synthetic_wecom_docs(root)
            idx = WeComPlaintextIndex(documents_root=root)

            class IndexedMockAdapter(MockAdapter):
                def plaintext_index_stats(self) -> Dict[str, Any]:
                    return idx.stats()

                def search_plaintext_conversations(self, keyword: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
                    return idx.list_conversations(keyword=keyword, limit=limit)

                def find_cached_media(self, **kwargs: Any) -> List[Dict[str, Any]]:
                    return idx.find_cached_media(**kwargs)

            ad = IndexedMockAdapter()
            bus = CommandBus(ad)
            bus.enable_shadow(db_path=Path(tmp) / "shadow.db", start_syncer=False)
            try:
                st = bus.execute("shadow.status", {})
                self.assertTrue(st["ok"])
                self.assertTrue(st["data"]["plaintext_index"]["available"])

                sr = bus.execute("shadow.search", {"query": "研發架構"})
                self.assertTrue(sr["ok"])
                self.assertEqual(sr["data"]["indexed_conversations"][0]["conv_name"], "研發架構群")

                srv = http_server.create_http_server(bus, host="127.0.0.1", port=0, enable_web_ui=False)
                port = srv.server_address[1]
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    base = f"http://127.0.0.1:{port}"
                    with urllib.request.urlopen(f"{base}/api/shadow/index/conversations?q={urllib.request.quote('研發')}", timeout=3.0) as r:
                        cv = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(cv["ok"])
                    self.assertEqual(cv["data"]["count"], 1)
                    self.assertEqual(cv["data"]["conversations"][0]["conv_name"], "研發架構群")

                    with urllib.request.urlopen(f"{base}/api/shadow/index/media?ext=pdf", timeout=3.0) as r:
                        md = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(md["ok"])
                    self.assertEqual(md["data"]["count"], 1)
                    self.assertEqual(md["data"]["media"][0]["filename"], "spec.pdf")
                finally:
                    srv.shutdown()
                    srv.server_close()
                    t.join(timeout=2.0)
            finally:
                bus.close_shadow()


class TestGenericBackgroundActions(unittest.TestCase):
    def test_mp4_duration_video_cache_wait_and_strict_silent_extract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "docs"
            out_dir = Path(tmp) / "out"
            prof_dir = _build_synthetic_wecom_docs(root)
            idx = WeComPlaintextIndex(documents_root=root)

            # Write a minimal valid 84.0s MP4 into Caches/Videos/2026-12/hash/
            vid_dir = prof_dir / "Caches" / "Videos" / "2026-12" / "deadbeef"
            vid_dir.mkdir(parents=True, exist_ok=True)
            vid_file = vid_dir / "clip_84s.mov"
            vid_file.write_bytes(_make_minimal_mp4(84.0))

            self.assertEqual(parse_bubble_duration_seconds("[影片 01:24]"), 84.0)
            self.assertEqual(parse_bubble_duration_seconds("[视频 00:15]"), 15.0)
            self.assertAlmostEqual(mp4_duration_seconds(vid_file) or 0.0, 84.0, places=2)

            # WeComMacAdapter zero-mouse video bubble extraction via duration matching
            mac_ad = WeComMacAdapter.__new__(WeComMacAdapter)
            mac_ad._local_index = idx
            hit = mac_ad.extract_message_media(
                msg_index=5,
                out_dir=str(out_dir),
                expected_content="[影片 01:24]",
                allow_ui_fallback=False,
            )
            self.assertEqual(hit["source"], "local_video_cache")
            self.assertEqual(hit["kind"], "video")
            self.assertAlmostEqual(hit["duration_seconds"], 84.0, places=1)
            self.assertTrue(Path(hit["path"]).is_file())

            # Strict silent miss raises CACHE_MISS_NO_UI without touching AX
            with self.assertRaises(IMAdapterError) as ctx:
                mac_ad.extract_message_media(
                    msg_index=5,
                    out_dir=str(out_dir),
                    expected_content="[影片 09:59]",
                    allow_ui_fallback=False,
                )
            self.assertEqual(ctx.exception.code, "CACHE_MISS_NO_UI")

            # Generic CommandBus actions: media.cache.list, media.cache.wait (non-blocking), index.conversations.list
            class CacheMockAdapter(MockAdapter):
                def search_plaintext_conversations(self, keyword: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
                    return idx.list_conversations(keyword=keyword, limit=limit)

                def find_cached_media(self, **kwargs: Any) -> List[Dict[str, Any]]:
                    return idx.find_cached_media(**kwargs)

                def wait_for_cached_media(self, **kwargs: Any) -> Dict[str, Any]:
                    return idx.wait_for_cached_media(**kwargs)

            bus = CommandBus(CacheMockAdapter())

            # Hold _exec_lock in another thread -> ALL 3 read actions MUST still succeed lock-free!
            held = threading.Event()
            release = threading.Event()

            def hold_lock() -> None:
                with bus._exec_lock:
                    held.set()
                    release.wait(timeout=3.0)

            holder = threading.Thread(target=hold_lock, daemon=True)
            holder.start()
            self.assertTrue(held.wait(timeout=2.0))
            try:
                r_list = bus.execute("media.cache.list", {"media_types": ["video"], "include_duration": True, "limit": 10})
                self.assertTrue(r_list["ok"])
                self.assertTrue(any(m.get("filename") == "clip_84s.mov" and abs((m.get("duration_seconds") or 0) - 84.0) < 0.5 for m in r_list["data"]["media"]))

                r_conv = bus.execute("index.conversations.list", {"keyword": "研發", "limit": 10})
                self.assertTrue(r_conv["ok"])
                self.assertEqual(r_conv["data"]["conversations"][0]["conv_name"], "研發架構群")

                # Async arrival into Caches/Videos -> media.cache.wait picks it up, verifies stability & copies out!
                t_start = time.time()

                def drop_video_later() -> None:
                    time.sleep(0.08)
                    late_dir = prof_dir / "Caches" / "Videos" / "2026-12" / "feedface"
                    late_dir.mkdir(parents=True, exist_ok=True)
                    (late_dir / "late_33s.mov").write_bytes(_make_minimal_mp4(33.0))

                writer = threading.Thread(target=drop_video_later, daemon=True)
                writer.start()
                r_wait = bus.execute(
                    "media.cache.wait",
                    {
                        "media_types": ["video"],
                        "since_ts": t_start - 1.0,
                        "duration_seconds": 33.0,
                        "wait_seconds": 3.0,
                        "poll_interval": 0.05,
                        "stable_seconds": 0.05,
                        "copy_to_dir": str(out_dir / "inbox"),
                    },
                )
                writer.join(timeout=2.0)
                self.assertTrue(r_wait["ok"])
                self.assertTrue(r_wait["data"]["found"])
                self.assertTrue(r_wait["data"]["media"]["copied"])
                self.assertTrue(Path(r_wait["data"]["media"]["path"]).is_file())
            finally:
                release.set()
                holder.join(timeout=2.0)

    def test_notify_webhook_send_and_silent_message_send_options(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer

        received: List[Dict[str, Any]] = []

        class WebhookSink(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append({"path": self.path, "body": body})
                resp = json.dumps({"errcode": 0, "errmsg": "ok"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        sink = HTTPServer(("127.0.0.1", 0), WebhookSink)
        port = sink.server_address[1]
        t = threading.Thread(target=sink.serve_forever, daemon=True)
        t.start()
        try:
            wh_url = f"http://127.0.0.1:{port}/cgi-bin/webhook/send?key=secret-demo-token"
            pol = PolicyEngine(
                PolicyConfig(
                    allowed_write_targets={"文件传输助手"},
                    webhooks={"self": wh_url},
                )
            )
            ad = MockAdapter()
            bus = CommandBus(ad, policy=pol)

            # 1. Dry-run masks secret query key & never hits network
            r_dry = bus.execute("notify.webhook.send", {"target": "self", "content": "**摘要**", "dry_run": True})
            self.assertTrue(r_dry["ok"])
            self.assertTrue(r_dry["data"]["dry_run"])
            self.assertNotIn("secret-demo-token", r_dry["data"]["endpoint"])
            self.assertEqual(len(received), 0)

            # 2. Live POST via alias 'self' formats WeCom markdown payload & runs lock-free!
            r_live = bus.execute("notify.webhook.send", {"target": "self", "content": "**重點**：已完成", "msg_type": "markdown"})
            self.assertTrue(r_live["ok"])
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]["body"], {"msgtype": "markdown", "markdown": {"content": "**重點**：已完成"}})

            # 3. Non-HTTPS remote URL rejected
            r_bad = bus.execute("notify.webhook.send", {"webhook_url": "http://example.com/hook", "content": "hi"})
            self.assertFalse(r_bad["ok"])
            self.assertEqual(r_bad["error"]["code"], "INVALID_PARAMS")

            # 4. Read-only policy blocks live webhook
            bus_ro = CommandBus(ad, policy=PolicyEngine(PolicyConfig(allow_external_write=False, webhooks={"self": wh_url})))
            r_ro = bus_ro.execute("notify.webhook.send", {"target": "self", "content": "hi"})
            self.assertFalse(r_ro["ok"])
            self.assertEqual(r_ro["error"]["code"], "POLICY_BLOCKED")

            # 5. message.send with restore_chat=True & wait_idle_seconds restores previous chat cleanly
            ad.switch_chat("研發測試群")
            ad.user_idle_seconds = lambda: 10.0  # type: ignore[method-assign]
            r_send = bus.execute(
                "message.send",
                {"target": "文件传输助手", "content": "quiet delivery", "restore_chat": True, "wait_idle_seconds": 1.0},
            )
            self.assertTrue(r_send["ok"])
            self.assertEqual(ad.get_current_chat(), "研發測試群")
            self.assertEqual(ad._messages["文件传输助手"][-1].content, "quiet delivery")
        finally:
            sink.shutdown()
            sink.server_close()
            t.join(timeout=2.0)


class TestMultiVideoAndBurstGenericActions(unittest.TestCase):
    def test_burst_and_out_of_order_videos_zero_loss_with_cursor_seq_and_media_ready(self) -> None:
        """Rapid burst + slow large video finishing after fast small videos -> 0 loss, 0 duplicates, FIFO order."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "docs"
            out_dir = Path(tmp) / "out"
            prof_dir = _build_synthetic_wecom_docs(root)
            idx = WeComPlaintextIndex(documents_root=root)

            vid_base = prof_dir / "Caches" / "Videos" / "2026-12"
            (vid_base / "h0").mkdir(parents=True, exist_ok=True)
            old_v = vid_base / "h0" / "old_baseline.mp4"
            old_v.write_bytes(_make_minimal_mp4(10.0))
            old_mtime = time.time() - 120.0
            os.utime(old_v, (old_mtime, old_mtime))

            class BurstAdapter(MockAdapter):
                @property
                def adapter_id(self) -> str:
                    return "wecom_mac"

                def find_cached_media(self, **kwargs: Any) -> List[Dict[str, Any]]:
                    return idx.find_cached_media(**kwargs)

                def wait_for_cached_media(self, **kwargs: Any) -> Dict[str, Any]:
                    return idx.wait_for_cached_media(**kwargs)

            bus = CommandBus(BurstAdapter())
            bus.enable_shadow(db_path=Path(tmp) / "shadow.db", start_syncer=False)
            try:
                # 1. Snapshot baseline cursor (indexes old_baseline.mp4, returns latest_cursor_seq)
                snap = bus.execute("media.cache.list", {"media_types": ["video"], "limit": 10})
                self.assertTrue(snap["ok"])
                base_cursor = int(snap["data"]["latest_cursor_seq"])
                self.assertGreaterEqual(base_cursor, 1)

                # 2. Simulate rapid burst + out-of-order completion:
                #    - large_45s.mp4 starts writing incomplete header first, finishes 0.25s later
                #    - small_a_12s.mp4 & small_b_12s.mp4 land 20ms apart and finish immediately!
                for sub in ("h1", "h2", "h3"):
                    (vid_base / sub).mkdir(parents=True, exist_ok=True)
                large_p = vid_base / "h1" / "large_45s.mp4"
                small_a = vid_base / "h2" / "small_a_12s.mp4"
                small_b = vid_base / "h3" / "small_b_12s.mp4"

                # Partial write of large_45s (invalid/incomplete header while downloading)
                large_p.write_bytes(b"\x00\x00\x00\x04PART")
                small_a.write_bytes(_make_minimal_mp4(12.0))
                time.sleep(0.03)
                small_b.write_bytes(_make_minimal_mp4(12.0))

                def finish_large_later() -> None:
                    time.sleep(0.28)
                    large_p.write_bytes(_make_minimal_mp4(45.0) + b"\x00" * 2048)

                w = threading.Thread(target=finish_large_later, daemon=True)
                w.start()

                # First batch wait collects both stabilized small videos FIFO while tracking large_45s as inflight!
                ev_seq_before = bus.events.current_seq
                r1 = bus.execute(
                    "media.cache.wait",
                    {
                        "media_types": ["video"],
                        "cursor_seq": base_cursor,
                        "max_items": 10,
                        "wait_seconds": 2.0,
                        "poll_interval": 0.05,
                        "stable_seconds": 0.08,
                        "settle_window_seconds": 0.12,
                        "copy_to_dir": str(out_dir),
                    },
                )
                self.assertTrue(r1["ok"])
                self.assertTrue(r1["data"]["found"])
                got1 = [Path(it["source_path"]).name for it in r1["data"]["items"]]
                self.assertEqual(got1, ["small_a_12s.mp4", "small_b_12s.mp4"])
                self.assertGreaterEqual(r1["data"]["inflight_count"], 1)
                c1 = int(r1["data"]["next_cursor_seq"])
                self.assertGreater(c1, base_cursor)

                # Second batch wait using cursor_seq=c1 catches the slower large_45s.mp4 once it finishes!
                r2 = bus.execute(
                    "media.cache.wait",
                    {
                        "media_types": ["video"],
                        "cursor_seq": c1,
                        "max_items": 10,
                        "wait_seconds": 2.5,
                        "poll_interval": 0.05,
                        "stable_seconds": 0.08,
                        "copy_to_dir": str(out_dir),
                    },
                )
                w.join(timeout=2.0)
                self.assertTrue(r2["ok"])
                self.assertTrue(r2["data"]["found"])
                got2 = [Path(it["source_path"]).name for it in r2["data"]["items"]]
                self.assertEqual(got2, ["large_45s.mp4"])

                # Third wait with next cursor -> timeout (zero duplicates!)
                c2 = int(r2["data"]["next_cursor_seq"])
                r3 = bus.execute(
                    "media.cache.wait",
                    {"media_types": ["video"], "cursor_seq": c2, "max_items": 10, "wait_seconds": 0.1, "poll_interval": 0.05},
                )
                self.assertTrue(r3["ok"])
                self.assertFalse(r3["data"]["found"])

                # Verify EventBus received ALL 3 `media.ready` events!
                ev_res = bus.execute("event.poll", {"since_seq": ev_seq_before, "event_types": ["media.ready"], "limit": 20})
                self.assertTrue(ev_res["ok"])
                ready_names = [e["media"]["filename"] for e in ev_res["data"]["events"]]
                self.assertEqual(ready_names, ["small_a_12s.mp4", "small_b_12s.mp4", "large_45s.mp4"])
            finally:
                bus.close_shadow()

    def test_extract_media_batch_bijective_same_duration_videos_and_forward_bundle(self) -> None:
        """One chat with 3 videos (two identical 15s + one 42s) + 1 forwarded multi-video bundle -> 5 distinct files."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "docs"
            out_dir = Path(tmp) / "extracted"
            prof_dir = _build_synthetic_wecom_docs(root)
            idx = WeComPlaintextIndex(documents_root=root)

            vid_base = prof_dir / "Caches" / "Videos" / "2026-12"
            files_spec = [
                ("b1", "clip_15s_first.mp4", 15.0),
                ("b2", "clip_15s_second.mp4", 15.0),
                ("b3", "clip_42s_third.mp4", 42.0),
                ("b4", "fwd_vid_1.mp4", 20.0),
                ("b5", "fwd_vid_2.mp4", 25.0),
            ]
            t0 = time.time() - 5.0
            for i, (sub, fname, dur) in enumerate(files_spec):
                d = vid_base / sub
                d.mkdir(parents=True, exist_ok=True)
                p = d / fname
                p.write_bytes(_make_minimal_mp4(dur) + bytes([i]) * 2048)
                os.utime(p, (t0 + i * 0.1, t0 + i * 0.1))

            class BatchChatAdapter(MockAdapter):
                @property
                def adapter_id(self) -> str:
                    return "wecom_mac"

                def find_cached_media(self, **kwargs: Any) -> List[Dict[str, Any]]:
                    return idx.find_cached_media(**kwargs)

            ad = BatchChatAdapter()
            ad._sessions.append(ChatSession(index=len(ad._sessions), name="產品設計群", preview="[聊天記錄]", time="20:09"))
            ad._messages["產品設計群"] = [
                ChatMessage(index=0, msg_type="text", content="連發三條影片", sender="KE.S", is_self=False),
                ChatMessage(index=1, msg_type="video", content="[影片 00:15]", sender="KE.S", is_self=False),
                ChatMessage(index=2, msg_type="video", content="[影片 00:15]", sender="KE.S", is_self=False),
                ChatMessage(index=3, msg_type="video", content="[影片 00:42]", sender="KE.S", is_self=False),
                ChatMessage(
                    index=4,
                    msg_type="forward",
                    content="[聊天記錄] 客戶現場演示影片合集",
                    sender="KE.S",
                    is_self=False,
                    card={"kind": "forward", "title": "客戶現場演示影片合集", "lines": ["KE.S: [影片]", "KE.S: [影片]"]},
                ),
            ]

            bus = CommandBus(ad)
            bus.enable_shadow(db_path=Path(tmp) / "shadow.db", start_syncer=False)
            try:
                res = bus.execute(
                    "message.media.extract_batch",
                    {
                        "target": "產品設計群",
                        "since_msg_index": 0,
                        "msg_types": ["video", "forward"],
                        "expand_forward": True,
                        "since_ts": t0 - 1.0,
                        "wait_seconds": 0.5,
                        "stable_seconds": 0.0,
                        "allow_ui_fallback": False,
                        "out_dir": str(out_dir),
                    },
                )
                self.assertTrue(res["ok"])
                data = res["data"]
                self.assertEqual(data["matched_count"], 4)
                self.assertEqual(data["pending_count"], 0)
                self.assertEqual(data["last_msg_index"], 4)

                # Rows 1, 2, 3 must map 1-to-1 to THREE DISTINCT files without collision!
                by_row = {it["msg_index"]: it for it in data["items"]}
                src_1 = Path(by_row[1]["media"]["source_path"]).name
                src_2 = Path(by_row[2]["media"]["source_path"]).name
                src_3 = Path(by_row[3]["media"]["source_path"]).name
                self.assertEqual(src_1, "clip_15s_first.mp4")
                self.assertEqual(src_2, "clip_15s_second.mp4")
                self.assertEqual(src_3, "clip_42s_third.mp4")

                # Forwarded bundle row 4 expands to the remaining 2 videos!
                fwd_names = [Path(m["source_path"]).name for m in by_row[4]["media_items"]]
                self.assertEqual(fwd_names, ["fwd_vid_1.mp4", "fwd_vid_2.mp4"])

                # Flat FIFO `media_files` contains all 5 distinct extracted files on disk
                self.assertEqual(len(data["media_files"]), 5)
                self.assertEqual(len({m["source_path"] for m in data["media_files"]}), 5)
                for mf in data["media_files"]:
                    self.assertTrue(Path(mf["path"]).is_file())
            finally:
                bus.close_shadow()

    def test_shadow_diff_and_start_listening_handle_identical_burst_videos(self) -> None:
        """Consecutive identical `[影片 00:10]` messages across sliding window & same-minute unread bursts must never be dropped."""
        # 1. ShadowStore.replace_chat_messages with sliding window + identical consecutive videos
        store = ShadowStore(db_path=":memory:")
        try:
            initial = [
                {"index": 10, "msg_type": "text", "content": "開始發影片", "sender": "KE.S", "time": "20:09", "is_self": False},
                {"index": 11, "msg_type": "text", "content": "看下面", "sender": "KE.S", "time": "20:09", "is_self": False},
                {"index": 12, "msg_type": "video", "content": "[影片 00:10]", "sender": "KE.S", "time": "20:09", "is_self": False},
            ]
            store.replace_chat_messages("KE.S", initial)

            # Fixed 3-row sliding window shifts left by 2 as TWO MORE identical `[影片 00:10]` arrive (without index advance!)
            after_burst = [
                {"index": 10, "msg_type": "video", "content": "[影片 00:10]", "sender": "KE.S", "time": "20:09", "is_self": False},
                {"index": 11, "msg_type": "video", "content": "[影片 00:10]", "sender": "KE.S", "time": "20:09", "is_self": False},
                {"index": 12, "msg_type": "video", "content": "[影片 00:10]", "sender": "KE.S", "time": "20:09", "is_self": False},
            ]
            new_tail = store.replace_chat_messages("KE.S", after_burst)
            self.assertEqual(len(new_tail), 2, f"Expected both identical burst videos detected, got {new_tail}")
        finally:
            store.close()

        # 2. WeComMacAdapter.start_listening same-minute unread jump (`1 -> 3`) emits ALL newly arrived videos!
        ad = WeComMacAdapter.__new__(WeComMacAdapter)
        ad._ui_lock = threading.RLock()
        ad._listeners = {}
        ad._global_callback = None
        ad._listen_mode = "whitelist"
        ad._filter_mute = True
        ad._last_seen = {}
        ad._last_chat_tail = {}
        ad._stop_event = threading.Event()
        ad._listen_thread = None
        ad._listening = False

        poll_step = {"n": 0}
        events_seen: List[Any] = []

        def fake_list_sessions(limit: int = 40) -> List[ChatSession]:
            poll_step["n"] += 1
            if poll_step["n"] == 1:
                return [ChatSession(index=0, name="KE.S", preview="[视频]", time="20:09", unread="1")]
            # Same minute, same preview `[视频]`, unread jumped from 1 -> 3 (2 new burst videos!)
            return [ChatSession(index=0, name="KE.S", preview="[视频]", time="20:09", unread="3")]

        def fake_get_messages(limit: int = 15) -> List[ChatMessage]:
            return [
                ChatMessage(index=0, msg_type="video", content="[影片 00:10]", sender="KE.S", time="20:09", is_self=False),
                ChatMessage(index=1, msg_type="video", content="[影片 00:15]", sender="KE.S", time="20:09", is_self=False),
                ChatMessage(index=2, msg_type="video", content="[影片 00:20]", sender="KE.S", time="20:09", is_self=False),
            ]

        ad.list_sessions = fake_list_sessions  # type: ignore[method-assign]
        ad.get_current_chat = lambda: "KE.S"  # type: ignore[method-assign]
        ad.get_messages = fake_get_messages  # type: ignore[method-assign]
        ad._is_user_actively_in_wecom = lambda idle_threshold_s=3.0: False  # type: ignore[method-assign]

        ad.add_listener("KE.S", lambda ev: events_seen.append(ev))
        ad.start_listening(interval=0.03)
        try:
            deadline = time.time() + 1.5
            while len(events_seen) < 2 and time.time() < deadline:
                time.sleep(0.02)
        finally:
            ad.stop_listening()

        self.assertEqual([e.message.content for e in events_seen], ["[影片 00:15]", "[影片 00:20]"])

    def test_mcp_initialize_includes_burst_and_batch_instructions(self) -> None:
        from wecom_agent.transports.mcp_server import MCPStdioServer

        srv = MCPStdioServer(adapter_name="mock", daemon_url=None)
        init_resp = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init_resp is not None
        instr = init_resp["result"].get("instructions", "")
        self.assertIn("wecom_extract_media_batch", instr)
        self.assertIn("wecom_wait_cached_media", instr)
        self.assertIn("media.ready", instr)

        list_resp = srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert list_resp is not None
        names = [t["name"] for t in list_resp["result"]["tools"]]
        self.assertEqual(len(names), 53)
        self.assertIn("wecom_extract_media_batch", names)

    def test_bijective_matching_prefers_recent_files_in_historical_pool(self) -> None:
        from wecom_agent.adapters.wecom_mac.local_index import match_media_bijective

        # Multi-hour historical cache pool: recent videos must win over stale equal-duration files
        cands = [
            {"kind": "video", "path": f"/cache/old_{k}.mov", "duration_seconds": 77.5 if k == 2 else 30.0 + k, "mtime_ts": 1000.0 + k}
            for k in range(20)
        ] + [
            {"kind": "video", "path": "/cache/recent_v1.mov", "duration_seconds": 77.3, "mtime_ts": 9001.0},
            {"kind": "video", "path": "/cache/recent_v2.mov", "duration_seconds": 602.9, "mtime_ts": 9002.0},
        ]
        specs = [
            {"kind": "video", "duration_seconds": 77.0},
            {"kind": "video", "duration_seconds": 602.0},
        ]
        matched = match_media_bijective(specs, cands, duration_tolerance=3.5)
        self.assertEqual(matched[0]["path"], "/cache/recent_v1.mov")
        self.assertEqual(matched[1]["path"], "/cache/recent_v2.mov")

    def test_bijective_matching_enforces_causal_msg_ts_and_preferred_since_ts(self) -> None:
        from wecom_agent.adapters.wecom_mac.local_index import match_media_bijective

        # Stale video cached hours BEFORE the message was sent must be strictly rejected
        msg_ts = 1_798_300_000.0
        stale_cands = [
            {"kind": "video", "path": "/cache/other_chat_hours_earlier.mov", "duration_seconds": 40.3, "mtime_ts": msg_ts - 36000.0},
            {"kind": "video", "path": "/cache/other_chat_earlier.mov", "duration_seconds": 62.2, "mtime_ts": msg_ts - 18000.0},
        ]
        specs = [
            {"kind": "video", "duration_seconds": 64.0, "msg_ts": msg_ts},
            {"kind": "video", "duration_seconds": 39.0, "msg_ts": msg_ts},
        ]
        self.assertEqual(match_media_bijective(specs, stale_cands, duration_tolerance=3.5), {})

        # When both a pre-switch causal candidate and a post-switch fresh download exist, post-switch wins
        open_ts = msg_ts + 7200.0
        mixed_cands = [
            {"kind": "video", "path": "/cache/other_chat_same_night.mov", "duration_seconds": 39.0, "mtime_ts": msg_ts + 60.0},
            {"kind": "video", "path": "/cache/fresh_post_switch.mov", "duration_seconds": 39.4, "mtime_ts": open_ts + 2.0},
        ]
        matched = match_media_bijective(
            [{"kind": "video", "duration_seconds": 39.0, "msg_ts": msg_ts}],
            mixed_cands,
            duration_tolerance=1.5,
            preferred_since_ts=open_ts,
        )
        self.assertEqual(matched[0]["path"], "/cache/fresh_post_switch.mov")

        # When both candidates predate open_ts (user already opened chat earlier), prefer the one cached right after msg_ts
        pre_only_cands = [
            {"kind": "video", "path": "/cache/opened_right_after_msg.mov", "duration_seconds": 39.0, "mtime_ts": msg_ts + 60.0},
            {"kind": "video", "path": "/cache/other_chat_hours_later.mov", "duration_seconds": 39.0, "mtime_ts": msg_ts + 18000.0},
        ]
        matched_pre = match_media_bijective(
            [{"kind": "video", "duration_seconds": 39.0, "msg_ts": msg_ts}],
            pre_only_cands,
            duration_tolerance=1.5,
            preferred_since_ts=msg_ts + 21600.0,
        )
        self.assertEqual(matched_pre[0]["path"], "/cache/opened_right_after_msg.mov")

    def test_extract_media_batch_waits_for_inflight_and_rejects_pre_message_stale_cache(self) -> None:
        """Stale pre-message videos from other chats must never hijack a batch while real downloads finish."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "docs"
            out_dir = Path(tmp) / "extracted"
            prof_dir = _build_synthetic_wecom_docs(root)
            idx = WeComPlaintextIndex(documents_root=root)

            vid_base = prof_dir / "Caches" / "Videos" / "2026-12"
            now_dt = datetime.now()
            msg_dt = (now_dt - timedelta(minutes=15)).replace(second=0, microsecond=0)
            msg_time_str = msg_dt.strftime("%H:%M")

            # Stale video cached 3 hours BEFORE the message was sent (similar duration)
            stale_dir = vid_base / "stale1"
            stale_dir.mkdir(parents=True, exist_ok=True)
            stale_p = stale_dir / "other_chat_40s.mov"
            stale_p.write_bytes(_make_minimal_mp4(40.3))
            stale_mt = msg_dt.timestamp() - 10800.0
            os.utime(stale_p, (stale_mt, stale_mt))

            # Another chat's video cached AFTER msg_dt but BEFORE we opened this chat
            pre_open_dir = vid_base / "preopen1"
            pre_open_dir.mkdir(parents=True, exist_ok=True)
            pre_open_p = pre_open_dir / "other_chat_same_dur.mov"
            pre_open_p.write_bytes(_make_minimal_mp4(39.0) + b"\x11" * 1024)
            pre_open_mt = msg_dt.timestamp() + 30.0
            os.utime(pre_open_p, (pre_open_mt, pre_open_mt))

            class RaceChatAdapter(MockAdapter):
                @property
                def adapter_id(self) -> str:
                    return "wecom_mac"

                def find_cached_media(self, **kwargs: Any) -> List[Dict[str, Any]]:
                    return idx.find_cached_media(**kwargs)

            ad = RaceChatAdapter()
            ad._sessions.append(ChatSession(index=len(ad._sessions), name="目標群組", preview="[影片]", time=msg_time_str))
            ad._messages["目標群組"] = [
                ChatMessage(index=10, msg_type="video", content="[影片 01:04]", sender="Alice", time=msg_time_str, is_self=False),
                ChatMessage(index=11, msg_type="video", content="[影片 00:39]", sender="Alice", time="", is_self=False),
            ]

            bus = CommandBus(ad)
            bus.enable_shadow(db_path=Path(tmp) / "shadow.db", start_syncer=False)
            try:
                open_ts = time.time() - 0.1

                def finish_real_downloads() -> None:
                    time.sleep(0.18)
                    d1 = vid_base / "real1"
                    d2 = vid_base / "real2"
                    d1.mkdir(parents=True, exist_ok=True)
                    d2.mkdir(parents=True, exist_ok=True)
                    (d1 / "real_64s.mov").write_bytes(_make_minimal_mp4(63.96) + b"\x22" * 2048)
                    (d2 / "real_39s.mov").write_bytes(_make_minimal_mp4(39.0) + b"\x33" * 2048)

                t = threading.Thread(target=finish_real_downloads, daemon=True)
                t.start()

                res = bus.execute(
                    "message.media.extract_batch",
                    {
                        "target": "目標群組",
                        "msg_indices": [10, 11],
                        "msg_types": ["video"],
                        "preferred_since_ts": open_ts,
                        "wait_seconds": 2.5,
                        "settle_seconds": 0.6,
                        "poll_interval": 0.05,
                        "stable_seconds": 0.08,
                        "duration_tolerance": 1.2,
                        "allow_ui_fallback": False,
                        "out_dir": str(out_dir),
                    },
                )
                t.join(timeout=2.0)
                self.assertTrue(res["ok"])
                by_row = {it["msg_index"]: it for it in res["data"]["items"]}
                self.assertEqual(Path(by_row[10]["media"]["source_path"]).name, "real_64s.mov")
                self.assertEqual(Path(by_row[11]["media"]["source_path"]).name, "real_39s.mov")
            finally:
                bus.close_shadow()


if __name__ == "__main__":
    unittest.main()
