"""Bounded background score job registry and SSE update feed for API v2."""

from __future__ import annotations

import re
import secrets
import threading
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from anvil.redaction import redact_secrets
from anvil.web import Repository, WebError

from .models import ApiV2Error, ScoreExpansionCandidateV2, ScoreJobStatusV2

_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
MAX_CONCURRENT_SCORE_JOBS = 2
MAX_ACTIVE_SCORE_JOBS = 8
MAX_RETAINED_SCORE_JOBS = 64
MAX_REPO_JOB_LIST = 20


def _sanitize_job_error(message: str, repository: Repository, *, fallback: str) -> str:
    cleaned = redact_secrets(message or "")
    for value in (repository.root, str(Path.home())):
        if value:
            cleaned = cleaned.replace(value, "[path]")
    cleaned = cleaned.strip()
    return cleaned[:1024] if cleaned else fallback


class ScoreJobManager:
    """Manage bounded async score dispatches without holding HTTP request slots."""

    def __init__(
        self,
        *,
        shutdown_event: threading.Event | None = None,
        max_concurrent: int = MAX_CONCURRENT_SCORE_JOBS,
        max_active: int = MAX_ACTIVE_SCORE_JOBS,
        max_retained: int = MAX_RETAINED_SCORE_JOBS,
    ) -> None:
        self._shutdown_event = shutdown_event or threading.Event()
        self._slots = threading.BoundedSemaphore(max_concurrent)
        self._max_active = max_active
        self._max_retained = max_retained
        self._lock = threading.Lock()
        self._jobs: dict[str, ScoreJobStatusV2] = {}
        self._order: deque[str] = deque()
        self._seq = 0
        self._updates: deque[tuple[int, ScoreJobStatusV2]] = deque(maxlen=256)

    def _record_update_locked(self, status: ScoreJobStatusV2) -> None:
        self._jobs[status.job_id] = status
        self._seq += 1
        self._updates.append((self._seq, status))

    def _evict_if_needed_locked(self) -> None:
        while len(self._jobs) >= self._max_retained and self._order:
            candidate_id = None
            for jid in self._order:
                job = self._jobs.get(jid)
                if job is not None and job.state in {"succeeded", "failed"}:
                    candidate_id = jid
                    break
            if candidate_id is None:
                break
            self._order.remove(candidate_id)
            self._jobs.pop(candidate_id, None)

    def submit(
        self,
        *,
        repository: Repository,
        actor: str,
        binding: dict[str, Any],
        runner: Callable[[Repository, str, dict[str, Any]], dict[str, Any]],
    ) -> ScoreJobStatusV2:
        if self._shutdown_event.is_set():
            raise WebError("server_shutdown", "Server is shutting down.")

        job_id = secrets.token_hex(16)
        queued_at = datetime.now(UTC).isoformat()
        initial = ScoreJobStatusV2(
            job_id=job_id,
            repository_id=repository.id,
            state="queued",
            prd_id=binding.get("prd_id"),
            all_prds=bool(binding.get("all_prds", False)),
            task_id=binding.get("task_id"),
            rescore=bool(binding.get("rescore", False)),
            use_llm=bool(binding.get("use_llm", False)),
            provider=binding.get("provider"),
            model=binding.get("model"),
            reasoning_effort=binding.get("reasoning_effort"),
            queued_at=queued_at,
        )

        with self._lock:
            active_count = sum(
                1 for item in self._jobs.values() if item.state in {"queued", "running"}
            )
            if active_count >= self._max_active:
                raise WebError("busy", "Too many active scoring jobs. Try again shortly.")
            self._evict_if_needed_locked()
            self._order.append(job_id)
            self._record_update_locked(initial)

        def _worker() -> None:
            acquired = False
            try:
                while not self._shutdown_event.is_set():
                    if self._slots.acquire(timeout=0.1):
                        acquired = True
                        break
                if not acquired:
                    with self._lock:
                        cur = self._jobs.get(job_id, initial)
                        self._record_update_locked(
                            cur.model_copy(
                                update={
                                    "state": "failed",
                                    "finished_at": datetime.now(UTC).isoformat(),
                                    "error_code": "server_shutdown",
                                    "error_message": "Server stopped before scoring started.",
                                }
                            )
                        )
                    return

                started_at = datetime.now(UTC).isoformat()
                with self._lock:
                    cur = self._jobs.get(job_id, initial)
                    self._record_update_locked(
                        cur.model_copy(update={"state": "running", "started_at": started_at})
                    )

                result = runner(repository, actor, binding)
                raw_queue = result.get("expansion_queue") or []
                queue_items = [
                    ScoreExpansionCandidateV2.model_validate(item) for item in raw_queue
                ]
                finished_at = datetime.now(UTC).isoformat()
                with self._lock:
                    cur = self._jobs.get(job_id, initial)
                    self._record_update_locked(
                        cur.model_copy(
                            update={
                                "state": "succeeded",
                                "finished_at": finished_at,
                                "scored_count": int(result.get("count", 0)),
                                "scored_task_ids": [
                                    str(tid) for tid in (result.get("scored_task_ids") or [])
                                ],
                                "provider_used": (
                                    str(result["provider_used"])
                                    if result.get("provider_used") is not None
                                    else None
                                ),
                                "expansion_queue": queue_items,
                            }
                        )
                    )
            except WebError as exc:
                finished_at = datetime.now(UTC).isoformat()
                with self._lock:
                    cur = self._jobs.get(job_id, initial)
                    self._record_update_locked(
                        cur.model_copy(
                            update={
                                "state": "failed",
                                "finished_at": finished_at,
                                "error_code": exc.code[:128],
                                "error_message": _sanitize_job_error(
                                    str(exc),
                                    repository,
                                    fallback="Background scoring failed.",
                                ),
                            }
                        )
                    )
            except Exception:
                finished_at = datetime.now(UTC).isoformat()
                with self._lock:
                    cur = self._jobs.get(job_id, initial)
                    self._record_update_locked(
                        cur.model_copy(
                            update={
                                "state": "failed",
                                "finished_at": finished_at,
                                "error_code": "score_failed",
                                "error_message": (
                                    "Background scoring failed. Inspect repository state and retry."
                                ),
                            }
                        )
                    )
            finally:
                if acquired:
                    self._slots.release()

        thread = threading.Thread(target=_worker, name=f"anvil-score-{job_id[:8]}", daemon=True)
        thread.start()
        return initial

    def get(self, repository_id: str, job_id: str) -> ScoreJobStatusV2:
        if _JOB_ID_RE.fullmatch(job_id) is None:
            raise ApiV2Error("invalid_identifier", "Invalid job_id identifier.", status_code=400)
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None or job.repository_id != repository_id:
            raise ApiV2Error("job_not_found", "Scoring job was not found.", status_code=404)
        return job

    def list_for_repo(self, repository_id: str) -> list[ScoreJobStatusV2]:
        with self._lock:
            items = [
                self._jobs[jid]
                for jid in reversed(self._order)
                if jid in self._jobs and self._jobs[jid].repository_id == repository_id
            ]
        return items[:MAX_REPO_JOB_LIST]

    def list_all(self, *, limit: int = 32) -> list[ScoreJobStatusV2]:
        with self._lock:
            items = [self._jobs[jid] for jid in reversed(self._order) if jid in self._jobs]
        return items[: max(0, limit)]

    def current_seq(self) -> int:
        with self._lock:
            return self._seq

    def updates_since(
        self, seq: int, *, repository_id: str | None = None
    ) -> tuple[int, list[ScoreJobStatusV2]]:
        with self._lock:
            latest = self._seq
            matched = [
                status
                for item_seq, status in self._updates
                if item_seq > seq
                and (repository_id is None or status.repository_id == repository_id)
            ]
        return latest, matched
