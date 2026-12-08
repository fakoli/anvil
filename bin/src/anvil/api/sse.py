"""Read-only SSE frontier watcher streaming events.jsonl changes for API v2."""

from __future__ import annotations

import hashlib
import selectors
import socket
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import TYPE_CHECKING, Any

from anvil.cli._helpers import resolve_enrolled_state_dir
from anvil.web import Repository, load_runtime_config, workspaces_path

from .models import FrontierEventV2, FrontierRepoStateV2

if TYPE_CHECKING:
    from anvil.web import WebHTTPServer

    from .score_jobs import ScoreJobManager

DEFAULT_POLL_INTERVAL_SECONDS = 0.25
DEFAULT_KEEPALIVE_INTERVAL_SECONDS = 15.0
_STREAM_CHUNK_BYTES = 65_536
_FULL_HASH_MAX_BYTES = 33_554_432
_TAIL_HASH_BYTES = 65_536


def _optional_stat_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (int(st.st_ino), int(st.st_size), int(st.st_mtime_ns))


def _wal_stat_sig(path: Path) -> tuple[int, int, int] | None:
    """Ignore missing or 0-byte WAL files created transiently by read-only SQLite opens."""
    sig = _optional_stat_sig(path)
    if sig is None or sig[1] == 0:
        return None
    return sig


def _state_revision_tag(state_dir: Path) -> str | None:
    parts = (
        _optional_stat_sig(state_dir / "events.jsonl"),
        _optional_stat_sig(state_dir / "state.db"),
        _wal_stat_sig(state_dir / "state.db-wal"),
    )
    if parts[0] is None and parts[1] is None:
        return None
    return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()[:16]


class FrontierTracker:
    """Stat-cached, lock-free events.jsonl and SQLite/WAL frontier monitor."""

    def __init__(self, config_path: Path, *, repository_id: str | None = None) -> None:
        self._config_path = config_path
        self._ws_path = workspaces_path(config_path)
        self._repository_id = repository_id
        self._config_sig: tuple[tuple[int, int, int] | None, tuple[int, int, int] | None] | None = (
            None
        )
        self._cached_repos: list[Repository] = []
        self._path_cache: dict[str, tuple[str, Path]] = {}
        self._stat_cache: dict[str, tuple[str, int, int, int | None, str]] = {}
        self._last_signature: (
            tuple[tuple[str, str, bool, int | None, str | None, int | None, str | None], ...]
            | None
        ) = None

    def _target_repos(self) -> list[Repository]:
        sig = (
            _optional_stat_sig(self._config_path),
            _optional_stat_sig(self._ws_path),
        )
        if sig != self._config_sig:
            try:
                repos = load_runtime_config(self._config_path).repositories
            except (OSError, ValueError):
                return []
            self._config_sig = sig
            self._cached_repos = repos
        repos = self._cached_repos
        if self._repository_id is not None:
            return [repo for repo in repos if repo.id == self._repository_id]
        return repos

    def _events_path(self, repo: Repository) -> Path | None:
        cached = self._path_cache.get(repo.id)
        if cached is not None and cached[0] == repo.root:
            return cached[1]
        repo_root = Path(repo.root)
        if not repo_root.is_dir():
            return None
        try:
            events_path = resolve_enrolled_state_dir(repo_root) / "events.jsonl"
        except (OSError, RuntimeError, ValueError):
            return None
        self._path_cache[repo.id] = (repo.root, events_path)
        return events_path

    def _scan_repo(self, repo: Repository) -> FrontierRepoStateV2:
        events_path = self._events_path(repo)
        if events_path is None:
            return FrontierRepoStateV2(repository_id=repo.id, available=False)
        try:
            stat = events_path.stat()
        except OSError:
            self._path_cache.pop(repo.id, None)
            events_path = self._events_path(repo)
            if events_path is None:
                return FrontierRepoStateV2(repository_id=repo.id, available=False)
            try:
                stat = events_path.stat()
            except OSError:
                return FrontierRepoStateV2(repository_id=repo.id, available=False)

        path_str = str(events_path)
        size_bytes = int(stat.st_size)
        mtime_ns = int(stat.st_mtime_ns)
        cached = self._stat_cache.get(repo.id)
        if (
            cached is not None
            and cached[0] == path_str
            and cached[1] == size_bytes
            and cached[2] == mtime_ns
        ):
            event_count: int | None = cached[3]
            frontier_sha256: str = cached[4]
        else:
            maybe_count, maybe_sha = _hash_and_count_events(events_path)
            if maybe_sha is None:
                return FrontierRepoStateV2(repository_id=repo.id, available=False)
            event_count, frontier_sha256 = maybe_count, maybe_sha
            self._stat_cache[repo.id] = (
                path_str,
                size_bytes,
                mtime_ns,
                event_count,
                frontier_sha256,
            )
        rev_tag = _state_revision_tag(events_path.parent)
        return FrontierRepoStateV2(
            repository_id=repo.id,
            available=True,
            event_count=event_count,
            frontier_sha256=frontier_sha256,
            size_bytes=size_bytes,
            state_revision_tag=rev_tag,
        )

    def snapshot(self) -> FrontierEventV2:
        repos = self._target_repos()
        states = [self._scan_repo(repo) for repo in repos]
        self._last_signature = _signature(repos, states)
        return FrontierEventV2(
            observed_at=datetime.now(UTC).isoformat(),
            repositories=states,
        )

    def poll(self) -> FrontierEventV2 | None:
        repos = self._target_repos()
        states = [self._scan_repo(repo) for repo in repos]
        sig = _signature(repos, states)
        if sig == self._last_signature:
            return None
        self._last_signature = sig
        return FrontierEventV2(
            observed_at=datetime.now(UTC).isoformat(),
            repositories=states,
        )


def _signature(
    repos: list[Repository],
    states: list[FrontierRepoStateV2],
) -> tuple[tuple[str, str, bool, int | None, str | None, int | None, str | None], ...]:
    labels = {repo.id: repo.label for repo in repos}
    return tuple(
        (
            s.repository_id,
            labels.get(s.repository_id, ""),
            s.available,
            s.event_count,
            s.frontier_sha256,
            s.size_bytes,
            s.state_revision_tag,
        )
        for s in states
    )


def _hash_and_count_events(events_path: Path) -> tuple[int | None, str | None]:
    digest = hashlib.sha256()
    lines = 0
    last_byte = b""
    try:
        size = events_path.stat().st_size
        if size > _FULL_HASH_MAX_BYTES:
            with events_path.open("rb") as fh:
                fh.seek(max(0, size - _TAIL_HASH_BYTES))
                tail = fh.read(_TAIL_HASH_BYTES)
            digest.update(f"tail:{size}:".encode("ascii"))
            digest.update(tail)
            return None, digest.hexdigest()
        with events_path.open("rb") as fh:
            while True:
                chunk = fh.read(_STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
                lines += chunk.count(b"\n")
                last_byte = chunk[-1:]
    except OSError:
        return None, None
    if last_byte and last_byte != b"\n":
        lines += 1
    return lines, digest.hexdigest()


def _event_frame_id(payload_json: str) -> str:
    return hashlib.sha256(payload_json.encode("utf-8")).hexdigest()[:16]


def format_sse_event(event: str, data: str, *, event_id: str | None = None) -> bytes:
    """Format one Server-Sent Events frame safely."""
    lines = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    for line in data.splitlines() or ["{}"]:
        lines.append(f"data: {line}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def _client_disconnected(sock: Any) -> bool:
    if not isinstance(sock, socket.socket):
        return False
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(sock, selectors.EVENT_READ)
            ready = selector.select(timeout=0.0)
    except (OSError, ValueError):
        return True
    if not ready:
        return False
    try:
        peeked = sock.recv(1, socket.MSG_PEEK)
        return peeked == b""
    except BlockingIOError:
        return False
    except OSError:
        return True


def stream_sse_events(
    handler: BaseHTTPRequestHandler,
    server: WebHTTPServer,
    *,
    config_path: Path,
    shutdown_event: threading.Event,
    repository_id: str | None = None,
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    keepalive_interval: float = DEFAULT_KEEPALIVE_INTERVAL_SECONDS,
    score_jobs: ScoreJobManager | None = None,
) -> None:
    """Stream SSE hello, frontier updates, and keepalives until client disconnect or shutdown."""
    tracker = FrontierTracker(config_path, repository_id=repository_id)
    initial = tracker.snapshot()
    initial_json = initial.model_dump_json()
    last_job_seq = score_jobs.current_seq() if score_jobs is not None else 0

    handler.close_connection = True
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Connection", "close")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-Accel-Buffering", "no")
    handler.end_headers()

    try:
        handler.connection.settimeout(10.0)
        handler.wfile.write(
            format_sse_event("hello", initial_json, event_id=_event_frame_id(initial_json))
        )
        handler.wfile.flush()
        last_write = time.monotonic()

        while not shutdown_event.is_set():
            if shutdown_event.wait(timeout=poll_interval):
                break
            if _client_disconnected(handler.connection):
                break
            wrote = False
            changed = tracker.poll()
            if changed is not None:
                changed_json = changed.model_dump_json()
                handler.wfile.write(
                    format_sse_event(
                        "frontier", changed_json, event_id=_event_frame_id(changed_json)
                    )
                )
                wrote = True
            if score_jobs is not None:
                last_job_seq, job_updates = score_jobs.updates_since(
                    last_job_seq, repository_id=repository_id
                )
                for job_update in job_updates:
                    job_json = job_update.model_dump_json()
                    handler.wfile.write(
                        format_sse_event(
                            "score_job",
                            job_json,
                            event_id=f"score-{job_update.job_id}-{job_update.state}",
                        )
                    )
                    wrote = True
            if wrote:
                handler.wfile.flush()
                last_write = time.monotonic()
            elif time.monotonic() - last_write >= keepalive_interval:
                handler.wfile.write(b": keepalive\n\n")
                handler.wfile.flush()
                last_write = time.monotonic()
    except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
        return
