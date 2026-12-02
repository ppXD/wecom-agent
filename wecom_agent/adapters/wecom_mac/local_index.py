"""Read-only accessor for WeCom's unencrypted local auxiliary SQLite indexes on macOS.

Strictly security-bounded:
- NEVER opens, reads, or attempts to decrypt encrypted WeCom databases (Info.db, Session.db, Contact.db, etc.).
- Validates the 16-byte plaintext SQLite header (`SQLite format 3\\x00`) before opening any file.
- Never acquires locks on live WeCom files: creates a zero-copy APFS clonefile() snapshot
  (db + -wal + -shm) in a private temporary directory, or falls back to `?mode=ro&immutable=1`.
- Zero external dependencies (Python stdlib `sqlite3`, `struct`, `ctypes`, `json`, `os`).

Supported unencrypted local files (verified on macOS WeCom 5.0.13 / build 95049):
1. `Profiles/setting.json` -> `CurrentProfile` active profile directory hash.
2. `local_storage_index.db` -> `MD5Record(md5, rel_path, size)` for cached media/attachments.
3. `Profiles/<CurrentProfile>/ai_chunks_embedding.db` -> `vec0` shadow tables for
   conversation/sender/timestamp metadata (does NOT contain raw message text).
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import sqlite3
import struct
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

SQLITE_MAGIC = b"SQLite format 3\x00"
DEFAULT_WECOM_DOCS_ROOT = Path.home() / "Library" / "Containers" / "com.tencent.WeWorkMac" / "Data" / "Documents"

_LIBC_CLONEFILE = None
if sys.platform == "darwin":
    try:
        _libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        _fn = _libc.clonefile
        _fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
        _fn.restype = ctypes.c_int
        _LIBC_CLONEFILE = _fn
    except Exception:
        _LIBC_CLONEFILE = None


def is_plaintext_sqlite(path: Path) -> bool:
    """Return True iff `path` exists, is a regular file, and starts with the plaintext SQLite 3 magic header."""
    try:
        if not path.is_file():
            return False
        with path.open("rb") as fh:
            return fh.read(16) == SQLITE_MAGIC
    except OSError:
        return False


def _apfs_clone(src: Path, dst: Path) -> bool:
    """Create an O(1) APFS copy-on-write clone without reading or locking `src`. Returns False if unavailable."""
    if _LIBC_CLONEFILE is None:
        return False
    try:
        rc = _LIBC_CLONEFILE(os.fsencode(str(src)), os.fsencode(str(dst)), 0)
        return rc == 0
    except Exception:
        return False


@contextmanager
def open_readonly_sqlite(db_path: Path, *, prefer_clone: bool = True) -> Iterator[sqlite3.Connection]:
    """Open a verified plaintext SQLite DB safely without ever holding locks on the live WeCom file.

    Strategy:
    1. Verify plaintext SQLite magic header first (strictly rejects encrypted DBs).
    2. On macOS APFS, if `-wal` exists alongside `db_path` and `prefer_clone=True`, clone
       `.db` (+ `-wal` / `-shm`) into a private temp directory via `clonefile()` so SQLite sees
       the latest WAL-committed rows with zero lock contention against WeCom.
    3. Otherwise (or if clone fails), open directly with `file:<path>?mode=ro&immutable=1`.
    """
    if not is_plaintext_sqlite(db_path):
        raise ValueError(f"Refusing to open non-plaintext or missing SQLite file: {db_path}")

    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    tmp_dir: Optional[str] = None
    conn: Optional[sqlite3.Connection] = None
    try:
        use_clone = prefer_clone and wal_path.is_file() and wal_path.stat().st_size > 0 and _LIBC_CLONEFILE is not None
        if use_clone:
            tmp_dir = tempfile.mkdtemp(prefix="wecom_ro_snap_")
            snap_db = Path(tmp_dir) / db_path.name
            if _apfs_clone(db_path, snap_db):
                _apfs_clone(wal_path, Path(tmp_dir) / wal_path.name)
                if shm_path.is_file():
                    _apfs_clone(shm_path, Path(tmp_dir) / shm_path.name)
                conn = sqlite3.connect(f"file:{snap_db}?mode=ro", uri=True, timeout=2.0)
                conn.row_factory = sqlite3.Row
                yield conn
                return

        # Lock-free immutable read-only fallback (never creates -shm or acquires fcntl locks)
        conn = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        yield conn
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def parse_human_size_bytes(label: str) -> Optional[int]:
    """Parse WeCom UI file-size labels like '1.1M', '524K', '12.4 MB', '800B' into approximate bytes."""
    s = (label or "").strip().upper()
    if not s:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(B|KB|K|MB|M|GB|G)\b", s)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2)
    mult = {
        "B": 1,
        "K": 1024,
        "KB": 1024,
        "M": 1024 * 1024,
        "MB": 1024 * 1024,
        "G": 1024 * 1024 * 1024,
        "GB": 1024 * 1024 * 1024,
    }[unit]
    return int(val * mult)


def _format_epoch(ts: int) -> str:
    if ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")
    except Exception:
        return ""


class WeComPlaintextIndex:
    """Fast, read-only reader over WeCom's unencrypted local SQLite auxiliary indexes."""

    def __init__(
        self,
        documents_root: Optional[Path | str] = None,
        *,
        conv_cache_ttl_s: float = 30.0,
    ) -> None:
        self.documents_root = Path(documents_root).expanduser() if documents_root else DEFAULT_WECOM_DOCS_ROOT
        self._conv_cache_ttl_s = max(1.0, float(conv_cache_ttl_s))
        self._lock = threading.RLock()
        self._conv_cache_mtime_ns: int = -1
        self._conv_cache_built_at: float = 0.0
        self._conv_cache: List[Dict[str, Any]] = []
        self._stats_cache_key: Tuple[str, int, int] = ("", -1, -1)
        self._stats_cache: Optional[Dict[str, Any]] = None

    def discover_active_profile(self) -> Optional[str]:
        """Read `Profiles/setting.json` -> `CurrentProfile` if available; fallback to latest profile dir."""
        profiles_dir = self.documents_root / "Profiles"
        setting_file = profiles_dir / "setting.json"
        if setting_file.is_file():
            try:
                raw = json.loads(setting_file.read_text(encoding="utf-8"))
                cur = str(raw.get("CurrentProfile") or "").strip() if isinstance(raw, dict) else ""
                if cur and (profiles_dir / cur).is_dir():
                    return cur
            except Exception:
                pass
        if not profiles_dir.is_dir():
            return None
        best_name: Optional[str] = None
        best_mtime = -1.0
        try:
            for child in profiles_dir.iterdir():
                if not child.is_dir() or len(child.name) < 16:
                    continue
                if (child / "ai_chunks_embedding.db").is_file() or (child / "Messages1").is_dir():
                    mt = child.stat().st_mtime
                    if mt > best_mtime:
                        best_mtime = mt
                        best_name = child.name
        except OSError:
            pass
        return best_name

    @property
    def storage_index_path(self) -> Path:
        return self.documents_root / "local_storage_index.db"

    @property
    def ai_chunks_path(self) -> Optional[Path]:
        prof = self.discover_active_profile()
        if not prof:
            return None
        return self.documents_root / "Profiles" / prof / "ai_chunks_embedding.db"

    def available(self) -> bool:
        return is_plaintext_sqlite(self.storage_index_path) or bool(
            self.ai_chunks_path and is_plaintext_sqlite(self.ai_chunks_path)
        )

    def _file_mtime_ns(self, db_path: Path) -> int:
        best = 0
        for p in (db_path, Path(f"{db_path}-wal")):
            try:
                mt = p.stat().st_mtime_ns
                if mt > best:
                    best = mt
            except OSError:
                pass
        return best

    # --- 1. Plaintext `local_storage_index.db` (Cached Media & Files) ---

    def find_cached_media(
        self,
        *,
        filename: Optional[str] = None,
        ext: Optional[str] = None,
        min_size: int = 0,
        max_size: Optional[int] = None,
        only_existing: bool = True,
        limit: int = 30,
    ) -> List[Dict[str, Any]]:
        """Query WeCom's plaintext `local_storage_index.db` (`MD5Record`) for cached local files/media."""
        db_path = self.storage_index_path
        if not is_plaintext_sqlite(db_path):
            return []

        clauses: List[str] = []
        params: List[Any] = []
        if filename:
            clean_name = filename.strip()
            if clean_name:
                clauses.append("rel_path LIKE ?")
                params.append(f"%{clean_name}%")
        if ext:
            clean_ext = ext.strip().lower()
            if clean_ext and not clean_ext.startswith("."):
                clean_ext = "." + clean_ext
            if clean_ext:
                clauses.append("LOWER(rel_path) LIKE ?")
                params.append(f"%{clean_ext}")
        if min_size > 0:
            clauses.append("size >= ?")
            params.append(int(min_size))
        if max_size is not None and max_size >= 0:
            clauses.append("size <= ?")
            params.append(int(max_size))

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        # Fetch extra rows when filtering by on-disk existence
        fetch_lim = max(1, min(500, int(limit) * (3 if only_existing else 1)))
        sql = f"SELECT md5, rel_path, size FROM MD5Record {where_sql} ORDER BY rowid DESC LIMIT ?"
        params.append(fetch_lim)

        results: List[Dict[str, Any]] = []
        try:
            with open_readonly_sqlite(db_path) as conn:
                rows = conn.execute(sql, params).fetchall()
        except Exception:
            return []

        root_resolved = self.documents_root.resolve()
        for r in rows:
            rel_path = str(r["rel_path"] or "").lstrip("/")
            if not rel_path:
                continue
            abs_path = (self.documents_root / rel_path).resolve()
            # Path traversal containment guard
            try:
                abs_path.relative_to(root_resolved)
            except ValueError:
                continue
            exists = abs_path.is_file()
            if only_existing and not exists:
                continue
            mtime_iso = ""
            actual_size = int(r["size"] or 0)
            if exists:
                try:
                    st = abs_path.stat()
                    actual_size = st.st_size
                    mtime_iso = _format_epoch(int(st.st_mtime))
                except OSError:
                    if only_existing:
                        continue
            results.append(
                {
                    "md5": str(r["md5"] or ""),
                    "filename": abs_path.name,
                    "ext": abs_path.suffix.lower(),
                    "rel_path": rel_path,
                    "path": str(abs_path),
                    "size_bytes": actual_size,
                    "exists": exists,
                    "mtime": mtime_iso,
                }
            )
            if len(results) >= limit:
                break
        return results

    def resolve_cached_file(
        self,
        filename: str,
        *,
        approx_size_bytes: Optional[int] = None,
        size_tolerance_ratio: float = 0.20,
    ) -> Optional[Dict[str, Any]]:
        """Resolve an exact cached file on disk by filename (and optional approximate size) with zero UI clicks."""
        clean = Path((filename or "").strip()).name
        if not clean or clean in (".", ".."):
            return None
        db_path = self.storage_index_path
        if not is_plaintext_sqlite(db_path):
            return None

        try:
            with open_readonly_sqlite(db_path) as conn:
                rows = conn.execute(
                    "SELECT md5, rel_path, size FROM MD5Record WHERE rel_path LIKE ? ORDER BY rowid DESC LIMIT 25",
                    (f"%/{clean}",),
                ).fetchall()
        except Exception:
            return None

        root_resolved = self.documents_root.resolve()
        candidates: List[Tuple[float, Dict[str, Any]]] = []
        for r in rows:
            rel_path = str(r["rel_path"] or "").lstrip("/")
            abs_path = (self.documents_root / rel_path).resolve()
            try:
                abs_path.relative_to(root_resolved)
            except ValueError:
                continue
            if abs_path.name != clean or not abs_path.is_file():
                continue
            try:
                st = abs_path.stat()
            except OSError:
                continue
            if approx_size_bytes is not None and approx_size_bytes > 0:
                diff_ratio = abs(st.st_size - approx_size_bytes) / float(max(approx_size_bytes, 1))
                # Allow generous rounding tolerance for WeCom's 1-decimal display (e.g. 1.1M vs 1.14M)
                if diff_ratio > max(size_tolerance_ratio, 0.15) and abs(st.st_size - approx_size_bytes) > 65536:
                    continue
                score = diff_ratio
            else:
                score = 0.0
            candidates.append(
                (
                    score,
                    {
                        "md5": str(r["md5"] or ""),
                        "filename": abs_path.name,
                        "ext": abs_path.suffix.lower(),
                        "rel_path": rel_path,
                        "path": str(abs_path),
                        "size_bytes": st.st_size,
                        "mtime": _format_epoch(int(st.st_mtime)),
                        "mtime_ts": st.st_mtime,
                    },
                )
            )
        if not candidates:
            return None
        # Prefer closest size match, then most recently modified file on disk
        candidates.sort(key=lambda item: (round(item[0], 3), -float(item[1]["mtime_ts"])))
        best = dict(candidates[0][1])
        best.pop("mtime_ts", None)
        return best

    # --- 2. Plaintext `ai_chunks_embedding.db` (Conversation & Sender Metadata Index) ---

    def _load_conversations_index(self) -> List[Dict[str, Any]]:
        """Aggregate conversation metadata from `ai_chunks_embedding.db` vec0 shadow tables (cached by mtime)."""
        ai_path = self.ai_chunks_path
        if not ai_path or not is_plaintext_sqlite(ai_path):
            return []

        cur_mtime = self._file_mtime_ns(ai_path)
        now = time.time()
        with self._lock:
            if (
                self._conv_cache
                and self._conv_cache_mtime_ns == cur_mtime
                and (now - self._conv_cache_built_at) < self._conv_cache_ttl_s
            ):
                return self._conv_cache

        items: List[Dict[str, Any]] = []
        try:
            with open_readonly_sqlite(ai_path) as conn:
                tables = {
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                required = {
                    "chunks_with_embedding_rowids",
                    "chunks_with_embedding_metadatatext00",
                    "chunks_with_embedding_metadatatext02",
                }
                if not required.issubset(tables):
                    return []

                has_senders = "chunks_with_embedding_metadatatext08" in tables
                has_conv_type = "chunks_with_embedding_metadatachunks01" in tables
                has_end_time = "chunks_with_embedding_metadatachunks14" in tables
                has_start_time = "chunks_with_embedding_metadatachunks13" in tables

                # Phase 1: Aggregate 200k+ chunks directly inside SQLite into ~1k unique conversations (~350ms vs >15s in Python)
                grouped = conn.execute(
                    """
                    SELECT t0.data AS conv_id, COUNT(*) AS chunk_count, MAX(t0.rowid) AS latest_rowid
                    FROM chunks_with_embedding_metadatatext00 t0
                    WHERE t0.data IS NOT NULL AND t0.data != ''
                    GROUP BY t0.data
                    """
                ).fetchall()
                if not grouped:
                    return []

                # Phase 2: Load only the small chunk-level int64 metadata blobs (typically ~250 rows total)
                conv_type_chunks: Dict[int, bytes] = {}
                time_chunks: Dict[int, bytes] = {}
                if has_conv_type:
                    conv_type_chunks = {
                        int(r[0]): bytes(r[1])
                        for r in conn.execute("SELECT rowid, data FROM chunks_with_embedding_metadatachunks01")
                    }
                time_tbl = (
                    "chunks_with_embedding_metadatachunks14"
                    if has_end_time
                    else ("chunks_with_embedding_metadatachunks13" if has_start_time else None)
                )
                if time_tbl:
                    time_chunks = {
                        int(r[0]): bytes(r[1])
                        for r in conn.execute(f"SELECT rowid, data FROM {time_tbl}")
                    }

                # Phase 3: Point-lookup latest name, senders, and chunk coordinates for ONLY the ~1k unique conversations
                cur = conn.cursor()
                for row in grouped:
                    conv_id = str(row["conv_id"] or "").strip()
                    if not conv_id:
                        continue
                    chunk_count = int(row["chunk_count"] or 0)
                    latest_rid = int(row["latest_rowid"])

                    name_row = cur.execute(
                        "SELECT data FROM chunks_with_embedding_metadatatext02 WHERE rowid = ?",
                        (latest_rid,),
                    ).fetchone()
                    conv_name = str(name_row[0] or "").strip() if name_row else ""

                    senders_list: List[str] = []
                    if has_senders:
                        s_row = cur.execute(
                            "SELECT data FROM chunks_with_embedding_metadatatext08 WHERE rowid = ?",
                            (latest_rid,),
                        ).fetchone()
                        if s_row and s_row[0]:
                            seen_s: set[str] = set()
                            for part in str(s_row[0]).split(","):
                                sp = part.strip()
                                if sp and sp not in seen_s and len(senders_list) < 12:
                                    seen_s.add(sp)
                                    senders_list.append(sp)

                    ts = 0
                    ctype = 0
                    pos_row = cur.execute(
                        "SELECT chunk_id, chunk_offset FROM chunks_with_embedding_rowids WHERE rowid = ?",
                        (latest_rid,),
                    ).fetchone()
                    if pos_row is not None:
                        cid_i = int(pos_row[0])
                        coff_i = int(pos_row[1])
                        tb = time_chunks.get(cid_i)
                        if tb is not None and (coff_i + 1) * 8 <= len(tb):
                            val = struct.unpack_from("<q", tb, coff_i * 8)[0]
                            if 946684800 <= val <= 4102444800:
                                ts = val
                        cb = conv_type_chunks.get(cid_i)
                        if cb is not None and (coff_i + 1) * 8 <= len(cb):
                            ctype = struct.unpack_from("<q", cb, coff_i * 8)[0]

                    items.append(
                        {
                            "conv_id": conv_id,
                            "conv_name": conv_name,
                            "conv_type": ctype,
                            "chunk_count": chunk_count,
                            "last_active_ts": ts,
                            "last_active": _format_epoch(ts),
                            "senders_sample": senders_list,
                        }
                    )
        except Exception:
            return []

        items.sort(key=lambda x: (-int(x["last_active_ts"]), -int(x["chunk_count"])))

        with self._lock:
            self._conv_cache = items
            self._conv_cache_mtime_ns = cur_mtime
            self._conv_cache_built_at = time.time()
        return items

    def list_conversations(
        self,
        *,
        keyword: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """List or filter conversations discovered from WeCom's plaintext `ai_chunks_embedding.db`."""
        items = self._load_conversations_index()
        q = (keyword or "").strip().lower()
        if q:
            items = [
                it
                for it in items
                if q in str(it.get("conv_name") or "").lower()
                or q in str(it.get("conv_id") or "").lower()
                or any(q in s.lower() for s in (it.get("senders_sample") or []))
            ]
        return items[: max(1, int(limit))]

    def stats(self) -> Dict[str, Any]:
        """Return lightweight, PII-free status of WeCom's unencrypted local auxiliary SQLite indexes."""
        prof = self.discover_active_profile() or ""
        lsi_path = self.storage_index_path
        ai_path = self.ai_chunks_path
        lsi_mt = self._file_mtime_ns(lsi_path)
        ai_mt = self._file_mtime_ns(ai_path) if ai_path else 0
        cache_key = (prof, lsi_mt, ai_mt)
        with self._lock:
            if self._stats_cache is not None and self._stats_cache_key == cache_key:
                out = dict(self._stats_cache)
                out["ai_chunks_index"] = dict(out["ai_chunks_index"])
                out["ai_chunks_index"]["cached_conversations"] = len(self._conv_cache)
                return out

        lsi_ok = is_plaintext_sqlite(lsi_path)
        ai_ok = bool(ai_path and is_plaintext_sqlite(ai_path))

        media_records = 0
        if lsi_ok:
            try:
                with open_readonly_sqlite(lsi_path, prefer_clone=False) as conn:
                    media_records = int(conn.execute("SELECT COUNT(*) FROM MD5Record").fetchone()[0])
            except Exception:
                media_records = 0

        ai_chunks = 0
        if ai_ok and ai_path is not None:
            try:
                with open_readonly_sqlite(ai_path, prefer_clone=False) as conn:
                    ai_chunks = int(conn.execute("SELECT COUNT(*) FROM chunks_with_embedding_rowids").fetchone()[0])
            except Exception:
                ai_chunks = 0

        res = {
            "available": lsi_ok or ai_ok,
            "active_profile": prof,
            "apfs_clone_supported": _LIBC_CLONEFILE is not None,
            "local_storage_index": {
                "available": lsi_ok,
                "records": media_records,
            },
            "ai_chunks_index": {
                "available": ai_ok,
                "chunks": ai_chunks,
                "cached_conversations": len(self._conv_cache),
            },
        }
        with self._lock:
            self._stats_cache_key = cache_key
            self._stats_cache = res
        return res
