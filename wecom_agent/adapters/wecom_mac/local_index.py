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
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

SQLITE_MAGIC = b"SQLite format 3\x00"
DEFAULT_WECOM_DOCS_ROOT = Path.home() / "Library" / "Containers" / "com.tencent.WeWorkMac" / "Data" / "Documents"

MEDIA_TYPE_EXTENSIONS: Dict[str, Tuple[str, ...]] = {
    "video": (".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm"),
    "image": (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".heic", ".tiff"),
    "audio": (".mp3", ".m4a", ".wav", ".aac", ".ogg", ".flac", ".amr", ".silk"),
    "file": (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".rar", ".7z", ".tar", ".gz", ".txt", ".md", ".csv", ".json", ".key", ".pages", ".numbers"),
}


def classify_media_kind(ext: str, rel_path: str = "") -> str:
    low_ext = (ext or "").strip().lower()
    low_rel = (rel_path or "").lower()
    for kind, exts in MEDIA_TYPE_EXTENSIONS.items():
        if low_ext in exts:
            return kind
    if "/videos/" in low_rel:
        return "video"
    if "/images/" in low_rel:
        return "image"
    if "/voices/" in low_rel:
        return "audio"
    return "file"


def parse_bubble_duration_seconds(text: str) -> Optional[float]:
    """Parse WeCom video/voice bubble duration text like '[影片 01:24]', '[视频 00:15]', '[語音 12\"]' into seconds."""
    s = (text or "").strip()
    if not s:
        return None
    m_hms = re.search(r"\b(\d{1,2}):(\d{2})(?::(\d{2}))?\b", s)
    if m_hms:
        g1, g2, g3 = int(m_hms.group(1)), int(m_hms.group(2)), m_hms.group(3)
        if g3 is not None:
            return float(g1 * 3600 + g2 * 60 + int(g3))
        return float(g1 * 60 + g2)
    m_sec = re.search(r"(\d+(?:\.\d+)?)\s*(?:秒|s\b|\"|″)", s, re.IGNORECASE)
    if m_sec:
        return float(m_sec.group(1))
    return None


def mp4_duration_seconds(path: Path) -> Optional[float]:
    """Parse MP4/MOV container `moov -> mvhd` duration in pure Python (<1ms, zero external deps)."""
    try:
        total_size = path.stat().st_size
    except OSError:
        return None
    if total_size < 16:
        return None

    def _scan(fh: Any, start: int, end: int, depth: int = 0) -> Optional[float]:
        if depth > 4:
            return None
        pos = start
        steps = 0
        while pos + 8 <= end and steps < 512:
            steps += 1
            fh.seek(pos)
            hdr = fh.read(8)
            if len(hdr) < 8:
                break
            box_size, box_type = struct.unpack(">I4s", hdr)
            hdr_len = 8
            if box_size == 1:
                ext = fh.read(8)
                if len(ext) < 8:
                    break
                box_size = struct.unpack(">Q", ext)[0]
                hdr_len = 16
            elif box_size == 0:
                box_size = end - pos
            if box_size < hdr_len or pos + box_size > end:
                break
            if box_type == b"moov":
                res = _scan(fh, pos + hdr_len, pos + box_size, depth + 1)
                if res is not None:
                    return res
            elif box_type == b"mvhd":
                body = fh.read(32)
                if len(body) >= 20:
                    ver = body[0]
                    if ver == 0:
                        ts, dur = struct.unpack(">II", body[12:20])
                        return round(dur / ts, 3) if ts > 0 else None
                    if ver == 1 and len(body) >= 32:
                        ts, dur = struct.unpack(">IQ", body[20:32])
                        return round(dur / ts, 3) if ts > 0 else None
            pos += box_size
        return None

    try:
        with path.open("rb") as fh:
            return _scan(fh, 0, total_size)
    except OSError:
        return None


def match_media_bijective(
    message_specs: Sequence[Dict[str, Any]],
    candidates: Sequence[Dict[str, Any]],
    *,
    duration_tolerance: float = 1.5,
    causal_skew_seconds: Optional[float] = 120.0,
    preferred_since_ts: Optional[float] = None,
) -> Dict[int, Dict[str, Any]]:
    """Compute a 1-to-1 non-colliding assignment from chronological message specs to FIFO cached media files.

    Each message spec may carry `{"kind": "video"|"image"|"audio"|"file", "duration_seconds": float|None,
    "filename": str|None, "approx_size_bytes": int|None, "msg_ts": float|None}`.
    Each cached file in `candidates` (ordered oldest-first) can be assigned to AT MOST ONE message.
    When `msg_ts` and `causal_skew_seconds >= 0` are provided, media files cached strictly before
    `msg_ts - causal_skew_seconds` are rejected (a media file cannot be downloaded before the message was sent).
    When `preferred_since_ts` is provided (e.g. just before switching to the target chat), freshly downloaded
    files (`mtime_ts >= preferred_since_ts`) receive a strong provenance advantage over older pre-existing files.
    Maximizes matched count first, then minimizes total `(duration/size error + provenance + chronological drift)`.
    Returns `{spec_index: matched_candidate_dict}`.
    """
    n = len(message_specs)
    m = len(candidates)
    if n == 0 or m == 0:
        return {}

    # Determine whether candidates span a long historical cache (>30 min) vs a tight burst window
    mtimes = [float(c.get("mtime_ts") or 0.0) for c in candidates if float(c.get("mtime_ts") or 0.0) > 0]
    max_mtime = max(mtimes) if mtimes else 0.0
    min_mtime = min(mtimes) if mtimes else 0.0
    is_historical_pool = (max_mtime - min_mtime) > 1800.0
    use_causal_floor = causal_skew_seconds is not None and float(causal_skew_seconds) >= 0.0
    eff_skew = float(causal_skew_seconds) if use_causal_floor else 0.0
    eff_pref_ts = float(preferred_since_ts) if (preferred_since_ts is not None and float(preferred_since_ts) > 0.0) else 0.0

    # Build compatibility matrix: adj[i] = list of (cost, j) sorted by cost
    adj: List[List[Tuple[float, int]]] = []
    for i, spec in enumerate(message_specs):
        s_kind = str(spec.get("kind") or "").strip().lower()
        s_dur = spec.get("duration_seconds")
        s_fname = str(spec.get("filename") or "").strip().lower()
        s_size = spec.get("approx_size_bytes")
        s_msg_ts = float(spec.get("msg_ts") or 0.0)
        edges: List[Tuple[float, int]] = []
        for j, cand in enumerate(candidates):
            c_kind = str(cand.get("kind") or "").strip().lower()
            if s_kind and c_kind and s_kind != c_kind:
                # Allow video files sent as file cards if extension is video
                if not (s_kind == "file" and s_fname and s_fname == str(cand.get("filename") or "").lower()):
                    continue
            c_mt = float(cand.get("mtime_ts") or 0.0)
            # Physical causality guard: received media cannot have been cached before the message was sent
            if use_causal_floor and s_msg_ts > 0.0 and c_mt > 0.0 and s_kind in ("video", "image", "audio"):
                if c_mt < (s_msg_ts - eff_skew):
                    continue
            prov_penalty = 18.0 if (eff_pref_ts > 0.0 and c_mt > 0.0 and c_mt < eff_pref_ts) else 0.0
            if is_historical_pool:
                if eff_pref_ts > 0.0 and c_mt >= eff_pref_ts:
                    # Freshly downloaded after switching to this chat -> zero age penalty
                    age_hours = 0.0
                elif s_msg_ts > 0.0 and c_mt > 0.0 and eff_pref_ts > 0.0 and c_mt < eff_pref_ts:
                    # Pre-existing cache hit: prefer files cached closest AFTER the message was sent
                    age_hours = max(0.0, (c_mt - s_msg_ts) / 3600.0)
                else:
                    age_hours = max(0.0, (max_mtime - c_mt) / 3600.0) if (max_mtime > 0 and c_mt > 0) else 0.0
                expected_j = (m - n + i) if m >= n else i
                order_drift = min(20.0, age_hours * 0.5) + min(2.0, abs(expected_j - j) * 0.05) + prov_penalty
            else:
                order_drift = abs(i - j) * 0.15 + prov_penalty
            if s_kind == "file" and s_fname:
                c_fname = str(cand.get("filename") or "").strip().lower()
                if c_fname != s_fname:
                    continue
                sz_cost = 0.0
                if s_size and int(s_size) > 0:
                    c_sz = int(cand.get("size_bytes") or 0)
                    diff_ratio = abs(c_sz - int(s_size)) / float(max(int(s_size), 1))
                    if diff_ratio > 0.25 and abs(c_sz - int(s_size)) > 65536:
                        continue
                    sz_cost = diff_ratio * 10.0
                edges.append((sz_cost + order_drift, j))
            elif s_kind == "video":
                c_dur = cand.get("duration_seconds")
                if s_dur is not None and float(s_dur) > 0 and c_dur is not None:
                    diff = abs(float(c_dur) - float(s_dur))
                    if diff > float(duration_tolerance):
                        continue
                    edges.append((diff * 10.0 + order_drift, j))
                elif s_dur is not None and float(s_dur) > 0 and c_dur is None:
                    # Unknown container duration: allow only as lower-priority fallback
                    edges.append((25.0 + order_drift, j))
                else:
                    edges.append((5.0 + order_drift, j))
            else:
                edges.append((1.0 + order_drift, j))
        edges.sort(key=lambda x: (round(x[0], 4), x[1]))
        adj.append(edges)

    # Exact globally optimal assignment for small batches (typical burst <= 10 items)
    if n <= 10 and m <= 24:
        best_count = -1
        best_cost = float("inf")
        best_assign: Dict[int, int] = {}
        used = [False] * m
        cur_assign: Dict[int, int] = {}
        # Branch-and-bound: prune branches that can't beat best_count
        rem_possible = [0] * (n + 1)
        for idx in range(n - 1, -1, -1):
            rem_possible[idx] = rem_possible[idx + 1] + (1 if adj[idx] else 0)

        def _dfs(idx: int, matched_cnt: int, total_cost: float) -> None:
            nonlocal best_count, best_cost, best_assign
            if matched_cnt + rem_possible[idx] < best_count:
                return
            if matched_cnt + rem_possible[idx] == best_count and total_cost >= best_cost:
                return
            if idx == n:
                if matched_cnt > best_count or (matched_cnt == best_count and total_cost < best_cost):
                    best_count = matched_cnt
                    best_cost = total_cost
                    best_assign = dict(cur_assign)
                return
            tried = False
            for cost, j in adj[idx][:6]:
                if used[j]:
                    continue
                tried = True
                used[j] = True
                cur_assign[idx] = j
                _dfs(idx + 1, matched_cnt + 1, total_cost + cost)
                del cur_assign[idx]
                used[j] = False
            # Also allow leaving idx unmatched when needed to achieve a higher/cheaper global match
            if not tried or (matched_cnt + rem_possible[idx + 1] >= best_count):
                _dfs(idx + 1, matched_cnt, total_cost)

        _dfs(0, 0, 0.0)
        return {i: candidates[j] for i, j in best_assign.items()}

    # Fast greedy fallback for large batches (>10 messages)
    all_edges: List[Tuple[float, int, int]] = []
    for i, edges in enumerate(adj):
        for cost, j in edges:
            all_edges.append((cost, i, j))
    all_edges.sort(key=lambda x: (round(x[0], 4), x[1], x[2]))
    assigned_i: set[int] = set()
    assigned_j: set[int] = set()
    res: Dict[int, Dict[str, Any]] = {}
    for _, i, j in all_edges:
        if i in assigned_i or j in assigned_j:
            continue
        assigned_i.add(i)
        assigned_j.add(j)
        res[i] = candidates[j]
    return res


def has_valid_media_magic(path: Path, kind: str) -> bool:
    """Quick header sniff to ensure a cached video/image/audio file is plaintext and non-truncated."""
    try:
        with path.open("rb") as fh:
            head = fh.read(16)
    except OSError:
        return False
    if len(head) < 6:
        return False
    if kind == "video":
        return (len(head) >= 12 and head[4:8] == b"ftyp") or head.startswith(b"\x1a\x45\xdf\xa3") or head.startswith(b"RIFF")
    if kind == "image":
        return (
            head.startswith(b"\x89PNG\r\n\x1a\n")
            or head.startswith(b"\xff\xd8\xff")
            or head.startswith((b"GIF87a", b"GIF89a"))
            or (head.startswith(b"RIFF") and len(head) >= 12 and head[8:12] == b"WEBP")
            or (len(head) >= 12 and head[4:8] == b"ftyp")
        )
    if kind == "audio":
        return (
            head.startswith(b"\x02#!SILK_V3")
            or head.startswith(b"#!SILK_V3")
            or head.startswith(b"#!AMR")
            or head.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"OggS", b"fLaC"))
            or (head.startswith(b"RIFF") and len(head) >= 12 and head[8:12] == b"WAVE")
            or (len(head) >= 12 and head[4:8] == b"ftyp")
        )
    return True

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

    # --- 1. Plaintext `local_storage_index.db` + `Caches/` (Cached Media & Files) ---

    def _scan_recent_cache_dir(
        self,
        subdir: str,
        *,
        since_ts: float = 0.0,
        limit: int = 30,
    ) -> List[Path]:
        """Fast mtime-bounded scan of the latest 2 YYYY-MM subfolders under `Profiles/<prof>/Caches/<subdir>`.

        Uses `os.scandir()` and sorts hash subdirectories newest-first before descending into at most
        `max(limit * 3, 60)` directories so large image caches (1,000+ hash dirs) resolve in milliseconds
        even on a cold filesystem cache.
        """
        prof = self.discover_active_profile()
        if not prof:
            return []
        base = self.documents_root / "Profiles" / prof / "Caches" / subdir
        if not base.is_dir():
            return []
        try:
            month_entries: List[Tuple[float, str]] = []
            with os.scandir(base) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False):
                        try:
                            month_entries.append((e.stat(follow_symlinks=False).st_mtime, e.path))
                        except OSError:
                            continue
            month_entries.sort(key=lambda x: -x[0])
            month_dirs = [p for _, p in month_entries[:2]]
        except OSError:
            return []

        max_subdirs = max(int(limit) * 3, 60)
        found: List[Tuple[float, Path]] = []
        sub_cands: List[Tuple[float, str]] = []
        for mdir in month_dirs:
            try:
                with os.scandir(mdir) as it:
                    for entry in it:
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if entry.is_file(follow_symlinks=False):
                            if st.st_mtime >= since_ts:
                                found.append((st.st_mtime, Path(entry.path)))
                        elif entry.is_dir(follow_symlinks=False):
                            if since_ts > 0 and st.st_mtime < (since_ts - 60.0):
                                continue
                            sub_cands.append((st.st_mtime, entry.path))
            except OSError:
                continue

        sub_cands.sort(key=lambda x: -x[0])
        for _, spath in sub_cands[:max_subdirs]:
            try:
                with os.scandir(spath) as it:
                    for leaf in it:
                        if leaf.is_file(follow_symlinks=False):
                            try:
                                mt = leaf.stat(follow_symlinks=False).st_mtime
                            except OSError:
                                continue
                            if mt >= since_ts:
                                found.append((mt, Path(leaf.path)))
            except OSError:
                continue

        found.sort(key=lambda x: -x[0])
        return [p for _, p in found[: max(1, limit)]]

    def find_cached_media(
        self,
        *,
        media_types: Optional[Sequence[str]] = None,
        filename: Optional[str] = None,
        ext: Optional[str] = None,
        min_size: int = 0,
        max_size: Optional[int] = None,
        since_ts: Optional[float] = None,
        include_duration: bool = False,
        only_existing: bool = True,
        exclude_paths: Optional[Sequence[str]] = None,
        order: str = "desc",
        limit: int = 30,
    ) -> List[Dict[str, Any]]:
        """Query WeCom's plaintext `local_storage_index.db` (+ recent `Caches/` folders) for cached local media/files."""
        norm_types = {str(t).strip().lower() for t in (media_types or []) if str(t).strip()} or None
        excl_paths: set[str] = set()
        for ep in (exclude_paths or ()):
            s = str(ep or "").strip()
            if s:
                excl_paths.add(s)
                try:
                    excl_paths.add(str(Path(s).expanduser().resolve()))
                except OSError:
                    pass
        allowed_exts: Optional[Tuple[str, ...]] = None
        if norm_types:
            exts_acc: List[str] = []
            for t in norm_types:
                exts_acc.extend(MEDIA_TYPE_EXTENSIONS.get(t, ()))
            allowed_exts = tuple(dict.fromkeys(exts_acc))

        db_path = self.storage_index_path
        root_resolved = self.documents_root.resolve()
        seen_paths: set[str] = set()
        results: List[Dict[str, Any]] = []

        def _append_candidate(abs_path: Path, rel_path: str, md5_val: str, db_size: int = 0) -> None:
            key = str(abs_path)
            if key in seen_paths or key in excl_paths:
                return
            try:
                abs_path.relative_to(root_resolved)
            except ValueError:
                return
            exists = abs_path.is_file()
            if only_existing and not exists:
                return
            ext_low = abs_path.suffix.lower()
            if ext:
                want_ext = ext.strip().lower()
                if want_ext and not want_ext.startswith("."):
                    want_ext = "." + want_ext
                if ext_low != want_ext:
                    return
            if filename and filename.strip().lower() not in abs_path.name.lower() and filename.strip().lower() not in rel_path.lower():
                return
            kind = classify_media_kind(ext_low, rel_path)
            if norm_types and kind not in norm_types:
                return

            mtime_ts = 0.0
            mtime_iso = ""
            actual_size = int(db_size or 0)
            if exists:
                try:
                    st = abs_path.stat()
                    actual_size = st.st_size
                    mtime_ts = float(st.st_mtime)
                    mtime_iso = _format_epoch(int(mtime_ts))
                except OSError:
                    if only_existing:
                        return
            if min_size > 0 and actual_size < int(min_size):
                return
            if max_size is not None and max_size >= 0 and actual_size > int(max_size):
                return
            if since_ts is not None and since_ts > 0 and mtime_ts < float(since_ts):
                return

            item: Dict[str, Any] = {
                "kind": kind,
                "md5": md5_val,
                "filename": abs_path.name,
                "ext": ext_low,
                "rel_path": rel_path,
                "path": key,
                "size_bytes": actual_size,
                "exists": exists,
                "mtime": mtime_iso,
                "mtime_ts": round(mtime_ts, 3),
            }
            if include_duration and exists and kind == "video" and ext_low in (".mp4", ".mov", ".m4v"):
                dur = mp4_duration_seconds(abs_path)
                if dur is not None:
                    item["duration_seconds"] = dur
            seen_paths.add(key)
            results.append(item)

        # 1. Check live `Caches/` subdirectories first when looking for recent arrivals or type-specific caches (zero WAL lag!)
        if since_ts is not None or (norm_types and norm_types & {"video", "image", "audio"}):
            subdirs: List[str] = []
            if not norm_types or "video" in norm_types:
                subdirs.append("Videos")
            if not norm_types or "file" in norm_types:
                subdirs.append("Files")
            if not norm_types or "image" in norm_types:
                subdirs.append("Images")
            if not norm_types or "audio" in norm_types:
                subdirs.append("Voices")
            for sd in subdirs:
                for cand in self._scan_recent_cache_dir(sd, since_ts=float(since_ts or 0.0), limit=max(limit * 2, 30)):
                    try:
                        rel = str(cand.resolve().relative_to(root_resolved))
                    except ValueError:
                        continue
                    _append_candidate(cand.resolve(), rel, "", 0)

        # 2. Query plaintext `local_storage_index.db` (`MD5Record`)
        if is_plaintext_sqlite(db_path):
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
            elif allowed_exts or norm_types:
                or_parts: List[str] = []
                for e in (allowed_exts or ()):
                    or_parts.append("LOWER(rel_path) LIKE ?")
                    params.append(f"%{e}")
                if norm_types and "image" in norm_types:
                    or_parts.append("LOWER(rel_path) LIKE ?")
                    params.append("%/caches/images/%")
                if norm_types and "audio" in norm_types:
                    or_parts.append("LOWER(rel_path) LIKE ?")
                    params.append("%/caches/voices/%")
                if norm_types and "video" in norm_types:
                    or_parts.append("LOWER(rel_path) LIKE ?")
                    params.append("%/caches/videos/%")
                if or_parts:
                    clauses.append(f"({' OR '.join(or_parts)})")
            if min_size > 0:
                clauses.append("size >= ?")
                params.append(int(min_size))
            if max_size is not None and max_size >= 0:
                clauses.append("size <= ?")
                params.append(int(max_size))

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            fetch_lim = max(1, min(600, int(limit) * (4 if (only_existing or since_ts) else 1)))
            sql = f"SELECT md5, rel_path, size FROM MD5Record {where_sql} ORDER BY rowid DESC LIMIT ?"
            params.append(fetch_lim)

            try:
                with open_readonly_sqlite(db_path) as conn:
                    rows = conn.execute(sql, params).fetchall()
            except Exception:
                rows = []

            for r in rows:
                rel_path = str(r["rel_path"] or "").lstrip("/")
                if not rel_path:
                    continue
                abs_path = (self.documents_root / rel_path).resolve()
                _append_candidate(abs_path, rel_path, str(r["md5"] or ""), int(r["size"] or 0))

        results.sort(key=lambda x: (-float(x.get("mtime_ts") or 0.0), -int(x.get("size_bytes") or 0)))
        top = results[: max(1, int(limit))]
        if str(order).lower() == "asc":
            top.sort(key=lambda x: (float(x.get("mtime_ts") or 0.0), str(x.get("path") or "")))
        return top

    def resolve_recent_video(
        self,
        *,
        duration_seconds: Optional[float] = None,
        duration_tolerance: float = 2.5,
        since_ts: Optional[float] = None,
        exclude_paths: Optional[Sequence[str]] = None,
        limit: int = 30,
    ) -> Optional[Dict[str, Any]]:
        """Resolve a recently cached plaintext MP4/MOV video by duration (`moov->mvhd`) and/or recency."""
        cands = self.find_cached_media(
            media_types=["video"],
            since_ts=since_ts,
            min_size=1024,
            include_duration=True,
            only_existing=True,
            exclude_paths=exclude_paths,
            limit=max(10, limit),
        )
        matched: List[Tuple[float, float, Dict[str, Any]]] = []
        for item in cands:
            p = Path(item["path"])
            if not has_valid_media_magic(p, "video"):
                continue
            dur = item.get("duration_seconds")
            if duration_seconds is not None and duration_seconds > 0:
                if dur is None:
                    continue
                diff = abs(float(dur) - float(duration_seconds))
                if diff > float(duration_tolerance):
                    continue
                matched.append((diff, -float(item.get("mtime_ts") or 0.0), item))
            else:
                matched.append((0.0, -float(item.get("mtime_ts") or 0.0), item))
        if not matched:
            return None
        matched.sort(key=lambda x: (round(x[0], 2), x[1]))
        return matched[0][2]

    def resolve_recent_image(
        self,
        *,
        since_ts: Optional[float] = None,
        exclude_paths: Optional[Sequence[str]] = None,
        min_size: int = 512,
        limit: int = 20,
    ) -> Optional[Dict[str, Any]]:
        """Resolve the latest plaintext cached image (including extensionless JPEGs/PNGs) in `Caches/Images/`."""
        cands = self.find_cached_media(
            media_types=["image"],
            since_ts=since_ts,
            min_size=min_size,
            only_existing=True,
            exclude_paths=exclude_paths,
            limit=max(10, limit),
        )
        for item in cands:
            if has_valid_media_magic(Path(item["path"]), "image"):
                return item
        return None

    def resolve_recent_voice(
        self,
        *,
        since_ts: Optional[float] = None,
        exclude_paths: Optional[Sequence[str]] = None,
        min_size: int = 128,
        limit: int = 20,
    ) -> Optional[Dict[str, Any]]:
        """Resolve the latest plaintext SILK_V3/AMR cached voice clip in `Caches/Voices/`."""
        cands = self.find_cached_media(
            media_types=["audio"],
            since_ts=since_ts,
            min_size=min_size,
            only_existing=True,
            exclude_paths=exclude_paths,
            limit=max(10, limit),
        )
        for item in cands:
            if has_valid_media_magic(Path(item["path"]), "audio"):
                return item
        return None

    def wait_for_cached_media(
        self,
        *,
        media_types: Optional[Sequence[str]] = None,
        filename: Optional[str] = None,
        ext: Optional[str] = None,
        since_ts: Optional[float] = None,
        duration_seconds: Optional[float] = None,
        duration_tolerance: float = 2.5,
        min_size: int = 1,
        wait_seconds: float = 15.0,
        poll_interval: float = 0.5,
        stable_seconds: float = 0.6,
        copy_to_dir: Optional[str] = None,
        exclude_paths: Optional[Sequence[str]] = None,
        max_items: int = 1,
        settle_window_seconds: float = 0.0,
    ) -> Dict[str, Any]:
        """Wait (lock-free, zero UI) until one or more matching cached media files stabilize, returned in FIFO order.

        Tracks every downloading file independently so rapid bursts and out-of-order completions (large slow
        videos alongside small fast videos) never block or skip earlier files.
        """
        eff_since = float(since_ts) if since_ts is not None else (time.time() - 5.0)
        wait_s = max(0.0, min(120.0, float(wait_seconds)))
        poll_s = max(0.05, min(5.0, float(poll_interval)))
        stable_s = max(0.0, min(5.0, float(stable_seconds)))
        target_max = max(1, min(50, int(max_items or 1)))
        settle_win_s = max(0.0, min(15.0, float(settle_window_seconds or 0.0)))
        deadline = time.perf_counter() + wait_s
        need_dur = duration_seconds is not None and float(duration_seconds) > 0

        # Track first-seen size + timestamp for stability verification across ALL concurrent downloads
        stability: Dict[str, Tuple[int, float]] = {}
        first_ready_mono: Optional[float] = None

        def _materialize(item: Dict[str, Any]) -> Dict[str, Any]:
            result = dict(item)
            if copy_to_dir:
                p = Path(result["path"])
                dest_dir = Path(copy_to_dir).expanduser().resolve()
                dest_dir.mkdir(parents=True, exist_ok=True)
                stored_name = f"cache_{uuid.uuid4().hex[:8]}_{p.name}"
                dest_path = dest_dir / stored_name
                shutil.copy2(p, dest_path)
                result["source_path"] = result["path"]
                result["path"] = str(dest_path)
                result["stored_name"] = stored_name
                result["copied"] = True
            return result

        while True:
            # Always evaluate candidates in chronological FIFO order (oldest ready first) to prevent burst skips!
            cands = self.find_cached_media(
                media_types=media_types,
                filename=filename,
                ext=ext,
                min_size=max(1, int(min_size)),
                since_ts=eff_since,
                include_duration=True if (need_dur or not media_types or "video" in (media_types or ())) else False,
                only_existing=True,
                exclude_paths=exclude_paths,
                order="asc",
                limit=max(50, target_max * 2),
            )
            now_mono = time.perf_counter()
            ready_items: List[Dict[str, Any]] = []
            inflight_count = 0

            for item in cands:
                p = Path(item["path"])
                kind = str(item.get("kind") or "file")
                cur_sz = int(item.get("size_bytes") or 0)
                if cur_sz < max(1, int(min_size)):
                    continue
                if not has_valid_media_magic(p, kind):
                    stability[item["path"]] = (cur_sz, now_mono)
                    inflight_count += 1
                    continue
                if need_dur:
                    dur = item.get("duration_seconds")
                    if dur is None or abs(float(dur) - float(duration_seconds)) > float(duration_tolerance):
                        continue
                prev = stability.get(item["path"])
                if prev is None or prev[0] != cur_sz:
                    stability[item["path"]] = (cur_sz, now_mono)
                    if stable_s > 0:
                        inflight_count += 1
                        continue
                elif (now_mono - prev[1]) < stable_s:
                    inflight_count += 1
                    continue
                ready_items.append(item)

            if ready_items:
                if first_ready_mono is None:
                    first_ready_mono = now_mono
                settle_done = (settle_win_s <= 0.0) or ((now_mono - first_ready_mono) >= settle_win_s)
                have_enough = len(ready_items) >= target_max
                if have_enough or (settle_done and (target_max == 1 or inflight_count == 0 or (now_mono - first_ready_mono) >= settle_win_s)):
                    batch = [_materialize(x) for x in ready_items[:target_max]]
                    return {
                        "found": True,
                        "timed_out": False,
                        "count": len(batch),
                        "media": batch[0],
                        "items": batch,
                        "inflight_count": inflight_count,
                        "remaining_ready_count": max(0, len(ready_items) - len(batch)),
                    }

            rem = deadline - time.perf_counter()
            if rem <= 0:
                if ready_items:
                    batch = [_materialize(x) for x in ready_items[:target_max]]
                    return {
                        "found": True,
                        "timed_out": False,
                        "count": len(batch),
                        "media": batch[0],
                        "items": batch,
                        "inflight_count": inflight_count,
                        "remaining_ready_count": max(0, len(ready_items) - len(batch)),
                    }
                return {
                    "found": False,
                    "timed_out": True,
                    "count": 0,
                    "media": None,
                    "items": [],
                    "inflight_count": inflight_count,
                    "remaining_ready_count": 0,
                }
            sleep_for = min(poll_s, rem)
            if first_ready_mono is not None and settle_win_s > 0.0:
                settle_rem = settle_win_s - (time.perf_counter() - first_ready_mono)
                if settle_rem > 0:
                    sleep_for = min(sleep_for, settle_rem)
            time.sleep(max(0.02, sleep_for))

    def resolve_cached_file(
        self,
        filename: str,
        *,
        approx_size_bytes: Optional[int] = None,
        size_tolerance_ratio: float = 0.20,
        exclude_paths: Optional[Sequence[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Resolve an exact cached file on disk by filename (and optional approximate size) with zero UI clicks."""
        clean = Path((filename or "").strip()).name
        if not clean or clean in (".", ".."):
            return None
        db_path = self.storage_index_path
        if not is_plaintext_sqlite(db_path):
            return None
        excl_paths = {str(Path(s).expanduser().resolve()) for s in (exclude_paths or ()) if str(s or "").strip()} | {
            str(s).strip() for s in (exclude_paths or ()) if str(s or "").strip()
        }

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
            if str(abs_path) in excl_paths:
                continue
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
