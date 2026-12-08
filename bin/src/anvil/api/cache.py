"""Persistent SQLite WAL + in-memory LRU read cache and single-flight coalescer for API v2."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future
from datetime import UTC, datetime
from pathlib import Path

from anvil.cli._helpers import resolve_enrolled_state_dir
from anvil.web import Repository

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS read_cache (
    repo_id TEXT NOT NULL,
    entry_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (repo_id, entry_key)
);
CREATE INDEX IF NOT EXISTS idx_read_cache_repo_fp
    ON read_cache (repo_id, fingerprint);
"""


def _is_native_snapshot_repo(repo: Repository) -> bool:
    return bool(repo.reader_argv) and repo.reader_argv[1:] == [
        "-I",
        "-m",
        "anvil.cli",
        "project",
        "snapshot",
        "--json",
    ]


def _stat_token(path: Path) -> tuple[int, int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_mtime_ns))


def _wal_stat_token(path: Path) -> tuple[int, int, int, int] | None:
    """Ignore missing or 0-byte WAL files created transiently by read-only SQLite opens."""
    token = _stat_token(path)
    if token is None or token[2] == 0:
        return None
    return token


class WebReadIndex:
    """Stat-fingerprinted SQLite + memory LRU cache and single-flight gate for API v2 reads."""

    def __init__(self, cache_path: Path, *, max_memory_entries: int = 256) -> None:
        self._cache_path = cache_path
        self._max_memory_entries = max(16, int(max_memory_entries))
        self._lock = threading.Lock()
        self._db_lock = threading.Lock()
        self._memory: OrderedDict[tuple[str, str, str], bytes] = OrderedDict()
        self._inflight: dict[tuple[str, str, str], Future[bytes]] = {}
        self._state_dir_cache: dict[str, Path] = {}
        self._conn: sqlite3.Connection | None = None
        self._closed = False

    def _ensure_connection(self) -> sqlite3.Connection | None:
        if self._closed:
            return None
        if self._conn is not None:
            return self._conn
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self._cache_path), check_same_thread=False)
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA busy_timeout = 2000")
            conn.executescript(_SCHEMA_SQL)
            conn.commit()
            self._conn = conn
            return conn
        except (sqlite3.Error, OSError):
            return None

    def _resolve_state_dir(self, repo: Repository) -> Path | None:
        repo_root = Path(repo.root)
        if not repo_root.is_dir():
            return None
        with self._lock:
            cached = self._state_dir_cache.get(repo.root)
        if cached is not None and (cached / "state.db").is_file():
            return cached
        try:
            resolved = resolve_enrolled_state_dir(repo_root)
        except (OSError, RuntimeError, ValueError):
            return None
        if not (resolved / "state.db").is_file() or not (resolved / "events.jsonl").is_file():
            return None
        with self._lock:
            self._state_dir_cache[repo.root] = resolved
        return resolved

    def compute_repo_fingerprint(self, repo: Repository) -> str | None:
        """Compute deterministic cache fingerprint for native repos, or None to bypass cache."""
        if not _is_native_snapshot_repo(repo):
            return None
        state_dir = self._resolve_state_dir(repo)
        if state_dir is None:
            return None
        db_stat = _stat_token(state_dir / "state.db")
        events_stat = _stat_token(state_dir / "events.jsonl")
        if db_stat is None or events_stat is None:
            return None
        wal_stat = _wal_stat_token(state_dir / "state.db-wal")
        prd_md_stat = _stat_token(state_dir / "prd.md")
        prds_dir = state_dir / "prds"
        prds_stat = _stat_token(prds_dir)
        prd_entries: list[tuple[str, int, int]] = []
        if prds_stat is not None and prds_dir.is_dir():
            try:
                with os.scandir(prds_dir) as it:
                    for entry in it:
                        if entry.name.endswith(".md"):
                            try:
                                st = entry.stat()
                                prd_entries.append(
                                    (entry.name, int(st.st_size), int(st.st_mtime_ns))
                                )
                            except OSError:
                                pass
                prd_entries.sort()
            except OSError:
                pass

        digest = hashlib.sha256()
        material = repr(
            (
                repo.id,
                repo.root,
                repo.label,
                repo.project_id,
                repo.expected_schema_version,
                tuple(repo.reader_argv),
                str(state_dir),
                db_stat,
                wal_stat,
                events_stat,
                prd_md_stat,
                prds_stat,
                tuple(prd_entries),
            )
        ).encode("utf-8")
        digest.update(material)
        return digest.hexdigest()

    def _put_memory(self, key: tuple[str, str, str], payload: bytes) -> None:
        with self._lock:
            self._memory[key] = payload
            self._memory.move_to_end(key)
            while len(self._memory) > self._max_memory_entries:
                self._memory.popitem(last=False)

    def get_bytes(self, repo_id: str, entry_key: str, fingerprint: str) -> bytes | None:
        """Fetch cached UTF-8 JSON bytes from memory LRU or persistent SQLite index."""
        mem_key = (repo_id, entry_key, fingerprint)
        with self._lock:
            hit = self._memory.get(mem_key)
            if hit is not None:
                self._memory.move_to_end(mem_key)
                return hit

        with self._db_lock:
            conn = self._ensure_connection()
            if conn is None:
                return None
            try:
                row = conn.execute(
                    "SELECT payload_json FROM read_cache "
                    "WHERE repo_id = ? AND entry_key = ? AND fingerprint = ?",
                    (repo_id, entry_key, fingerprint),
                ).fetchone()
            except sqlite3.Error:
                return None
        if row is None or not isinstance(row[0], str):
            return None
        payload = row[0].encode("utf-8")
        self._put_memory(mem_key, payload)
        return payload

    def put_bytes(
        self, repo_id: str, entry_key: str, fingerprint: str, payload: bytes
    ) -> None:
        """Persist UTF-8 JSON bytes into memory LRU and SQLite read cache."""
        mem_key = (repo_id, entry_key, fingerprint)
        self._put_memory(mem_key, payload)
        try:
            payload_text = payload.decode("utf-8")
        except UnicodeDecodeError:
            return
        now_iso = datetime.now(UTC).isoformat()
        with self._db_lock:
            conn = self._ensure_connection()
            if conn is None:
                return
            try:
                conn.execute(
                    "DELETE FROM read_cache WHERE repo_id = ? AND fingerprint != ?",
                    (repo_id, fingerprint),
                )
                conn.execute(
                    "INSERT INTO read_cache "
                    "(repo_id, entry_key, fingerprint, payload_json, updated_at) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(repo_id, entry_key) DO UPDATE SET "
                    "fingerprint = excluded.fingerprint, "
                    "payload_json = excluded.payload_json, "
                    "updated_at = excluded.updated_at",
                    (repo_id, entry_key, fingerprint, payload_text, now_iso),
                )
                conn.commit()
            except sqlite3.Error:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass

    def get_or_compute(
        self, repo: Repository, entry_key: str, compute: Callable[[], bytes]
    ) -> bytes:
        """Return cached payload or run single-flight compute and persist the result."""
        fp = self.compute_repo_fingerprint(repo)
        if fp is None:
            return compute()

        cached = self.get_bytes(repo.id, entry_key, fp)
        if cached is not None:
            return cached

        flight_key = (repo.id, entry_key, fp)
        with self._lock:
            # Double check memory under lock before registering single-flight future
            hit = self._memory.get(flight_key)
            if hit is not None:
                self._memory.move_to_end(flight_key)
                return hit
            pending = self._inflight.get(flight_key)
            owner = pending is None
            if pending is None:
                pending = Future()
                self._inflight[flight_key] = pending

        if not owner:
            return pending.result()

        try:
            payload = compute()
            self.put_bytes(repo.id, entry_key, fp, payload)
            pending.set_result(payload)
            return payload
        except BaseException as exc:
            pending.set_exception(exc)
            raise
        finally:
            with self._lock:
                self._inflight.pop(flight_key, None)

    def invalidate_repo(self, repo_id: str) -> None:
        """Evict all cached read entries for one repository."""
        with self._lock:
            stale_keys = [key for key in self._memory if key[0] == repo_id]
            for key in stale_keys:
                self._memory.pop(key, None)
        with self._db_lock:
            conn = self._ensure_connection()
            if conn is None:
                return
            try:
                conn.execute("DELETE FROM read_cache WHERE repo_id = ?", (repo_id,))
                conn.commit()
            except sqlite3.Error:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass

    def close(self) -> None:
        """Close the underlying SQLite cache connection cleanly."""
        with self._db_lock:
            self._closed = True
            conn = self._conn
            self._conn = None
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
