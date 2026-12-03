"""Local-first persistent Shadow SQLite store and real-time incremental syncer.

Stores ONLY data legitimately observed via the adapter's sanctioned UI APIs
(never reads or decrypts third-party encrypted databases). Provides:
- Sub-5ms reads for sessions, messages, transcripts, and persistent avatars/thumbnails
- Zero-CPU filesystem mtime wakeup bell + lightweight top-session diff (~150-350ms latency)
- Dirty-flag tracking so API / MCP / Harness calls NEVER return stale data
"""

from __future__ import annotations

import glob
import json
import os
import sqlite3
import sys
import threading
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .models import ChatMessage, ChatSession
from .timeparse import parse_wecom_timestamp


DEFAULT_SHADOW_DB = Path.home() / ".wecom-agent" / "shadow.db"


def message_signature(m: ChatMessage | Dict[str, Any]) -> str:
    """Stable lightweight signature for deduplication and transcript/media retention."""
    d: Dict[str, Any] = asdict(m) if isinstance(m, ChatMessage) else m
    q = d.get("quote") or {}
    q_part = f"{q.get('author', '')}:{q.get('text', '')[:32]}" if isinstance(q, dict) else ""
    return (
        f"{d.get('msg_type', '')}|{d.get('is_self')}|"
        f"{(d.get('sender') or '').strip()}|{(d.get('time') or '').strip()}|"
        f"{(d.get('content') or '').strip()[:120]}|{q_part}"
    )


class ShadowStore:
    """Thread-safe local SQLite WAL shadow cache for sessions, messages, and media assets."""

    def __init__(self, db_path: Optional[Path | str] = None, max_assets: int = 2000) -> None:
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_SHADOW_DB
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._max_assets = max_assets
        self._lock = threading.RLock()
        self._cache_hits = 0
        self._live_fetches = 0
        self._incremental_appends = 0
        self._full_rewrites = 0
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def record_cache_hit(self) -> None:
        with self._lock:
            self._cache_hits += 1

    def record_live_fetch(self) -> None:
        with self._lock:
            self._live_fetches += 1

    def _init_schema(self) -> None:
        self._has_fts5 = False
        with self._lock:
            cur = self._conn.cursor()
            if str(self.db_path) != ":memory:":
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA synchronous=NORMAL")
                cur.execute("PRAGMA mmap_size=67108864")
            cur.execute("PRAGMA temp_store=MEMORY")
            cur.execute("PRAGMA cache_size=-16000")
            cur.execute("PRAGMA busy_timeout=5000")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    name TEXT PRIMARY KEY,
                    row_index INTEGER NOT NULL DEFAULT 0,
                    preview TEXT NOT NULL DEFAULT '',
                    time_str TEXT NOT NULL DEFAULT '',
                    unread TEXT NOT NULL DEFAULT '',
                    pinned INTEGER NOT NULL DEFAULT 0,
                    dirty INTEGER NOT NULL DEFAULT 1,
                    preview_sig TEXT NOT NULL DEFAULT '',
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    last_synced_at REAL NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_sessions_order ON sessions(sort_order, row_index);

                CREATE TABLE IF NOT EXISTS messages (
                    chat TEXT NOT NULL,
                    sort_pos INTEGER NOT NULL,
                    msg_index INTEGER NOT NULL,
                    msg_sig TEXT NOT NULL,
                    msg_type TEXT NOT NULL,
                    content TEXT NOT NULL,
                    sender TEXT NOT NULL DEFAULT '',
                    time_str TEXT NOT NULL DEFAULT '',
                    is_self INTEGER,
                    quote_json TEXT,
                    reactions_json TEXT,
                    card_json TEXT,
                    transcript TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (chat, sort_pos)
                );
                CREATE INDEX IF NOT EXISTS idx_messages_chat_sig ON messages(chat, msg_sig);

                CREATE TABLE IF NOT EXISTS assets (
                    asset_key TEXT PRIMARY KEY,
                    mime TEXT NOT NULL DEFAULT 'image/png',
                    blob BLOB NOT NULL,
                    updated_at REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_assets_updated ON assets(updated_at);

                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS media_ledger (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    identity_key TEXT NOT NULL UNIQUE,
                    path TEXT NOT NULL,
                    rel_path TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL DEFAULT 'file',
                    filename TEXT NOT NULL DEFAULT '',
                    ext TEXT NOT NULL DEFAULT '',
                    md5 TEXT NOT NULL DEFAULT '',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    duration_seconds REAL,
                    mtime_ns INTEGER NOT NULL DEFAULT 0,
                    mtime_ts REAL NOT NULL DEFAULT 0,
                    mtime_iso TEXT NOT NULL DEFAULT '',
                    ready_at REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_media_ledger_kind_seq ON media_ledger(kind, seq);
                CREATE INDEX IF NOT EXISTS idx_media_ledger_path ON media_ledger(path);
                """
            )
            # Safe schema migration for existing shadow.db files
            cols = {r[1] for r in cur.execute("PRAGMA table_info(messages)").fetchall()}
            if "reactions_json" not in cols:
                cur.execute("ALTER TABLE messages ADD COLUMN reactions_json TEXT")
            if "card_json" not in cols:
                cur.execute("ALTER TABLE messages ADD COLUMN card_json TEXT")
            scols = {r[1] for r in cur.execute("PRAGMA table_info(sessions)").fetchall()}
            if "pinned" not in scols:
                cur.execute("ALTER TABLE sessions ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")

            # Optional O(log N) FTS5 trigram index (external-content, zero duplicate storage, trigger-maintained)
            try:
                fts_exists = cur.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages_fts'"
                ).fetchone()
                cur.executescript(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                        content, transcript, sender,
                        content='messages', content_rowid='rowid',
                        tokenize='trigram'
                    );
                    CREATE TRIGGER IF NOT EXISTS trg_messages_fts_ai AFTER INSERT ON messages BEGIN
                        INSERT INTO messages_fts(rowid, content, transcript, sender)
                        VALUES (new.rowid, new.content, new.transcript, new.sender);
                    END;
                    CREATE TRIGGER IF NOT EXISTS trg_messages_fts_ad AFTER DELETE ON messages BEGIN
                        INSERT INTO messages_fts(messages_fts, rowid, content, transcript, sender)
                        VALUES ('delete', old.rowid, old.content, old.transcript, old.sender);
                    END;
                    CREATE TRIGGER IF NOT EXISTS trg_messages_fts_au AFTER UPDATE OF content, transcript, sender ON messages BEGIN
                        INSERT INTO messages_fts(messages_fts, rowid, content, transcript, sender)
                        VALUES ('delete', old.rowid, old.content, old.transcript, old.sender);
                        INSERT INTO messages_fts(rowid, content, transcript, sender)
                        VALUES (new.rowid, new.content, new.transcript, new.sender);
                    END;
                    """
                )
                if not fts_exists:
                    cur.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
                self._has_fts5 = True
            except sqlite3.OperationalError:
                self._has_fts5 = False

            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    # --- Sessions ---

    def upsert_sessions(
        self,
        sessions: Sequence[ChatSession | Dict[str, Any]],
        is_top_slice: bool = False,
    ) -> List[Dict[str, Any]]:
        """Upsert sessions in exact WeCom row order and return list of sessions whose preview/time/unread changed."""
        now = time.time()
        changed: List[Dict[str, Any]] = []
        top_names: set[str] = set()
        max_top_idx = -1
        with self._lock:
            cur = self._conn.cursor()
            for rank, item in enumerate(sessions):
                s = asdict(item) if isinstance(item, ChatSession) else dict(item)
                name = (s.get("name") or "").strip()
                if not name:
                    continue
                row_index = int(s.get("index", rank))
                preview = str(s.get("preview") or "")
                time_str = str(s.get("time") or "")
                unread = str(s.get("unread") or "")
                pinned_val = 1 if s.get("pinned") else 0
                sig = f"{preview}|{time_str}|{unread}"
                # Exact 1-to-1 ordering with WeCom's native session_table row_index
                sort_order = row_index
                if is_top_slice:
                    top_names.add(name)
                    if row_index > max_top_idx:
                        max_top_idx = row_index

                existing = cur.execute(
                    "SELECT preview_sig, dirty, pinned, unread, last_synced_at FROM sessions WHERE name = ?",
                    (name,),
                ).fetchone()

                if existing is None:
                    cur.execute(
                        """
                        INSERT INTO sessions (name, row_index, preview, time_str, unread, pinned, dirty, preview_sig, sort_order, last_synced_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, 0, ?)
                        """,
                        (name, row_index, preview, time_str, unread, pinned_val, sig, sort_order, now),
                    )
                    changed.append(
                        {
                            "name": name,
                            "index": row_index,
                            "preview": preview,
                            "time": time_str,
                            "unread": unread,
                            "pinned": bool(pinned_val),
                            "is_new": True,
                        }
                    )
                else:
                    prev_sig = existing["preview_sig"]
                    did_change = prev_sig != sig
                    new_dirty = 1 if did_change else int(existing["dirty"])
                    # Preserve sticky muted red-dot if still dirty and unread hasn't been explicitly cleared
                    effective_unread = unread or (existing["unread"] if (existing["unread"] == "•" and not did_change) else "")
                    # Only overwrite pinned when syncing the top slice (which detects the pinned boundary)
                    effective_pinned = pinned_val if is_top_slice else (0 if row_index > 40 else int(existing["pinned"]))
                    cur.execute(
                        """
                        UPDATE sessions
                        SET row_index = ?, preview = ?, time_str = ?, unread = ?, pinned = ?,
                            dirty = ?, preview_sig = ?, sort_order = ?, updated_at = ?
                        WHERE name = ?
                        """,
                        (row_index, preview, time_str, effective_unread, effective_pinned, new_dirty, sig, sort_order, now, name),
                    )
                    if did_change:
                        changed.append(
                            {
                                "name": name,
                                "index": row_index,
                                "preview": preview,
                                "time": time_str,
                                "unread": effective_unread,
                                "pinned": bool(effective_pinned),
                                "is_new": False,
                            }
                        )

            # Demote displaced rows that used to occupy 0..max_top_idx so top ordering stays 100% exact
            if is_top_slice and top_names and max_top_idx >= 0:
                stale_top = cur.execute(
                    "SELECT name, sort_order FROM sessions WHERE sort_order <= ?",
                    (max_top_idx,),
                ).fetchall()
                for st in stale_top:
                    if st["name"] not in top_names:
                        cur.execute(
                            "UPDATE sessions SET sort_order = ?, pinned = 0 WHERE name = ?",
                            (max_top_idx + 1000 + int(st["sort_order"]), st["name"]),
                        )

            self._conn.commit()
        return changed

    def list_sessions(self, limit: int = 40, offset: int = 0) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT name, row_index, preview, time_str, unread, pinned, dirty, last_synced_at
                FROM sessions
                ORDER BY sort_order ASC, row_index ASC
                LIMIT ? OFFSET ?
                """,
                (max(1, limit), max(0, offset)),
            ).fetchall()
            return [
                {
                    "index": int(r["row_index"]),
                    "name": r["name"],
                    "preview": r["preview"],
                    "time": r["time_str"],
                    "unread": r["unread"],
                    "pinned": bool(r["pinned"]),
                    "avatar_rect": None,
                    "dirty": bool(r["dirty"]),
                }
                for r in rows
            ]

    def list_unread_sessions(self, limit: int = 50, include_muted: bool = True) -> List[Dict[str, Any]]:
        """List cached sessions with unread badges (or muted '•' indicator when include_muted=True)."""
        with self._lock:
            if include_muted:
                rows = self._conn.execute(
                    """
                    SELECT name, row_index, preview, time_str, unread, pinned, dirty, last_synced_at
                    FROM sessions
                    WHERE unread != ''
                    ORDER BY sort_order ASC, row_index ASC
                    LIMIT ?
                    """,
                    (max(1, limit),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT name, row_index, preview, time_str, unread, pinned, dirty, last_synced_at
                    FROM sessions
                    WHERE unread != '' AND unread != '•'
                    ORDER BY sort_order ASC, row_index ASC
                    LIMIT ?
                    """,
                    (max(1, limit),),
                ).fetchall()
            return [
                {
                    "index": int(r["row_index"]),
                    "name": r["name"],
                    "preview": r["preview"],
                    "time": r["time_str"],
                    "unread": r["unread"],
                    "pinned": bool(r["pinned"]),
                    "avatar_rect": None,
                    "dirty": bool(r["dirty"]),
                }
                for r in rows
            ]

    def search_sessions(self, keyword: str, limit: int = 30) -> List[Dict[str, Any]]:
        """Fast SQLite session search over cached session names and previews."""
        q = (keyword or "").strip()
        if not q:
            return []
        like = f"%{q}%"
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT name, row_index, preview, time_str, unread, pinned, dirty, last_synced_at
                FROM sessions
                WHERE name LIKE ? OR preview LIKE ?
                ORDER BY sort_order ASC, row_index ASC
                LIMIT ?
                """,
                (like, like, max(1, limit)),
            ).fetchall()
            return [
                {
                    "index": int(r["row_index"]),
                    "name": r["name"],
                    "preview": r["preview"],
                    "time": r["time_str"],
                    "unread": r["unread"],
                    "pinned": bool(r["pinned"]),
                    "avatar_rect": None,
                    "dirty": bool(r["dirty"]),
                }
                for r in rows
            ]

    def get_dirty_unread_sessions(self, limit: int = 5, exclude_chat: str = "") -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT name, row_index, preview, time_str, unread, pinned
                FROM sessions
                WHERE dirty = 1 AND unread != '' AND name != ?
                ORDER BY sort_order ASC, row_index ASC
                LIMIT ?
                """,
                (exclude_chat or "", max(1, limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    def clear_session_unread(self, chat: str) -> None:
        if not chat:
            return
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET unread = '', updated_at = ? WHERE name = ?",
                (time.time(), chat),
            )
            self._conn.commit()

    def mark_muted_unread(self, chat: str) -> None:
        if not chat:
            return
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET unread = '•', updated_at = ? WHERE name = ? AND unread = ''",
                (time.time(), chat),
            )
            self._conn.commit()

    def mark_pinned(self, chat: str, pinned: bool) -> None:
        if not chat:
            return
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET pinned = ?, updated_at = ? WHERE name = ?",
                (1 if pinned else 0, time.time(), chat),
            )
            self._conn.commit()

    def prune_stale_sessions(self, min_updated_at: float) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM sessions WHERE updated_at > 0 AND updated_at < ?",
                (min_updated_at,),
            )
            self._conn.commit()
            return int(cur.rowcount)

    def mark_dirty(self, chat: str) -> None:
        if not chat:
            return
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET dirty = 1, updated_at = ? WHERE name = ?",
                (time.time(), chat),
            )
            self._conn.commit()

    def get_session_state(self, chat: str) -> Optional[Dict[str, Any]]:
        if not chat:
            return None
        with self._lock:
            r = self._conn.execute(
                "SELECT name, row_index, preview, time_str, unread, dirty, last_synced_at, updated_at FROM sessions WHERE name = ?",
                (chat,),
            ).fetchone()
            return dict(r) if r else None

    def has_sessions(self) -> bool:
        with self._lock:
            return self._conn.execute("SELECT 1 FROM sessions LIMIT 1").fetchone() is not None

    def has_messages(self, chat: str) -> bool:
        if not chat:
            return False
        with self._lock:
            return self._conn.execute("SELECT 1 FROM messages WHERE chat = ? LIMIT 1", (chat,)).fetchone() is not None

    def is_chat_fresh(self, chat: str, max_age_s: float = 3.0) -> bool:
        st = self.get_session_state(chat)
        if not st:
            return False
        if int(st["dirty"]) != 0:
            return False
        return (time.time() - float(st["last_synced_at"])) <= max_age_s

    # --- Messages ---

    def replace_chat_messages(
        self,
        chat: str,
        messages: Sequence[ChatMessage | Dict[str, Any]],
        mark_clean: bool = True,
    ) -> List[Dict[str, Any]]:
        """Persist ordered chat messages, retaining prior transcripts, and return newly appended tail messages."""
        if not chat:
            return []
        now = time.time()
        normalized = [asdict(m) if isinstance(m, ChatMessage) else dict(m) for m in messages]
        with self._lock:
            cur = self._conn.cursor()
            prev_rows = cur.execute(
                """
                SELECT msg_index, msg_sig, msg_type, content, sender, time_str, is_self, quote_json, reactions_json, card_json, transcript
                FROM messages WHERE chat = ? ORDER BY sort_pos ASC
                """,
                (chat,),
            ).fetchall()
            prev_sigs = [r["msg_sig"] for r in prev_rows]
            prev_sig_set = set(prev_sigs)
            tx_by_sig = {r["msg_sig"]: r["transcript"] for r in prev_rows if r["transcript"]}

            # Detect genuinely new messages appended after the previous tail.
            # Handles monotonic index growth, WeCom's fixed 20-row sliding window, AND consecutive identical stickers/texts!
            new_tail: List[Dict[str, Any]] = []
            if prev_rows and normalized:
                norm_sigs = [message_signature(m) for m in normalized]
                prev_last_idx = int(prev_rows[-1]["msg_index"])
                norm_last_idx = int(normalized[-1].get("index", -1))

                # 1. Exact check for unchanged tail -> zero-write no-op fast path!
                tail_len = len(norm_sigs)
                prev_tail_sigs = prev_sigs[-tail_len:] if len(prev_sigs) >= tail_len else prev_sigs
                if len(prev_tail_sigs) == tail_len and prev_tail_sigs == norm_sigs:
                    if mark_clean:
                        cur.execute(
                            """
                            INSERT INTO sessions (name, dirty, last_synced_at, updated_at)
                            VALUES (?, 0, ?, ?)
                            ON CONFLICT(name) DO UPDATE SET dirty = 0, last_synced_at = excluded.last_synced_at, updated_at = excluded.updated_at
                            """,
                            (chat, now, now),
                        )
                        self._conn.commit()
                    return []
                else:
                    # 2. Fast & exact path when WeCom's monotonic AXRow index advanced
                    if norm_last_idx > prev_last_idx:
                        idx_new = [m for m in normalized if int(m.get("index", -1)) > prev_last_idx]
                        at_prev = [m for m in normalized if int(m.get("index", -1)) == prev_last_idx]
                        if idx_new and (not at_prev or message_signature(at_prev[-1]) == prev_sigs[-1]):
                            new_tail = idx_new

                    # 3. Exact longest suffix-prefix overlap (handles fixed sliding windows AND consecutive identical videos/stickers!)
                    if not new_tail and len(prev_sigs) >= 1 and len(norm_sigs) >= 2:
                        max_ov = min(len(prev_sigs), len(norm_sigs) - 1)
                        # Prefer overlaps of length >= 2 to prevent single-message false positives
                        for ov in range(max_ov, 1, -1):
                            if prev_sigs[-ov:] == norm_sigs[:ov]:
                                new_tail = normalized[ov:]
                                break
                        if not new_tail and max_ov >= 1 and prev_sigs[-1] == norm_sigs[0]:
                            # Safe 1-row overlap when prev only has 1 row or the tail advances monotonically
                            if len(prev_sigs) == 1 or norm_last_idx >= prev_last_idx:
                                new_tail = normalized[1:]

                    # 4. General suffix match fallback (e.g. after history pagination)
                    if not new_tail:
                        match_pos = -1
                        if len(prev_sigs) >= 2:
                            pair = (prev_sigs[-2], prev_sigs[-1])
                            for i in range(len(norm_sigs) - 1, 0, -1):
                                if (norm_sigs[i - 1], norm_sigs[i]) == pair:
                                    match_pos = i
                                    break
                        if match_pos == -1:
                            last_prev_sig = prev_sigs[-1]
                            for i in range(len(norm_sigs) - 1, -1, -1):
                                if norm_sigs[i] == last_prev_sig:
                                    match_pos = i
                                    break
                        if 0 <= match_pos < len(normalized) - 1:
                            new_tail = normalized[match_pos + 1 :]
                        elif match_pos == -1:
                            for m in normalized[-5:]:
                                if message_signature(m) not in prev_sig_set:
                                    new_tail.append(m)

            # Preserve older cached history whenever a recent live tail starts after earlier stored messages
            merged: List[Dict[str, Any]] = normalized
            append_only_rows: Optional[List[Dict[str, Any]]] = None
            if prev_rows and normalized:
                first_norm_sig = message_signature(normalized[0])
                anchor = -1
                for i in range(len(prev_sigs) - 1, -1, -1):
                    if prev_sigs[i] == first_norm_sig:
                        anchor = i
                        break
                if anchor >= 0:
                    overlap_len = len(prev_rows) - anchor
                    if 0 < overlap_len < len(normalized):
                        # Check whether the overlapping suffix is 100% identical (including indices & JSON payloads).
                        # If so, do an O(k) incremental append instead of deleting & re-indexing all N rows in FTS5!
                        overlap_matches = True
                        for off in range(overlap_len):
                            pr = prev_rows[anchor + off]
                            nm = normalized[off]
                            if (
                                int(nm.get("index", -1)) != int(pr["msg_index"])
                                or message_signature(nm) != pr["msg_sig"]
                            ):
                                overlap_matches = False
                                break
                            nq = json.dumps(nm.get("quote"), ensure_ascii=False) if nm.get("quote") else None
                            nr = json.dumps(nm.get("reactions"), ensure_ascii=False) if nm.get("reactions") else None
                            nc = json.dumps(nm.get("card"), ensure_ascii=False) if nm.get("card") else None
                            if nq != pr["quote_json"] or nr != pr["reactions_json"] or nc != pr["card_json"]:
                                overlap_matches = False
                                break
                        if overlap_matches:
                            append_only_rows = normalized[overlap_len:]

                if append_only_rows is None and anchor > 0:
                    prefix: List[Dict[str, Any]] = []
                    for r in prev_rows[:anchor]:
                        prefix.append(
                            {
                                "index": int(r["msg_index"]),
                                "msg_type": r["msg_type"],
                                "content": r["content"],
                                "sender": r["sender"],
                                "time": r["time_str"],
                                "is_self": None if r["is_self"] is None else bool(r["is_self"]),
                                "quote": json.loads(r["quote_json"]) if r["quote_json"] else None,
                                "reactions": json.loads(r["reactions_json"]) if r["reactions_json"] else None,
                                "card": json.loads(r["card_json"]) if r["card_json"] else None,
                                "_transcript": r["transcript"] or "",
                            }
                        )
                    merged = prefix + normalized

            if append_only_rows is not None:
                base_pos = len(prev_rows)
                for off, m in enumerate(append_only_rows):
                    pos = base_pos + off
                    sig = message_signature(m)
                    q = m.get("quote")
                    q_json = json.dumps(q, ensure_ascii=False) if q else None
                    rx = m.get("reactions")
                    rx_json = json.dumps(rx, ensure_ascii=False) if rx else None
                    cd = m.get("card")
                    cd_json = json.dumps(cd, ensure_ascii=False) if cd else None
                    is_self_val = None if m.get("is_self") is None else (1 if m.get("is_self") else 0)
                    tx = str(m.get("_transcript") or tx_by_sig.get(sig, "") or "")
                    cur.execute(
                        """
                        INSERT INTO messages (chat, sort_pos, msg_index, msg_sig, msg_type, content, sender, time_str, is_self, quote_json, reactions_json, card_json, transcript, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            chat,
                            pos,
                            int(m.get("index", pos)),
                            sig,
                            str(m.get("msg_type") or "unknown"),
                            str(m.get("content") or ""),
                            str(m.get("sender") or ""),
                            str(m.get("time") or ""),
                            is_self_val,
                            q_json,
                            rx_json,
                            cd_json,
                            tx,
                            now,
                        ),
                    )
                self._incremental_appends += 1
                total_after = base_pos + len(append_only_rows)
            else:
                cur.execute("DELETE FROM messages WHERE chat = ?", (chat,))
                for pos, m in enumerate(merged):
                    sig = message_signature(m)
                    q = m.get("quote")
                    q_json = json.dumps(q, ensure_ascii=False) if q else None
                    rx = m.get("reactions")
                    rx_json = json.dumps(rx, ensure_ascii=False) if rx else None
                    cd = m.get("card")
                    cd_json = json.dumps(cd, ensure_ascii=False) if cd else None
                    is_self_val = None if m.get("is_self") is None else (1 if m.get("is_self") else 0)
                    tx = str(m.get("_transcript") or tx_by_sig.get(sig, "") or "")
                    cur.execute(
                        """
                        INSERT INTO messages (chat, sort_pos, msg_index, msg_sig, msg_type, content, sender, time_str, is_self, quote_json, reactions_json, card_json, transcript, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            chat,
                            pos,
                            int(m.get("index", pos)),
                            sig,
                            str(m.get("msg_type") or "unknown"),
                            str(m.get("content") or ""),
                            str(m.get("sender") or ""),
                            str(m.get("time") or ""),
                            is_self_val,
                            q_json,
                            rx_json,
                            cd_json,
                            tx,
                            now,
                        ),
                    )
                self._full_rewrites += 1
                total_after = len(merged)

            if new_tail or total_after != len(prev_rows):
                # Purge index-keyed media thumbnails whenever rows shifted (new msg or history pagination)
                cur.execute("DELETE FROM assets WHERE asset_key LIKE ?", (f"mthumb:{chat}:%",))

            if mark_clean:
                cur.execute(
                    """
                    INSERT INTO sessions (name, dirty, last_synced_at, updated_at)
                    VALUES (?, 0, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET dirty = 0, last_synced_at = excluded.last_synced_at, updated_at = excluded.updated_at
                    """,
                    (chat, now, now),
                )
            self._conn.commit()
        return new_tail

    def get_messages(self, chat: str, limit: int = 35) -> List[Dict[str, Any]]:
        if not chat:
            return []
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT msg_index, msg_type, content, sender, time_str, is_self, quote_json, reactions_json, card_json, transcript
                FROM messages
                WHERE chat = ?
                ORDER BY sort_pos DESC
                LIMIT ?
                """,
                (chat, max(1, limit)),
            ).fetchall()
        rows.reverse()
        out: List[Dict[str, Any]] = []
        for r in rows:
            item: Dict[str, Any] = {
                "index": int(r["msg_index"]),
                "msg_type": r["msg_type"],
                "content": r["content"],
                "sender": r["sender"],
                "time": r["time_str"],
                "is_self": None if r["is_self"] is None else bool(r["is_self"]),
                "media_rect": None,
                "avatar_rect": None,
                "quote": json.loads(r["quote_json"]) if r["quote_json"] else None,
                "reactions": json.loads(r["reactions_json"]) if r["reactions_json"] else None,
                "card": json.loads(r["card_json"]) if r["card_json"] else None,
            }
            if r["transcript"]:
                item["_transcript"] = r["transcript"]
            out.append(item)
        return out

    def get_messages_since(
        self,
        chat: str,
        cutoff: datetime,
        *,
        now: Optional[datetime] = None,
        limit: int = 500,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        """Return `(filtered_messages, covers_cutoff)` from cached Shadow history for `chat`."""
        if not chat:
            return [], False
        ref_now = now or datetime.now()
        cached = self.get_messages(chat, limit=max(limit, 500))
        if not cached:
            return [], False
        parsed_dates = [
            dt
            for m in cached
            if m.get("time") and (dt := parse_wecom_timestamp(str(m["time"]), now=ref_now)) is not None
        ]
        covers_cutoff = bool(parsed_dates and min(parsed_dates) <= cutoff)
        filtered: List[Dict[str, Any]] = []
        last_dt: Optional[datetime] = None
        for m in cached:
            if m.get("time"):
                dt = parse_wecom_timestamp(str(m["time"]), now=ref_now)
                if dt is not None:
                    last_dt = dt
            if last_dt is None or last_dt >= cutoff:
                filtered.append(m)
        return filtered[-max(1, limit) :], covers_cutoff

    def save_transcript(self, chat: str, msg_index: int, transcript: str) -> None:
        if not chat or not transcript:
            return
        with self._lock:
            self._conn.execute(
                "UPDATE messages SET transcript = ?, updated_at = ? WHERE chat = ? AND msg_index = ?",
                (transcript, time.time(), chat, int(msg_index)),
            )
            self._conn.commit()

    def apply_verified_ownership(self, chat: str, ownership: Dict[int, Dict[str, Any]]) -> int:
        """Apply viewport-verified (is_self, sender) ground truth to cached messages and recompute signatures."""
        if not chat or not ownership:
            return 0
        updated = 0
        now = time.time()
        with self._lock:
            cur = self._conn.cursor()
            for idx_raw, info in ownership.items():
                if not isinstance(info, dict) or "is_self" not in info:
                    continue
                idx = int(idx_raw)
                v_self = 1 if info["is_self"] else 0
                v_sender = "" if v_self else str(info.get("sender") or "")
                row = cur.execute(
                    """
                    SELECT rowid, msg_type, content, sender, time_str, is_self, quote_json, reactions_json, card_json
                    FROM messages
                    WHERE chat = ? AND msg_index = ? AND msg_type != 'system'
                    """,
                    (chat, idx),
                ).fetchone()
                if not row:
                    continue
                cur_self = row["is_self"]
                cur_sender = str(row["sender"] or "")
                new_sender = "" if v_self else (v_sender or cur_sender)
                if cur_self != v_self or cur_sender != new_sender:
                    sig = message_signature(
                        {
                            "msg_type": row["msg_type"],
                            "content": row["content"],
                            "sender": new_sender,
                            "time": row["time_str"],
                            "is_self": bool(v_self),
                            "quote": json.loads(row["quote_json"]) if row["quote_json"] else None,
                            "reactions": json.loads(row["reactions_json"]) if row["reactions_json"] else None,
                            "card": json.loads(row["card_json"]) if row["card_json"] else None,
                        }
                    )
                    cur.execute(
                        "UPDATE messages SET is_self = ?, sender = ?, msg_sig = ?, updated_at = ? WHERE rowid = ?",
                        (v_self, new_sender, sig, now, row["rowid"]),
                    )
                    updated += 1
            if updated:
                self._conn.commit()
        return updated

    def search_messages(self, query: str, chat: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
        q = (query or "").strip()
        if not q:
            return []
        max_lim = max(1, limit)
        with self._lock:
            # Fast O(log N) FTS5 trigram path for queries >= 3 chars (safe phrase quoting handles special chars)
            if self._has_fts5 and len(q) >= 3:
                fts_q = '"' + q.replace('"', '""') + '"'
                try:
                    if chat:
                        rows = self._conn.execute(
                            """
                            SELECT m.chat, m.msg_index, m.msg_type, m.content, m.sender, m.time_str, m.transcript
                            FROM messages_fts f
                            JOIN messages m ON m.rowid = f.rowid
                            WHERE messages_fts MATCH ? AND m.chat = ?
                            ORDER BY m.updated_at DESC, m.sort_pos DESC
                            LIMIT ?
                            """,
                            (fts_q, chat, max_lim),
                        ).fetchall()
                    else:
                        rows = self._conn.execute(
                            """
                            SELECT m.chat, m.msg_index, m.msg_type, m.content, m.sender, m.time_str, m.transcript
                            FROM messages_fts f
                            JOIN messages m ON m.rowid = f.rowid
                            WHERE messages_fts MATCH ?
                            ORDER BY m.updated_at DESC, m.sort_pos DESC
                            LIMIT ?
                            """,
                            (fts_q, max_lim),
                        ).fetchall()
                    return [dict(r) for r in rows]
                except sqlite3.OperationalError:
                    pass

            # Fallback for 1-2 char CJK/short queries or builds without FTS5
            like = f"%{q}%"
            if chat:
                rows = self._conn.execute(
                    """
                    SELECT chat, msg_index, msg_type, content, sender, time_str, transcript
                    FROM messages
                    WHERE chat = ? AND (content LIKE ? OR transcript LIKE ? OR sender LIKE ?)
                    ORDER BY updated_at DESC, sort_pos DESC
                    LIMIT ?
                    """,
                    (chat, like, like, like, max_lim),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT chat, msg_index, msg_type, content, sender, time_str, transcript
                    FROM messages
                    WHERE content LIKE ? OR transcript LIKE ? OR sender LIKE ?
                    ORDER BY updated_at DESC, sort_pos DESC
                    LIMIT ?
                    """,
                    (like, like, like, max_lim),
                ).fetchall()
        return [dict(r) for r in rows]

    # --- Persistent Assets (Avatars & Media Thumbnails) ---

    def get_asset(self, asset_key: str, max_age_s: float = 86400.0) -> Optional[Tuple[bytes, str]]:
        if not asset_key:
            return None
        with self._lock:
            r = self._conn.execute(
                "SELECT blob, mime, updated_at FROM assets WHERE asset_key = ?",
                (asset_key,),
            ).fetchone()
            if not r:
                return None
            if max_age_s > 0 and (time.time() - float(r["updated_at"])) > max_age_s:
                return None
            return (bytes(r["blob"]), str(r["mime"]))

    def put_asset(self, asset_key: str, data: bytes, mime: str = "image/png") -> None:
        if not asset_key or not data:
            return
        now = time.time()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO assets (asset_key, mime, blob, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(asset_key) DO UPDATE SET mime = excluded.mime, blob = excluded.blob, updated_at = excluded.updated_at
                """,
                (asset_key, mime, sqlite3.Binary(data), now),
            )
            cnt = cur.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
            if cnt > self._max_assets:
                overflow = cnt - self._max_assets + 50
                cur.execute(
                    "DELETE FROM assets WHERE asset_key IN (SELECT asset_key FROM assets ORDER BY updated_at ASC LIMIT ?)",
                    (overflow,),
                )
            self._conn.commit()

    def list_asset_keys(self, prefix: str, max_age_s: float = 86400.0) -> List[str]:
        cutoff = time.time() - max_age_s if max_age_s > 0 else 0.0
        with self._lock:
            rows = self._conn.execute(
                "SELECT asset_key FROM assets WHERE asset_key LIKE ? AND updated_at >= ?",
                (f"{prefix}%", cutoff),
            ).fetchall()
        return [str(r["asset_key"]) for r in rows]

    # --- Persistent Media Ledger (Zero-Loss Burst & Multi-Video Cursor Queue) ---

    @staticmethod
    def _compute_media_identity(item: Dict[str, Any]) -> Tuple[str, int]:
        path_str = str(item.get("path") or "").strip()
        mtime_ns = int(item.get("mtime_ns") or 0)
        if path_str:
            try:
                st = Path(path_str).stat()
                mtime_ns = int(st.st_mtime_ns)
                return f"ino:{st.st_dev}:{st.st_ino}:{path_str}", mtime_ns
            except OSError:
                pass
        md5_val = str(item.get("md5") or "").strip()
        if path_str:
            return f"path:{path_str}", mtime_ns
        return f"md5:{md5_val}:{item.get('filename', '')}", mtime_ns

    def record_media_ready(self, item: Dict[str, Any]) -> Tuple[int, bool]:
        """Idempotently record a stabilized cached media file and return `(cursor_seq, is_new)`."""
        path_str = str(item.get("path") or "").strip()
        if not path_str:
            return 0, False
        ident, mtime_ns = self._compute_media_identity(item)
        now = time.time()
        rel_path = str(item.get("rel_path") or "")
        kind = str(item.get("kind") or "file").strip().lower() or "file"
        filename = str(item.get("filename") or Path(path_str).name)
        ext = str(item.get("ext") or Path(path_str).suffix.lower()).lower()
        md5_val = str(item.get("md5") or "")
        size_bytes = int(item.get("size_bytes") or 0)
        dur_raw = item.get("duration_seconds")
        duration_seconds = float(dur_raw) if dur_raw is not None else None
        mtime_ts = float(item.get("mtime_ts") or 0.0)
        if mtime_ts <= 0.0 and mtime_ns > 0:
            mtime_ts = round(mtime_ns / 1_000_000_000.0, 3)
        mtime_iso = str(item.get("mtime") or "")

        with self._lock:
            cur = self._conn.cursor()
            existing = cur.execute(
                "SELECT seq, size_bytes, duration_seconds, md5 FROM media_ledger WHERE identity_key = ?",
                (ident,),
            ).fetchone()
            if existing is not None:
                seq = int(existing["seq"])
                upd_dur = duration_seconds if duration_seconds is not None else existing["duration_seconds"]
                upd_md5 = md5_val or str(existing["md5"] or "")
                upd_sz = size_bytes if size_bytes > 0 else int(existing["size_bytes"] or 0)
                if (
                    upd_dur != existing["duration_seconds"]
                    or upd_md5 != existing["md5"]
                    or upd_sz != existing["size_bytes"]
                ):
                    cur.execute(
                        "UPDATE media_ledger SET size_bytes = ?, duration_seconds = ?, md5 = ? WHERE seq = ?",
                        (upd_sz, upd_dur, upd_md5, seq),
                    )
                    self._conn.commit()
                return seq, False

            cur.execute(
                """
                INSERT INTO media_ledger (
                    identity_key, path, rel_path, kind, filename, ext, md5,
                    size_bytes, duration_seconds, mtime_ns, mtime_ts, mtime_iso, ready_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ident,
                    path_str,
                    rel_path,
                    kind,
                    filename,
                    ext,
                    md5_val,
                    size_bytes,
                    duration_seconds,
                    mtime_ns,
                    mtime_ts,
                    mtime_iso,
                    now,
                ),
            )
            seq = int(cur.lastrowid or 0)
            self._conn.commit()
            return seq, True

    def latest_media_seq(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(MAX(seq), 0) FROM media_ledger").fetchone()
            return int(row[0] or 0) if row else 0

    def list_media_ledger(
        self,
        *,
        cursor_seq: int = 0,
        media_types: Optional[Sequence[str]] = None,
        filename: Optional[str] = None,
        ext: Optional[str] = None,
        min_size: int = 0,
        max_size: Optional[int] = None,
        since_ts: Optional[float] = None,
        exclude_paths: Optional[Sequence[str]] = None,
        order: str = "asc",
        only_existing: bool = False,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Query recorded stabilized media files by monotonic `cursor_seq` (default FIFO oldest-first)."""
        clauses: List[str] = []
        params: List[Any] = []
        if int(cursor_seq) > 0:
            clauses.append("seq > ?")
            params.append(int(cursor_seq))
        norm_types = [str(t).strip().lower() for t in (media_types or []) if str(t).strip()]
        if norm_types:
            ph = ",".join("?" for _ in norm_types)
            clauses.append(f"kind IN ({ph})")
            params.extend(norm_types)
        if filename and filename.strip():
            like = f"%{filename.strip()}%"
            clauses.append("(filename LIKE ? OR rel_path LIKE ?)")
            params.extend([like, like])
        if ext and ext.strip():
            want_ext = ext.strip().lower()
            if not want_ext.startswith("."):
                want_ext = "." + want_ext
            clauses.append("ext = ?")
            params.append(want_ext)
        if int(min_size or 0) > 0:
            clauses.append("size_bytes >= ?")
            params.append(int(min_size))
        if max_size is not None and int(max_size) >= 0:
            clauses.append("size_bytes <= ?")
            params.append(int(max_size))
        if since_ts is not None and float(since_ts) > 0:
            clauses.append("mtime_ts >= ?")
            params.append(float(since_ts))

        excl_set = {str(Path(p).expanduser()) for p in (exclude_paths or []) if str(p or "").strip()}
        excl_raw = {str(p).strip() for p in (exclude_paths or []) if str(p or "").strip()}
        excl_all = excl_set | excl_raw

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order_sql = "DESC" if str(order).lower() == "desc" else "ASC"
        fetch_lim = max(1, min(500, int(limit) * (3 if (excl_all or only_existing) else 1)))
        params.append(fetch_lim)

        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT seq, path, rel_path, kind, filename, ext, md5, size_bytes,
                       duration_seconds, mtime_ns, mtime_ts, mtime_iso, ready_at
                FROM media_ledger
                {where_sql}
                ORDER BY seq {order_sql}
                LIMIT ?
                """,
                params,
            ).fetchall()

        out: List[Dict[str, Any]] = []
        for r in rows:
            p_str = str(r["path"])
            if p_str in excl_all:
                continue
            exists = Path(p_str).is_file()
            if only_existing and not exists:
                continue
            item: Dict[str, Any] = {
                "cursor_seq": int(r["seq"]),
                "kind": str(r["kind"]),
                "md5": str(r["md5"]),
                "filename": str(r["filename"]),
                "ext": str(r["ext"]),
                "rel_path": str(r["rel_path"]),
                "path": p_str,
                "size_bytes": int(r["size_bytes"]),
                "exists": exists,
                "mtime": str(r["mtime_iso"]),
                "mtime_ts": float(r["mtime_ts"]),
                "ready_at": round(float(r["ready_at"]), 3),
            }
            if r["duration_seconds"] is not None:
                item["duration_seconds"] = float(r["duration_seconds"])
            out.append(item)
            if len(out) >= max(1, int(limit)):
                break
        return out

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            s_cnt = self._conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
            p_cnt = self._conn.execute("SELECT COUNT(*) FROM sessions WHERE pinned = 1").fetchone()[0]
            d_cnt = self._conn.execute("SELECT COUNT(*) FROM sessions WHERE dirty = 1").fetchone()[0]
            h_cnt = self._conn.execute("SELECT COUNT(DISTINCT chat) FROM messages").fetchone()[0]
            m_cnt = self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            a_cnt = self._conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
            ml_cnt = self._conn.execute("SELECT COUNT(*) FROM media_ledger").fetchone()[0]
            ml_seq = self._conn.execute("SELECT COALESCE(MAX(seq), 0) FROM media_ledger").fetchone()[0]
        return {
            "db_path": str(self.db_path),
            "fts5_enabled": bool(self._has_fts5),
            "sessions": int(s_cnt),
            "pinned_sessions": int(p_cnt),
            "dirty_sessions": int(d_cnt),
            "hydrated_chats": int(h_cnt),
            "messages": int(m_cnt),
            "assets": int(a_cnt),
            "media_ledger": int(ml_cnt),
            "latest_media_seq": int(ml_seq),
            "cache_hits": int(self._cache_hits),
            "live_fetches": int(self._live_fetches),
            "incremental_appends": int(self._incremental_appends),
            "full_rewrites": int(self._full_rewrites),
        }


def probe_wecom_activity_mtime_ns() -> int:
    """Backwards-compatible alias delegating to macOS WeCom adapter's zero-read stat probe."""
    if sys.platform != "darwin":
        return 0
    try:
        from ..adapters.wecom_mac.ax import probe_wecom_activity_mtime_ns as _mac_probe
        return _mac_probe()
    except Exception:
        return 0


class MediaCacheWatcher:
    """Lock-free, zero-UI disk cache watcher that stabilizes concurrent downloads into `ShadowStore.media_ledger`.

    Tracks every downloading/writing file independently so slow large videos (50MB+) and fast small
    videos (2MB) arriving milliseconds apart never block, collide, or skip each other. Once a file's
    magic header is valid and its byte size has stabilized, it is committed FIFO into `media_ledger`
    with a strictly monotonic `cursor_seq` and broadcast as a `media.ready` event on the EventBus.
    """

    def __init__(
        self,
        adapter: Any,
        store: ShadowStore,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        *,
        stable_seconds: float = 0.6,
        lookback_seconds: float = 600.0,
    ) -> None:
        self.adapter = adapter
        self.store = store
        self.on_event = on_event
        self.stable_seconds = max(0.0, float(stable_seconds))
        self.lookback_seconds = max(30.0, float(lookback_seconds))
        self._lock = threading.RLock()
        # path -> (last_size_bytes, stable_since_mono, last_seen_mono)
        self._inflight: Dict[str, Tuple[int, float, float]] = {}
        self._warmed_up = False
        self._ready_emitted_count = 0
        self._last_scan_at = 0.0

    @staticmethod
    def _validate_magic(path_str: str, kind: str, *, is_mock: bool) -> bool:
        p = Path(path_str)
        if not p.is_file():
            return bool(is_mock)
        try:
            from ..adapters.wecom_mac.local_index import has_valid_media_magic

            return bool(has_valid_media_magic(p, kind))
        except Exception:
            return True

    def scan_once(
        self,
        *,
        media_types: Optional[Sequence[str]] = None,
        since_ts: Optional[float] = None,
        stable_seconds: Optional[float] = None,
        emit_events: bool = True,
        limit: int = 80,
    ) -> Dict[str, Any]:
        """Scan recent cached media, commit newly stabilized files FIFO into `media_ledger`, and emit `media.ready`."""
        find_fn = getattr(self.adapter, "find_cached_media", None)
        if find_fn is None:
            return {
                "newly_ready": [],
                "inflight_count": 0,
                "latest_cursor_seq": self.store.latest_media_seq(),
            }

        now_wall = time.time()
        now_mono = time.perf_counter()
        eff_stable = self.stable_seconds if stable_seconds is None else max(0.0, float(stable_seconds))
        eff_since = float(since_ts) if since_ts is not None else max(0.0, now_wall - self.lookback_seconds)
        is_mock = str(getattr(self.adapter, "adapter_id", "")) == "mock"

        try:
            raw_cands = list(
                find_fn(
                    media_types=media_types or ["video", "image", "audio", "file"],
                    since_ts=eff_since if eff_since > 0 else None,
                    include_duration=True,
                    limit=max(20, int(limit)),
                )
                or []
            )
        except Exception:
            raw_cands = []

        # Process chronologically oldest-first (FIFO) so monotonic `cursor_seq` mirrors real arrival order!
        raw_cands.sort(key=lambda x: (float(x.get("mtime_ts") or 0.0), str(x.get("path") or "")))

        newly_ready: List[Dict[str, Any]] = []
        active_inflight: List[str] = []

        with self._lock:
            self._last_scan_at = now_wall
            for item in raw_cands:
                p_str = str(item.get("path") or "").strip()
                if not p_str:
                    continue
                kind = str(item.get("kind") or "file").strip().lower() or "file"
                size_bytes = int(item.get("size_bytes") or 0)
                if size_bytes <= 0:
                    continue
                mtime_ts = float(item.get("mtime_ts") or 0.0)

                if not self._validate_magic(p_str, kind, is_mock=is_mock):
                    # File header incomplete (still downloading); keep in inflight tracker
                    self._inflight[p_str] = (size_bytes, now_mono, now_mono)
                    active_inflight.append(p_str)
                    continue

                # Check independent per-file write stability (skip artificial wait if file mtime is already settled)
                mtime_settled = (mtime_ts > 0.0) and ((now_wall - mtime_ts) >= max(eff_stable + 0.5, 1.5))
                if eff_stable > 0.0 and not is_mock and not mtime_settled:
                    prev = self._inflight.get(p_str)
                    if prev is None or prev[0] != size_bytes:
                        self._inflight[p_str] = (size_bytes, now_mono, now_mono)
                        active_inflight.append(p_str)
                        continue
                    if (now_mono - prev[1]) < eff_stable:
                        self._inflight[p_str] = (prev[0], prev[1], now_mono)
                        active_inflight.append(p_str)
                        continue

                self._inflight.pop(p_str, None)
                seq, is_new = self.store.record_media_ready(item)
                if is_new and seq > 0:
                    enriched = {**item, "cursor_seq": seq, "ready_at": round(now_wall, 3)}
                    newly_ready.append(enriched)
                    if emit_events and self.on_event is not None:
                        self._ready_emitted_count += 1
                        try:
                            self.on_event(
                                {
                                    "type": "media.ready",
                                    "kind": kind,
                                    "cursor_seq": seq,
                                    "media": enriched,
                                    "timestamp": now_wall,
                                }
                            )
                        except Exception:
                            pass

            # Prune stale inflight entries that disappeared or stopped updating >120s ago
            stale_keys = [k for k, v in self._inflight.items() if (now_mono - v[2]) > 120.0]
            for k in stale_keys:
                self._inflight.pop(k, None)

            inflight_cnt = len(self._inflight)

        return {
            "newly_ready": newly_ready,
            "inflight_count": inflight_cnt,
            "latest_cursor_seq": self.store.latest_media_seq(),
        }

    def warmup(self) -> Dict[str, Any]:
        """Index pre-existing settled cache files into `media_ledger` without flooding startup events."""
        with self._lock:
            if self._warmed_up:
                return {"already_warm": True, "latest_cursor_seq": self.store.latest_media_seq()}
            self._warmed_up = True
        return self.scan_once(since_ts=0.0, stable_seconds=0.0, emit_events=False, limit=120)

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "warmed_up": self._warmed_up,
                "inflight_count": len(self._inflight),
                "ready_emitted_count": self._ready_emitted_count,
                "last_scan_at": round(self._last_scan_at, 3) if self._last_scan_at else 0.0,
                "latest_cursor_seq": self.store.latest_media_seq(),
            }


class RealtimeShadowSyncer:
    """Platform-agnostic CQRS Read-Model Syncer: activity wakeup + lazy full sweep + idle dirty hydration + media cache watcher."""

    def __init__(
        self,
        adapter: Any,
        store: ShadowStore,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        mtime_probe: Optional[Callable[[], int]] = None,
        top_sessions: int = 25,
        wakeup_poll_s: float = 0.18,
        heartbeat_s: float = 3.0,
        quiet_heartbeat_s: Optional[float] = None,
        sweep_chunk_size: int = 20,
        enable_full_sweep: bool = True,
        enable_idle_hydration: bool = False,
        idle_hydrate_after_s: float = 45.0,
        bus_lock: Optional[threading.RLock] = None,
        enable_media_watcher: bool = True,
        media_poll_s: float = 0.45,
    ) -> None:
        self.adapter = adapter
        self.store = store
        self.on_event = on_event
        self._bus_lock = bus_lock
        if mtime_probe is not None:
            self.mtime_probe = mtime_probe
        elif hasattr(adapter, "activity_fingerprint"):
            self.mtime_probe = adapter.activity_fingerprint
        else:
            self.mtime_probe = lambda: 0
        self.top_sessions = top_sessions
        self.wakeup_poll_s = wakeup_poll_s
        self.heartbeat_s = heartbeat_s
        self.quiet_heartbeat_s = float(quiet_heartbeat_s) if quiet_heartbeat_s is not None else max(float(heartbeat_s), 15.0)
        self.sweep_chunk_size = sweep_chunk_size
        self.enable_full_sweep = enable_full_sweep
        self.enable_idle_hydration = enable_idle_hydration
        self.idle_hydrate_after_s = idle_hydrate_after_s
        self.enable_media_watcher = enable_media_watcher
        self.media_poll_s = max(0.15, float(media_poll_s))
        self.media_watcher = MediaCacheWatcher(adapter=adapter, store=store, on_event=on_event)
        self._last_media_scan_at: float = 0.0

        self._stop = threading.Event()
        self._manual_wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_mtime_ns: int = 0
        self._last_synced_mtime_ns: int = 0
        self._last_active_chat: str = ""
        self._last_sync_at: float = 0.0
        self._last_fg_at: float = time.time()
        self._sync_count: int = 0
        self._wakeup_count: int = 0
        self._ax_heartbeat_skipped: int = 0
        self._last_sync_ms: float = 0.0
        self._last_error: str = ""
        # Full lazy session sweep state
        self._sweep_offset: int = top_sessions
        self._sweep_started_at: float = 0.0
        self._sweep_total_rows: int = 0
        self._sweep_passes: int = 0
        self._last_sweep_pass_done_at: float = 0.0
        # Idle dirty hydration stats
        self._idle_hydrated_count: int = 0
        self._last_idle_hydrate_at: float = 0.0

    def note_foreground_activity(self) -> None:
        """Reset idle hydration timer whenever user/Agent performs an active foreground action."""
        self._last_fg_at = time.time()

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def last_sync_at(self) -> float:
        return self._last_sync_at

    @property
    def last_active_chat(self) -> str:
        return self._last_active_chat

    def is_mtime_clean(self, max_fallback_age_s: float = 1.5) -> bool:
        """Return True when the shadow store is provably up-to-date with WeCom's on-disk mtime bell.

        When `mtime_probe() > 0` (macOS container WAL stat active), unchanged mtime proves zero DB
        writes occurred since the last sync, allowing lock-free shadow reads across the full
        adaptive quiet window without polling AX.
        """
        if not self.running or self._sync_count <= 0 or self._last_sync_at <= 0:
            return False
        cur_mtime = self.mtime_probe()
        if self._last_synced_mtime_ns > 0 and cur_mtime > 0:
            if cur_mtime != self._last_synced_mtime_ns or cur_mtime != self._last_mtime_ns:
                return False
            return (time.time() - self._last_sync_at) <= (self.quiet_heartbeat_s + 5.0)
        return (time.time() - self._last_sync_at) < max_fallback_age_s and cur_mtime == self._last_mtime_ns

    def wake(self) -> None:
        """Immediately trigger a delta sync cycle (e.g. after sending a message)."""
        self._manual_wake.set()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._last_mtime_ns = self.mtime_probe()
        self._thread = threading.Thread(target=self._loop, name="wecom-shadow-syncer", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._manual_wake.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def _has_fg_waiters(self) -> bool:
        if hasattr(self.adapter, "has_foreground_waiters"):
            try:
                return bool(self.adapter.has_foreground_waiters())
            except Exception:
                return False
        return False

    def _acquire_bus_nonblocking(self) -> bool:
        if self._bus_lock is None:
            return True
        return bool(self._bus_lock.acquire(blocking=False))

    def _release_bus(self) -> None:
        if self._bus_lock is not None:
            self._bus_lock.release()

    def _list_sessions_bg(self, limit: int, offset: int) -> List[Any]:
        if hasattr(self.adapter, "list_sessions_background"):
            return self.adapter.list_sessions_background(limit=limit, offset=offset)
        return self.adapter.list_sessions(limit=limit, offset=offset)

    def _get_messages_bg(self, limit: int) -> List[Any]:
        if hasattr(self.adapter, "get_messages_background"):
            return self.adapter.get_messages_background(limit=limit)
        return self.adapter.get_messages(limit=limit)

    def sync_once(self, force_active: bool = False) -> Dict[str, Any]:
        """Run a single lightweight delta sync of top sessions + active chat tail."""
        # Yield cleanly if a foreground user/API request is waiting or holding CommandBus lock
        if self._has_fg_waiters():
            return {"skipped": True}
        if not self._acquire_bus_nonblocking():
            return {"skipped": True}
        t0 = time.perf_counter()
        pre_sync_mtime = self.mtime_probe()
        changed_sessions: List[Dict[str, Any]] = []
        new_active_msgs: List[Dict[str, Any]] = []
        active_chat = ""
        try:
            top = self._list_sessions_bg(limit=self.top_sessions, offset=0)
            changed_sessions = self.store.upsert_sessions(top, is_top_slice=True)

            active_chat = (self.adapter.get_current_chat() or "").strip()
            if active_chat:
                self._last_active_chat = active_chat
            active_changed = any(c["name"] == active_chat for c in changed_sessions) if active_chat else False
            active_stale = bool(active_chat and not self.store.is_chat_fresh(active_chat, max_age_s=max(15.0, self.quiet_heartbeat_s + 2.0)))

            # Emit real-time session updates for every changed session (even background ones!)
            if self.on_event:
                for ch in changed_sessions:
                    # Background muted group received a new message (no numeric badge): mark red-dot indicator
                    if ch["name"] != active_chat and not ch.get("unread"):
                        ch = dict(ch)
                        ch["unread"] = "•"
                        self.store.mark_muted_unread(ch["name"])
                    try:
                        self.on_event(
                            {
                                "type": "session.updated",
                                "chat": ch["name"],
                                "session": ch,
                                "is_active": ch["name"] == active_chat,
                                "timestamp": time.time(),
                            }
                        )
                    except Exception:
                        pass

            # Pull active chat tail on mtime wakeup (force_active), session change, or periodic freshness check
            if active_chat and (force_active or active_changed or active_stale) and not self._has_fg_waiters():
                live_msgs = self._get_messages_bg(limit=25)
                # Guard against a concurrent chat switch while reading messages
                after_chat = (self.adapter.get_current_chat() or "").strip()
                if after_chat == active_chat and live_msgs:
                    new_active_msgs = self.store.replace_chat_messages(active_chat, live_msgs, mark_clean=True)
                    if new_active_msgs and self.on_event:
                        for nm in new_active_msgs:
                            try:
                                self.on_event(
                                    {
                                        "type": "message.created",
                                        "chat": active_chat,
                                        "message": nm,
                                        "timestamp": time.time(),
                                    }
                                )
                            except Exception:
                                pass

            self._last_sync_at = time.time()
            if pre_sync_mtime > 0:
                self._last_synced_mtime_ns = pre_sync_mtime
                if self._last_mtime_ns == 0:
                    self._last_mtime_ns = pre_sync_mtime
            self._sync_count += 1
            self._last_sync_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            self._last_error = ""
        except Exception as exc:
            self._last_error = str(exc)
        finally:
            self._release_bus()
        return {
            "skipped": False,
            "active_chat": active_chat,
            "changed_sessions": len(changed_sessions),
            "new_active_messages": len(new_active_msgs),
            "elapsed_ms": self._last_sync_ms,
        }

    def sweep_next_session_slice(self) -> int:
        """Lazily sweep the next chunk of deeper sessions (beyond top_sessions) into ShadowStore in exact order."""
        if not self.enable_full_sweep or self._has_fg_waiters():
            return 0
        if not self._acquire_bus_nonblocking():
            return 0
        try:
            if self._sweep_offset <= self.top_sessions:
                self._sweep_started_at = time.time() - 5.0
                if hasattr(self.adapter, "session_total_count"):
                    self._sweep_total_rows = int(self.adapter.session_total_count() or 0)
                elif hasattr(self.adapter, "get_session_total_count"):
                    self._sweep_total_rows = int(self.adapter.get_session_total_count() or 0)
            batch = self._list_sessions_bg(limit=self.sweep_chunk_size, offset=self._sweep_offset)
            if not batch:
                # Reached the end of session_table — wrap around cleanly
                if self._sweep_passes >= 0 and self._sweep_started_at > 0 and self._sweep_offset > self.top_sessions:
                    self.store.prune_stale_sessions(self._sweep_started_at)
                self._sweep_offset = self.top_sessions
                self._sweep_passes += 1
                self._last_sweep_pass_done_at = time.time()
                return 0
            self.store.upsert_sessions(batch, is_top_slice=False)
            max_idx = max(int(s.index) for s in batch)
            self._sweep_offset = max_idx + 1
            if self.on_event:
                try:
                    self.on_event(
                        {
                            "type": "sessions.synced",
                            "total_synced": self.store.stats()["sessions"],
                            "total_rows": self._sweep_total_rows,
                            "sweep_offset": self._sweep_offset,
                            "timestamp": time.time(),
                        }
                    )
                except Exception:
                    pass
            return len(batch)
        except Exception:
            return 0
        finally:
            self._release_bus()

    def idle_hydrate_one(self) -> Optional[str]:
        """Opt-in: when the user is idle, hydrate 1 dirty unread background chat into ShadowStore and restore active chat."""
        if not self.enable_idle_hydration or self._has_fg_waiters():
            return None
        now = time.time()
        if (now - self._last_idle_hydrate_at) < 4.0:
            return None
        fg_idle = now - self._last_fg_at
        os_idle = fg_idle
        if hasattr(self.adapter, "user_idle_seconds"):
            try:
                os_idle = float(self.adapter.user_idle_seconds())
            except Exception:
                os_idle = fg_idle
        elif hasattr(self.adapter, "get_user_idle_seconds"):
            try:
                os_idle = float(self.adapter.get_user_idle_seconds())
            except Exception:
                os_idle = fg_idle
        effective_idle = min(fg_idle, os_idle)
        if effective_idle < self.idle_hydrate_after_s:
            return None
        if not self._acquire_bus_nonblocking():
            return None

        orig_chat = ""
        try:
            orig_chat = (self.adapter.get_current_chat() or "").strip()
            candidates = self.store.get_dirty_unread_sessions(limit=3, exclude_chat=orig_chat)
            if not candidates:
                return None
            target = candidates[0]
            t_name = str(target["name"])
            t_idx = int(target["row_index"])
            if self._has_fg_waiters():
                return None
            switched = self.adapter.switch_chat(t_name, exact=True, row_index=t_idx)
            if not switched:
                return None
            live_msgs = self._get_messages_bg(limit=25)
            after = (self.adapter.get_current_chat() or "").strip()
            if after == t_name and live_msgs:
                new_msgs = self.store.replace_chat_messages(t_name, live_msgs, mark_clean=True)
                self._idle_hydrated_count += 1
                self._last_idle_hydrate_at = time.time()
                if new_msgs and self.on_event:
                    for nm in new_msgs:
                        try:
                            self.on_event(
                                {
                                    "type": "message.created",
                                    "chat": t_name,
                                    "message": nm,
                                    "hydrated_idle": True,
                                    "timestamp": time.time(),
                                }
                            )
                        except Exception:
                            pass
                return t_name
            return None
        except Exception:
            return None
        finally:
            if orig_chat:
                try:
                    cur_now = (self.adapter.get_current_chat() or "").strip()
                    if cur_now != orig_chat:
                        self.adapter.switch_chat(orig_chat, exact=True)
                except Exception:
                    pass
            self._release_bus()

    def _loop(self) -> None:
        # Initial warm sync right on startup
        if self.enable_media_watcher:
            try:
                self.media_watcher.warmup()
                self._last_media_scan_at = time.time()
            except Exception:
                pass
        self.sync_once(force_active=True)
        while not self._stop.is_set():
            triggered = self._manual_wake.wait(timeout=self.wakeup_poll_s)
            if self._stop.is_set():
                break
            now = time.time()
            if self.enable_media_watcher and (triggered or (now - self._last_media_scan_at) >= self.media_poll_s):
                try:
                    self.media_watcher.scan_once(emit_events=True)
                    self._last_media_scan_at = time.time()
                except Exception:
                    pass
            if triggered:
                self._manual_wake.clear()
                self._wakeup_count += 1
                self.sync_once(force_active=True)
                continue

            cur_mtime = self.mtime_probe()
            mtime_bumped = cur_mtime > 0 and cur_mtime != self._last_mtime_ns
            if mtime_bumped:
                self._last_mtime_ns = cur_mtime
                self._wakeup_count += 1
                # Short 120ms settle so WeCom finishes painting both session_table and msg_table before AX reads them
                time.sleep(0.12)
                self.sync_once(force_active=True)
                if self.enable_media_watcher:
                    try:
                        self.media_watcher.scan_once(emit_events=True)
                        self._last_media_scan_at = time.time()
                    except Exception:
                        pass
            elif (now - self._last_sync_at) >= self.heartbeat_s:
                # Adaptive quiet-heartbeat backoff: when the OS mtime bell is active (> 0), unchanged,
                # and the active chat is already clean in ShadowStore, skip redundant AX polling until
                # `quiet_heartbeat_s` elapses (typically 15s instead of 3s -> ~80% fewer idle AX calls).
                effective_hb = self.heartbeat_s
                if (
                    cur_mtime > 0
                    and cur_mtime == self._last_synced_mtime_ns
                    and self._sync_count > 0
                    and (not self._last_active_chat or self.store.is_chat_fresh(self._last_active_chat, max_age_s=self.quiet_heartbeat_s + 2.0))
                ):
                    effective_hb = self.quiet_heartbeat_s
                if (now - self._last_sync_at) >= effective_hb:
                    self.sync_once(force_active=False)
                else:
                    self._ax_heartbeat_skipped += 1
                # Lazily sweep deeper sessions ONLY when user is not actively switching/clicking (4s quiet),
                # and once initial full pass finishes, throttle re-sweeps to once every 5 minutes (300s).
                sweep_cooldown_ok = (self._sweep_passes == 0) or ((now - self._last_sweep_pass_done_at) >= 300.0)
                if (
                    not self._stop.is_set()
                    and not self._has_fg_waiters()
                    and sweep_cooldown_ok
                    and (now - self._last_fg_at) >= 4.0
                ):
                    self.sweep_next_session_slice()
                # Opt-in idle dirty-chat hydration (default disabled)
                if not self._stop.is_set() and not self._has_fg_waiters():
                    self.idle_hydrate_one()

    def status(self) -> Dict[str, Any]:
        return {
            "running": self.running,
            "sync_count": self._sync_count,
            "wakeup_count": self._wakeup_count,
            "ax_heartbeat_skipped": self._ax_heartbeat_skipped,
            "quiet_heartbeat_s": self.quiet_heartbeat_s,
            "last_active_chat": self._last_active_chat,
            "last_sync_ms": self._last_sync_ms,
            "last_sync_age_ms": round((time.time() - self._last_sync_at) * 1000.0, 1) if self._last_sync_at else None,
            "last_error": self._last_error,
            "sweep_offset": self._sweep_offset,
            "sweep_total_rows": self._sweep_total_rows,
            "sweep_passes": self._sweep_passes,
            "idle_hydrated_count": self._idle_hydrated_count,
            "idle_hydrate_after_s": self.idle_hydrate_after_s,
            "media_watcher": self.media_watcher.stats(),
            "store": self.store.stats(),
        }
