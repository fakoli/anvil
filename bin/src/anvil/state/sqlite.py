"""SQLite backend implementing the Backend protocol.

WAL mode + JSONL audit log.  The replay guarantee:
    replay_from_empty(events.jsonl) → state.db identical to original run.

Events are serialised to JSONL *before* the SQLite mutation so that even a
process crash after the JSONL write but before the COMMIT leaves the log
in a state that can be replayed cleanly.

Phase 2 note: only 'project.created' and 'state.initialized' are routed;
Phase 3 extends routing with: prd.parsed, prd.reviewed, prd.approved,
feature.created, task.created, task.scored, task.expanded, task.status_changed.
Phase 4 extends routing with: claim.created, claim.released, claim.renewed,
claim.stale.
Phase 5 extends routing with: evidence.submitted, task.applied.
"""

from __future__ import annotations

try:
    import fcntl  # POSIX whole-file advisory locking (flock)
except ImportError:  # Windows: fcntl is POSIX-only.
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt  # Windows byte-range file locking (locking)
except ImportError:  # POSIX: msvcrt is Windows-only.
    msvcrt = None  # type: ignore[assignment]
import base64
import datetime
import errno
import hashlib
import json
import logging
import ntpath
import os
import random
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, TextIO

from pydantic import BaseModel, ValidationError

from anvil import signing
from anvil.actors import ActorIdentityError, canonicalize_new_actor
from anvil.bundles.eligibility import analyze_bundle_graph
from anvil.claims.conflicts import canonical_claim_file_scope
from anvil.planning.inference import BundlePlanningError
from anvil.state.backend import (
    BackendError,  # noqa: F401
    EventRejected,
    IdempotentNoOp,
    SchemaMismatch,
    SchemaProbeFailed,
    SchemaUpgradeBlockedByActiveClaims,
    StateLocked,
    TransactionAborted,
)
from anvil.state.file_inspection import BoundedFileInspection, BoundedSchemaProbe
from anvil.state.hashing import (
    CanonicalJsonRefusal,
    canonical_json_bytes,
    canonical_node_budget_for_bytes,
    domain_separated_sha256,
    hash_event_id,
)
from anvil.state.models import (
    DEFAULT_PRD_ID,
    MAX_CLAIM_COMMAND_PROOF_ARTIFACT_BYTES,
    MAX_CLAIM_COMMAND_PROOF_BATCH_BYTES,
    MAX_CLAIM_COMMAND_PROOF_BATCH_ITEMS,
    PRD,
    TERMINAL_BUNDLE_STATUSES,
    TERMINAL_TASK_STATUSES,
    BundleClaim,
    BundleReviewPolicy,
    BundleReviewVerdict,
    BundleStatus,
    Claim,
    ClaimAttestationContext,
    ClaimCommandProof,
    ClaimProgressAttestation,
    ClaimStatus,
    CommandProof,
    ConflictGroup,
    Event,
    EventDraft,
    Evidence,
    EvidenceCategory,
    ExecutionBundle,
    Feature,
    PRDAssumption,
    Project,
    ProofKind,
    ProofRequirement,
    RejectionCategory,
    RejectionProcessPredicate,
    RejectionQualityFinding,
    RejectionReasonCode,
    Requirement,
    Review,
    ReviewDecision,
    RootSetClaimBinding,
    Score,
    SyncMapping,
    Task,
    TaskRejectionProvenance,
    TaskStatus,
    Verification,
    claim_command_semantic_projection,
    hook_command_semantic_digest,
    supporting_evidence_digest,
    task_snapshot_revision,
)
from anvil.state.payloads import (
    ACTION_TO_PAYLOAD,
    AcceptedAttemptInvalidation,
    BundleAgentObservedPayload,
    BundleCheckpointRecordedPayload,
    BundleClaimedPayload,
    BundleClaimReleasedPayload,
    BundleClaimRenewedPayload,
    BundleClaimStalePayload,
    BundleCreatedPayload,
    BundlePlanAcknowledgedPayload,
    BundleProgressNotedPayload,
    BundleReviewRecordedPayload,
    BundleStatusChangedPayload,
    BundleSupersededPayload,
    BundleWithdrawnPayload,
    ClaimCreatedPayload,
    ClaimReleasedPayload,
    ClaimRenewedPayload,
    ClaimStalePayload,
    ConflictGroupUpsertedPayload,
    EvidenceSubmittedPayload,
    FeatureCreatedPayload,
    FeatureDeletedPayload,
    FileChangedPayload,
    PlanningBatchAppliedPayload,
    PrdApprovedPayload,
    PrdDecisionResolvedPayload,
    PrdParsedPayload,
    PrdReviewedPayload,
    PrdRevisedPayload,
    ProgressAttestedPayload,
    ProgressNotedPayload,
    ProjectCreatedPayload,
    StateInitializedPayload,
    SyncMappingDeletedPayload,
    SyncMappingUpsertedPayload,
    TaskAppliedPayload,
    TaskClosedPayload,
    TaskCreatedPayload,
    TaskDeletedPayload,
    TaskDependenciesBatchEditedPayload,
    TaskExpandedPayload,
    TaskRevisedPayload,
    TaskScoredPayload,
    TaskStatusChangedPayload,
    TaskSyncedFromRemotePayload,
    TaskTransitionedPayload,
)
from anvil.state.schema import DDL, SCHEMA_VERSION

_AUDIT_LINE_MAX_UTF8_BYTES = 4096
_PROGRESS_ATTESTATION_MAX_BYTES = 262_144
_PROGRESS_SEMANTIC_DOMAIN = b"anvil.progress-attestation.v1\0"
_COMMAND_PROOF_SEMANTIC_DOMAIN = b"anvil.command-proof.v1\0"
_PROCESS_REASON_PREDICATES: dict[
    RejectionReasonCode, RejectionProcessPredicate
] = {
    RejectionReasonCode.claim_stale: RejectionProcessPredicate.claim_status_stale,
    RejectionReasonCode.claim_force_released: (
        RejectionProcessPredicate.claim_status_force_released
    ),
    RejectionReasonCode.bundle_review_required: (
        RejectionProcessPredicate.bundle_member_claim
    ),
}
_COMMAND_WINDOWS_RESERVED = re.compile(
    r"^(?:CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|COM[1-9\u00b9\u00b2\u00b3]|"
    r"LPT[1-9\u00b9\u00b2\u00b3])(?:\..*)?$",
    re.IGNORECASE,
)
_OWNERSHIP_RECOVERY_REFUSAL_PREFIX = "task.created ownership recovery refused:"
_OWNERSHIP_RECOVERY_REFUSAL_MESSAGES = {
    "explicit_prd_mismatch": "explicit prd_id mismatch",
    "payload_prd_mismatch": "payload prd_id mismatch",
    "schema_mismatch": "compatibility schema is not allowed",
    "event_identity_mismatch": "event identity does not match task payload",
    "noncanonical_owner_scope": "IDs are not canonically owner-scoped",
    "new_task": "compatibility recovery cannot create a task",
    "stored_identity_mismatch": "stored task identity does not match owner",
    "invalid_task_payload": "recoverable Task payload is invalid",
    "not_dependency_only": "event is not a dependency-only upsert",
    "live_omitted_prd": "legacy omitted prd_id is replay-only",
}


def _command_cwd_is_canonical(value: str) -> bool:
    """Mirror the hostile-input verifier's portable cwd spelling contract."""
    if value == ".":
        return True
    try:
        encoded = value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return False
    if (
        not encoded
        or len(encoded) > 4_096
        or value.startswith(("/", "\\"))
        or bool(ntpath.splitdrive(value)[0])
        or "\\" in value
        or any(char in value for char in '<>"|?*')
        or any(ord(char) <= 31 or 127 <= ord(char) <= 159 for char in value)
    ):
        return False
    parts = value.split("/")
    return not any(
        part in {"", ".", ".."}
        or ":" in part
        or part.endswith((".", " "))
        or _COMMAND_WINDOWS_RESERVED.fullmatch(part)
        for part in parts
    )


def _redacted_identifier(value: Any) -> str:
    """Return a stable ASCII fingerprint without disclosing untrusted text."""
    if isinstance(value, str):
        raw = value.encode("utf-8", errors="replace")
        value_type = "str"
    else:
        value_type = type(value).__name__[:64]
        try:
            rendered = json.dumps(
                value,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=lambda item: f"<{type(item).__name__[:64]}>",
            )
        except (TypeError, ValueError, RecursionError):
            # Never fall back to repr(value): it may contain the secret-like
            # content this helper exists to keep out of diagnostics.
            rendered = f"<unserializable-{value_type}>"
        raw = rendered.encode("utf-8", errors="replace")
    digest = hashlib.sha256(raw).hexdigest()[:16]
    return f"<redacted type={value_type} utf8_bytes={len(raw)} sha256={digest}>"


if TYPE_CHECKING:
    from anvil.clock import Clock
    from anvil.state.models import Evidence

logger = logging.getLogger(__name__)

# Maps the raw ``task.applied`` outcome strings stored in the reviews table to
# their canonical ReviewDecision equivalents.  ``"rejected"`` maps to
# ``needs_changes`` because a rejected task immediately auto-promotes back to
# ``drafted`` for rework (see _handle_task_applied) — it is NOT the terminal
# ``reject`` decision that would permanently close the review.
_TASK_OUTCOME_TO_REVIEW_DECISION: dict[str, str] = {
    "accepted": ReviewDecision.approve,
    "rejected": ReviewDecision.needs_changes,
}

_BUNDLE_TRANSITIONS: dict[BundleStatus, frozenset[BundleStatus]] = {
    # Activation and supersession are projected only by their dedicated
    # bundle.claimed and bundle.superseded events.
    BundleStatus.planned: frozenset({BundleStatus.replan_required}),
    BundleStatus.active: frozenset(
        {
            BundleStatus.implemented_unreviewed,
            BundleStatus.replan_required,
        }
    ),
    BundleStatus.implemented_unreviewed: frozenset(
        {
            BundleStatus.active,
            BundleStatus.reviewed_unintegrated,
            BundleStatus.replan_required,
        }
    ),
    BundleStatus.reviewed_unintegrated: frozenset(
        {
            BundleStatus.active,
            BundleStatus.integrated,
            BundleStatus.replan_required,
        }
    ),
    BundleStatus.integrated: frozenset(
        {BundleStatus.merged, BundleStatus.completed, BundleStatus.replan_required}
    ),
    BundleStatus.merged: frozenset({BundleStatus.completed}),
    BundleStatus.replan_required: frozenset(
        {BundleStatus.planned, BundleStatus.active}
    ),
    BundleStatus.completed: frozenset(),
    BundleStatus.superseded: frozenset(),
    BundleStatus.withdrawn: frozenset(),
}

_TERMINAL_BUNDLE_STATUS_VALUES = tuple(
    status.value for status in TERMINAL_BUNDLE_STATUSES
)
_TERMINAL_BUNDLE_STATUS_PLACEHOLDERS = ", ".join(
    "?" for _ in _TERMINAL_BUNDLE_STATUS_VALUES
)
_CHECKPOINT_FORBIDDEN_BUNDLE_STATUS_VALUES = frozenset(
    {BundleStatus.superseded.value, BundleStatus.withdrawn.value}
)


# ``_check_*`` runs in append()'s validation phase and is handed the *draft*
# (no id assigned yet), so its third arg is ``EventDraft`` — a check must never
# read ``event.id``. ``_write_*`` runs post-id-assignment and receives the
# materialized ``Event``. Keeping these distinct lets mypy reject a check that
# touches ``.id`` instead of silencing it with ``# type: ignore``.
_CheckFn = Callable[["sqlite3.Connection", Any, "EventDraft"], None]
_WriteFn = Callable[["sqlite3.Connection", Any, "Event"], None]


class ActionSpec(NamedTuple):
    """Dispatch entry for one event action: payload model + decide/apply phases.

    SL1-RR-1 architecture move #1 — every dispatched action is split into a
    validation phase and an infallible mutation phase:

    - ``check(conn, payload, event)`` reads current state and raises
      :class:`EventRejected` on an illegal transition / bad payload, or
      :class:`IdempotentNoOp` on an already-satisfied request. It performs no
      writes.
    - ``write(conn, payload, event)`` performs the mutation and contains no
      validation that can raise a rejection — it assumes ``check`` passed.

    The production write path is ``append()``, which calls ``spec.check`` and
    ``spec.write`` directly within the flock critical section. On
    ``EventRejected``, ``append`` writes a rejection line to ``audit.jsonl``
    and re-raises. On ``IdempotentNoOp``, ``append`` writes an
    ``idempotent_no_op`` line to ``audit.jsonl`` and returns ``None``. No
    abort tombstones are written to ``events.jsonl``.
    """

    payload_model: type[BaseModel]
    check: _CheckFn
    write: _WriteFn


class _GitPrdReplayPolicy(NamedTuple):
    """Projection-only conflict decisions for one HLC-ordered git replay."""

    skip_projection: frozenset[str]
    title_overlays: dict[str, tuple[str, str]]
    content_heads: dict[str, tuple[int, str, str | None]]
    graph_heads: dict[str, tuple[int, str | None, str]]


class _ReplayContentSnapshot(NamedTuple):
    """Compact persistent content view used by Git PRD replay policy."""

    parent: _ReplayContentSnapshot | None
    title: str
    target_version: Any
    target_tag: Any
    summary: Any
    goals: Any
    non_goals: Any
    acceptance_criteria: Any
    risks: Any
    open_questions: Any
    assumptions: Any
    source_sha256: Any
    material_sha256: Any
    requirements_xor: int
    requirements_count: int
    requirement_delta: dict[str, int | None]

    def same_content_except_title(self, other: _ReplayContentSnapshot) -> bool:
        if self.material_sha256 is not None and other.material_sha256 is not None:
            return self.material_sha256 == other.material_sha256
        return (
            self.target_version == other.target_version
            and self.target_tag == other.target_tag
            and self.summary == other.summary
            and self.goals == other.goals
            and self.non_goals == other.non_goals
            and self.acceptance_criteria == other.acceptance_criteria
            and self.risks == other.risks
            and self.open_questions == other.open_questions
            and self.assumptions == other.assumptions
            and self.source_sha256 == other.source_sha256
            and self.requirements_count == other.requirements_count
            and self.requirements_xor == other.requirements_xor
        )


def _idempotent_no_op(
    reason: str,
    *,
    warn_action: str | None = None,
    warn_target_id: str | None = None,
) -> IdempotentNoOp:
    """Build an :class:`IdempotentNoOp` carrying optional warn-log metadata.

    Some legal-but-already-satisfied requests historically emitted a
    ``warn.idempotent_no_op`` JSONL line (already-released / already-stale
    claims, double-submitted evidence); others returned silently (a
    status_changed already at its target, a replayed claim.created). The
    ``warn_*`` attributes let ``_apply_mutation`` reproduce exactly the prior
    behavior for each case: when ``warn_action`` is set it re-emits the warn
    log, otherwise it returns silently. ``reason`` is the human-readable detail.
    """
    exc = IdempotentNoOp(reason)
    exc.warn_action = warn_action  # type: ignore[attr-defined]
    exc.warn_target_id = warn_target_id  # type: ignore[attr-defined]
    return exc


# ---------------------------------------------------------------------------
# flock contention backoff — used by _append_lock
# ---------------------------------------------------------------------------

# Overall contention budget matches SQLite's busy_timeout (5 s).
_FLOCK_TIMEOUT_S = 5.0
_FLOCK_BACKOFF_INITIAL_S = 0.001
_FLOCK_BACKOFF_CAP_S = 0.002
_FLOCK_BACKOFF_JITTER = 0.10


def _flock_backoff_delays(
    rand: Callable[[], float] = random.random,
) -> Iterator[float]:
    """Yield flock retry delays: exponential from 1 ms to a 2 ms cap, ±10% jitter.

    A short first retry avoids adding 10 ms to a sub-millisecond write. Slow
    holders still back off to the bounded cap rather than polling continuously.
    The short cap avoids half-second stalls while other workers keep committing.
    Fixed-interval polling starves late arrivals under a coordinated
    multi-agent wave: every waiter wakes on the same tick, the same few
    claimants win repeatedly, and the rest burn their whole 5 s budget in
    lockstep. Exponential growth keeps early retries cheap while the jitter
    de-synchronizes the wake-ups so each release is contested by waiters at
    staggered offsets.

    ``rand`` must return a uniform float in [0, 1); it is injectable so tests
    can pin the jitter (0.5 → exact midpoint schedule) without patching the
    ``random`` module.
    """
    base = _FLOCK_BACKOFF_INITIAL_S
    while True:
        yield base * (1.0 + _FLOCK_BACKOFF_JITTER * (2.0 * rand() - 1.0))
        base = min(base * 2.0, _FLOCK_BACKOFF_CAP_S)


# Byte offset for the Windows lock. msvcrt.locking takes a *mandatory* byte-range
# lock, so we lock a single sentinel byte far beyond any real events.jsonl content
# rather than byte 0 — that way the lock never blocks concurrent *readers* of the
# file's actual bytes, only other *appenders* taking the same sentinel lock.
_WIN_LOCK_OFFSET = 0x7FFF_0000


def _append_lock_acquire_nb(lock_fh: Any) -> None:
    """Take an exclusive, non-blocking, cross-process advisory lock on ``lock_fh``.

    Raises ``OSError`` when another process already holds the lock; callers treat
    that as contention and retry with backoff. POSIX uses ``fcntl.flock`` over the
    whole open file description; Windows uses ``msvcrt.locking`` over a single
    sentinel byte (see ``_WIN_LOCK_OFFSET``). When neither API exists this is a
    no-op and callers fall back to the in-process lock alone.
    """
    if fcntl is not None:
        fcntl.flock(  # type: ignore[attr-defined]
            lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB  # type: ignore[attr-defined]
        )
    elif msvcrt is not None:
        os.lseek(lock_fh.fileno(), _WIN_LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(lock_fh.fileno(), msvcrt.LK_NBLCK, 1)


def _append_lock_release(lock_fh: Any) -> None:
    """Release the lock taken by :func:`_append_lock_acquire_nb` (best effort)."""
    try:
        if fcntl is not None:
            fcntl.flock(  # type: ignore[attr-defined]
                lock_fh.fileno(), fcntl.LOCK_UN  # type: ignore[attr-defined]
            )
        elif msvcrt is not None:
            os.lseek(lock_fh.fileno(), _WIN_LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass


_SCHEMA_INITIALIZATION_LOCK = threading.RLock()
_SCHEMA_INITIALIZATION_LOCAL = threading.local()
_STATE_OPERATION_LOCAL = threading.local()
_STATE_OPERATION_TOKEN = ".state-operation.lock"
_EVENT_FORMAT_MIGRATION_MARKER = ".event-format-migration.json"


def _state_operation_key(db_path: str | os.PathLike[str]) -> str:
    # Native projection repair stages a second database in the same State
    # directory. Both destinations must reuse ownership of the same token.
    return os.path.normcase(os.path.realpath(Path(db_path).parent / _STATE_OPERATION_TOKEN))


@contextmanager
def _state_operation_lock(
    db_path: str | os.PathLike[str],
    *,
    create: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    contention_error_type: type[StateLocked] | type[SchemaProbeFailed] = StateLocked,
) -> Iterator[Any | None]:
    """Own the permanent token introduced by event-format conversion.

    Ordinary operations never create it. Before conversion, the event-file lock
    remains sufficient. A waiter that missed token creation must refuse under
    its event lock, so it cannot enter between admission and publication.
    Thread-local reuse supports native replay without serializing other States.
    """
    canonical = _state_operation_key(db_path)
    owned: dict[str, Any] = getattr(_STATE_OPERATION_LOCAL, "owned", {})
    _STATE_OPERATION_LOCAL.owned = owned
    if canonical in owned:
        yield owned[canonical]
        return
    token = Path(db_path).parent / _STATE_OPERATION_TOKEN
    legacy: dict[str, int] = getattr(_STATE_OPERATION_LOCAL, "legacy", {})
    _STATE_OPERATION_LOCAL.legacy = legacy
    if not create and not os.path.lexists(token):
        legacy[canonical] = legacy.get(canonical, 0) + 1
        try:
            yield None
        finally:
            legacy[canonical] -= 1
            if not legacy[canonical]:
                legacy.pop(canonical)
        return
    if legacy.get(canonical):
        raise contention_error_type("State coordination changed; reopen and retry when idle.")
    # Never invert stable-token -> event-file ordering during nested bootstrap.
    database_identity = os.path.normcase(os.path.realpath(db_path))
    if any(
        path == database_identity for path, _ in getattr(_SCHEMA_INITIALIZATION_LOCAL, "stack", [])
    ):
        raise contention_error_type("State coordination changed; reopen and retry when idle.")
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if create:
        flags |= os.O_CREAT
    try:
        descriptor = os.open(token, flags, 0o600)
        lock_file = os.fdopen(descriptor, "r+b")
    except OSError as exc:
        raise SchemaProbeFailed("State coordination token is unavailable.") from exc
    with lock_file:
        opened = os.fstat(lock_file.fileno())
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            raise SchemaProbeFailed("State coordination token is unsafe.")
        deadline = monotonic_fn() + _FLOCK_TIMEOUT_S
        delays = _flock_backoff_delays()
        while True:
            try:
                _append_lock_acquire_nb(lock_file)
                break
            except OSError as exc:
                remaining = deadline - monotonic_fn()
                if remaining <= 0:
                    raise contention_error_type(
                        "State coordination lock exceeded its contention deadline."
                    ) from exc
                sleep_fn(min(next(delays), remaining))
        try:
            _require_current_file_handle(lock_file, token)
            owned[canonical] = lock_file
            yield lock_file
        finally:
            owned.pop(canonical, None)
            _append_lock_release(lock_file)


def _require_current_file_handle(handle: Any, path: str | os.PathLike[str]) -> None:
    try:
        current = os.stat(path, follow_symlinks=False)
        opened = os.fstat(handle.fileno())
    except OSError as exc:
        raise SchemaProbeFailed(
            "State coordination authority changed; reopen before retrying."
        ) from exc
    if (
        not stat.S_ISREG(current.st_mode)
        or getattr(current, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        or not os.path.samestat(current, opened)
    ):
        raise SchemaProbeFailed("State coordination authority changed; reopen before retrying.")


def _require_current_state_lock(
    db_path: str | os.PathLike[str],
    *,
    contention_error_type: type[StateLocked] | type[SchemaProbeFailed] = StateLocked,
) -> None:
    canonical = _state_operation_key(db_path)
    token = Path(db_path).parent / _STATE_OPERATION_TOKEN
    owned = getattr(_STATE_OPERATION_LOCAL, "owned", {})
    if os.path.lexists(token) and canonical not in owned:
        raise contention_error_type("State coordination changed; reopen and retry when idle.")


def _require_event_storage_fence(db_path: str, events_storage: str) -> None:
    canonical = _state_operation_key(db_path)
    handle = getattr(_STATE_OPERATION_LOCAL, "owned", {}).get(canonical)
    if handle is None:
        return
    handle.seek(0)
    storage = handle.read(32)
    if storage not in (b"", b"git\n"):
        raise SchemaProbeFailed(
            "State event-format fence is invalid; reconcile migration recovery."
        )
    if storage == b"git\n" and events_storage != "git":
        raise SchemaProbeFailed("State event format changed; reopen the backend before writing.")


def _require_no_event_recovery(
    db_path: str | os.PathLike[str],
    *,
    allow_event_conversion: bool = False,
) -> None:
    """Fail closed until an interrupted local history repair is resumed."""
    state_directory = Path(db_path).parent
    marker = state_directory / ".local-event-recovery.json"
    # lexists includes broken links: an unsafe marker never means idle state.
    if os.path.lexists(marker):
        raise SchemaProbeFailed(
            "Local event recovery is pending; use anvil repair local-event --resume."
        )
    if not allow_event_conversion and os.path.lexists(
        # Non-string inputs can change or raise on their second conversion.
        (state_directory if type(db_path) is str else Path(db_path).parent)
        / _EVENT_FORMAT_MIGRATION_MARKER
    ):
        raise SchemaProbeFailed(
            "Event-format migration is pending; use anvil migrate-events --to git --resume --yes."
        )


@contextmanager
def _schema_initialization_lock(
    db_path: str,
    events_path: str,
    *,
    allow_event_recovery: bool = False,
    create_missing_log: bool = True,
    allow_event_conversion: bool = False,
) -> Iterator[Any | None]:
    with _state_operation_lock(db_path, contention_error_type=SchemaProbeFailed) as coordination:
        with _schema_initialization_event_lock(
            db_path,
            events_path,
            allow_event_recovery=allow_event_recovery,
            create_missing_log=create_missing_log,
            allow_event_conversion=allow_event_conversion,
        ):
            yield coordination


@contextmanager
def _schema_initialization_event_lock(
    db_path: str,
    events_path: str,
    *,
    allow_event_recovery: bool = False,
    create_missing_log: bool = True,
    allow_event_conversion: bool = False,
) -> Iterator[None]:
    """Serialize Anvil initializers without creating a separate lock entry.

    The event log is the stable token because Git replay can replace the SQLite
    projection while initialization is still active.  ``initialize()`` first
    validates an existing database when this token is missing, so refusing a
    future schema still creates nothing.  A per-thread stack reuses ownership
    during nested Git projection rebuilds.
    Explicit migrations disable log creation even if both files disappear
    after their initial checks; only ordinary bootstrap may create a new log.
    """
    if not allow_event_recovery:
        _require_no_event_recovery(db_path, allow_event_conversion=allow_event_conversion)
    elif os.path.lexists(Path(db_path).parent / _EVENT_FORMAT_MIGRATION_MARKER):
        raise SchemaProbeFailed("Event-format migration is pending; local recovery is unavailable.")
    canonical = os.path.normcase(os.path.realpath(db_path))
    with _SCHEMA_INITIALIZATION_LOCK:
        stack: list[tuple[str, Any | None]] = getattr(_SCHEMA_INITIALIZATION_LOCAL, "stack", [])
        _SCHEMA_INITIALIZATION_LOCAL.stack = stack
        if any(owned_path == canonical for owned_path, _ in stack):
            stack.append((canonical, None))
            try:
                yield
            finally:
                stack.pop()
            return

        lock_path = Path(events_path)
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_fh = lock_path.open(
                "r+b"
                if not create_missing_log or os.path.exists(db_path) or lock_path.exists()
                else "a+b"
            )
        except FileNotFoundError as exc:
            raise SchemaProbeFailed(
                "Existing State authority log is unavailable; initialization refused."
            ) from exc
        except OSError as exc:
            raise SchemaProbeFailed(
                "State could not be locked for side-effect-free schema inspection."
            ) from exc

        try:
            deadline = time.monotonic() + _FLOCK_TIMEOUT_S
            delays = _flock_backoff_delays()
            while True:
                try:
                    _append_lock_acquire_nb(lock_fh)
                    break
                except OSError as exc:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise SchemaProbeFailed(
                            "Timed out waiting for side-effect-free schema inspection."
                        ) from exc
                    time.sleep(min(next(delays), remaining))
            stack.append((canonical, lock_fh))
            try:
                _require_current_state_lock(db_path, contention_error_type=SchemaProbeFailed)
                _require_current_file_handle(lock_fh, events_path)
                if not allow_event_recovery:
                    _require_no_event_recovery(
                        db_path, allow_event_conversion=allow_event_conversion
                    )
                yield
            finally:
                stack.pop()
                _append_lock_release(lock_fh)
        finally:
            lock_fh.close()


@contextmanager
def _stable_database_copy(
    db_path: str | os.PathLike[str], *, timeout_seconds: float | None = None,
) -> Iterator[Path]:
    """Capture a private stable DB/WAL/journal set in an owned child.

    Callers hold native custody. Raw live descriptors must never be opened and
    closed in the process that may retain SQLite connections and POSIX locks.
    The child checks for concurrent checkpoint cleanup; SQLite recovery and
    backup operations run only against the returned private copy.
    """
    with tempfile.TemporaryDirectory(prefix="anvil-migration-snapshot-") as temporary:
        scratch_db = Path(temporary) / "state.db"
        with BoundedFileInspection(timeout_seconds) as inspection:
            inspection.copy_database(db_path, scratch_db)
        yield scratch_db


def _active_claim_ids_from_event_log(events_path: str, events_storage: str) -> list[str]:
    """Read canonical custody by replaying a private log into an empty backend."""
    from anvil.clock import SystemClock

    authority = Path(events_path)
    if not authority.exists() or authority.stat().st_size == 0:
        return []
    with tempfile.TemporaryDirectory(prefix="anvil-migration-custody-") as temporary:
        scratch_root = Path(temporary)
        scratch_authority = scratch_root / "authority.jsonl"
        shutil.copyfile(authority, scratch_authority)
        backend = SqliteBackend(
            db_path=str(scratch_root / "state.db"),
            events_path=str(scratch_root / "scratch-events.jsonl"),
            clock=SystemClock(),
            events_storage=events_storage,
        )
        try:
            backend.initialize()
            backend.replay_from_empty(str(scratch_authority))
            return sorted({
                *(claim.id for claim in backend.list_active_claims()),
                *(claim.id for claim in backend.list_bundle_claims(status="active")),
            })
        except SchemaMismatch:
            raise
        except (
            ValueError,
            OSError,
            sqlite3.Error,
            EventRejected,
            TransactionAborted,
        ) as exc:
            raise SchemaProbeFailed(
                "State authority log could not be replayed; schema migration refused."
            ) from exc
        finally:
            backend.close()


def _schema_upgrade_active_claim_ids(
    db_path: str,
    events_path: str,
    events_storage: str,
    *,
    verify_authority: bool = False,
) -> list[str]:
    """Share projection and authority admission between preview and apply."""
    database = Path(db_path)
    # An absent projection is the native fresh-clone/replay bootstrap path.
    # Explicit migration requires an existing file, including a damaged empty one.
    if not database.is_file():
        return []
    if not Path(events_path).is_file():
        raise SchemaProbeFailed(
            "Existing State authority log is unavailable; schema migration refused."
        )
    if database.stat().st_size == 0:
        return _active_claim_ids_from_event_log(events_path, events_storage)
    with _stable_database_copy(database) as scratch_db:
        with closing(sqlite3.connect(scratch_db)) as connection:
            tables = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )}
            active_ids = {
                row[0]
                for table in ("claims", "bundle_claims") if table in tables
                for row in connection.execute(f"SELECT id FROM {table} WHERE status = 'active'")
            }
            if active_ids and not verify_authority:
                return sorted(active_ids)
    # A crash can leave a committed claim in the log but absent from SQLite,
    # or a release in the log while SQLite still shows an active claim.
    # Always treat the replayed authority log as the canonical source here.
    return _active_claim_ids_from_event_log(events_path, events_storage)


def _require_idle_schema_upgrade(
    db_path: str,
    events_path: str,
    events_storage: str,
    *,
    on_disk: int,
) -> None:
    """Refuse custody in either projection or authority before live SQLite open."""
    if _schema_upgrade_active_claim_ids(db_path, events_path, events_storage):
        raise SchemaUpgradeBlockedByActiveClaims(
            "Active task or bundle custody prevents schema migration.",
            actual=on_disk,
            expected=SCHEMA_VERSION,
            direction="older" if on_disk < SCHEMA_VERSION else None,
        )


def read_db_schema_version(db_path: str | os.PathLike[str]) -> int:
    """Inspect schema in an owned child without releasing retained SQLite locks."""
    if not Path(db_path).exists():
        return 0
    with BoundedSchemaProbe() as probe:
        return probe(db_path)


@contextmanager
def query_only_transaction(
    db_path: str | os.PathLike[str],
    events_path: str | os.PathLike[str],
) -> Iterator[tuple[sqlite3.Connection, Any]]:
    with BoundedSchemaProbe() as schema_probe:
        with _state_operation_lock(db_path, contention_error_type=SchemaProbeFailed):
            with _query_only_event_transaction(
                db_path, events_path, schema_probe=schema_probe,
            ) as transaction:
                yield transaction


@contextmanager
def _query_only_event_transaction(
    db_path: str | os.PathLike[str],
    events_path: str | os.PathLike[str],
    *, schema_probe: Callable[[str | os.PathLike[str]], int],
) -> Iterator[tuple[sqlite3.Connection, Any]]:
    """Yield one transaction and the locked, pre-existing event log.

    This is the read-only counterpart to :meth:`SqliteBackend.initialize`.
    It deliberately performs no creation, DDL, migration, catch-up, replay,
    convergence, or lease maintenance.  The event-file lock is acquired before
    SQLite ``BEGIN`` -- the same order as the writer -- so callers observe a
    complete pre-write or post-write state, never a log/database mixture.

    The returned event handle is opened only after both state files have been
    proven to exist and is never written.  Callers may seek/read it while the
    lock and SQLite snapshot remain held.
    """
    _require_no_event_recovery(db_path)
    database = Path(db_path)
    events = Path(events_path)
    if not database.is_file() or not events.is_file():
        raise FileNotFoundError("project state files are unavailable")

    # Refuse incompatible state before SQLite can create WAL/SHM sidecars or
    # recover a live journal.  Repeat under the event lock below to close the
    # probe-to-open race.
    probed = schema_probe(database)
    if probed != SCHEMA_VERSION:
        raise SchemaMismatch(
            actual=probed,
            expected=SCHEMA_VERSION,
            direction="newer" if probed > SCHEMA_VERSION else "older",
        )

    canonical = os.path.normcase(os.path.realpath(database))
    with _SCHEMA_INITIALIZATION_LOCK:
        stack: list[tuple[str, Any | None]] = getattr(
            _SCHEMA_INITIALIZATION_LOCAL, "stack", []
        )
        _SCHEMA_INITIALIZATION_LOCAL.stack = stack
        if any(owned_path == canonical for owned_path, _ in stack):
            raise SchemaProbeFailed(
                "Nested query-only state inspection is not supported."
            )
        try:
            # ``r+b`` is required by Windows mandatory byte-range locking.  No
            # write is issued, and unlike the initializer this path never uses
            # ``a+b`` or creates a missing parent/file.
            lock_fh = events.open("r+b")
        except OSError as exc:
            raise SchemaProbeFailed(
                "State could not be locked for query-only inspection."
            ) from exc

        conn: sqlite3.Connection | None = None
        try:
            deadline = time.monotonic() + _FLOCK_TIMEOUT_S
            delays = _flock_backoff_delays()
            while True:
                try:
                    _append_lock_acquire_nb(lock_fh)
                    break
                except OSError as exc:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise SchemaProbeFailed(
                            "Timed out waiting for query-only state inspection."
                        ) from exc
                    time.sleep(min(next(delays), remaining))
            stack.append((canonical, lock_fh))
            try:
                _require_current_state_lock(db_path, contention_error_type=SchemaProbeFailed)
                _require_current_file_handle(lock_fh, events_path)
                _require_no_event_recovery(db_path)
                confirmed = schema_probe(database)
                if confirmed != SCHEMA_VERSION:
                    raise SchemaMismatch(
                        actual=confirmed,
                        expected=SCHEMA_VERSION,
                        direction=(
                            "newer" if confirmed > SCHEMA_VERSION else "older"
                        ),
                    )
                uri = f"{database.resolve().as_uri()}?mode=ro"
                conn = sqlite3.connect(uri, uri=True, isolation_level=None)
                conn.row_factory = sqlite3.Row
                if (
                    hasattr(conn, "setconfig")
                    and hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE")
                ):
                    conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
                conn.execute("PRAGMA query_only = ON")
                conn.execute("PRAGMA busy_timeout = 5000")
                query_only_row = conn.execute("PRAGMA query_only").fetchone()
                version_row = conn.execute("PRAGMA user_version").fetchone()
                if query_only_row is None or int(query_only_row[0]) != 1:
                    raise SchemaProbeFailed(
                        "SQLite query-only enforcement could not be established."
                    )
                live_version = int(version_row[0]) if version_row else 0
                if live_version != SCHEMA_VERSION:
                    raise SchemaMismatch(
                        actual=live_version,
                        expected=SCHEMA_VERSION,
                        direction=(
                            "newer" if live_version > SCHEMA_VERSION else "older"
                        ),
                    )
                conn.execute("BEGIN")
                lock_fh.seek(0)
                yield conn, lock_fh
            finally:
                if conn is not None:
                    try:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")
                    finally:
                        conn.close()
                stack.pop()
                _append_lock_release(lock_fh)
        finally:
            lock_fh.close()


def _state_log_opener(path: str, flags: int) -> int:
    """``open(..., opener=)`` hook that refuses a link or special file at the leaf.

    ``events.jsonl`` and ``audit.jsonl`` can sit inside a repository checkout
    (in-repo state layout), so the leaf may be content somebody else committed.
    A symbolic link there must never redirect engine writes to a file outside
    the state directory. Creation mode is unchanged (umask-governed), and a
    linked *directory* above the leaf keeps working.
    """
    if os.path.islink(path):
        raise OSError(errno.ELOOP, "refusing to append through a symbolic link", path)
    descriptor = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o666)
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise OSError(errno.EINVAL, "state log is not a regular file", path)
        # Where O_NOFOLLOW does not exist (Windows) the check above the open is
        # the only refusal, and the leaf can be swapped for a link in between.
        # Requiring the name to still be a plain file that *is* the opened one
        # closes that window: a link opens its target, never itself.
        current = os.stat(path, follow_symlinks=False)
        if (
            not stat.S_ISREG(current.st_mode)
            or getattr(current, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            or not os.path.samestat(current, opened)
        ):
            raise OSError(
                errno.ELOOP, "refusing to append through a symbolic link", path
            )
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _open_state_log_for_append(path: str | os.PathLike[str]) -> TextIO:
    """Open an append-only state log without following a link at its leaf."""
    return open(path, "a", encoding="utf-8", opener=_state_log_opener)


class SqliteBackend:
    """Concrete SQLite + JSONL implementation of the Backend protocol.

    Constructor parameters
    ----------------------
    db_path      : absolute path to the SQLite database file.
    events_path  : absolute path to the JSONL event-log file.
    clock        : Clock instance injected for all timestamp generation.
                   Never call datetime.now() directly in this class.
    durability   : ``"relaxed"`` (default) — synchronous=NORMAL, no per-event
                   fsync; ``"strict"`` — synchronous=FULL + fsync(log) before
                   COMMIT. See SL1-RR-1 spec section 6.
    events_storage : ``"local"`` (default) — monotonic E{N} event ids, strict
                   sequential replay, pre-1.22.0 behaviour byte-for-byte;
                   ``"git"`` — hash-chained event ids + Lamport counter in the
                   envelope and order-tolerant replay, so events.jsonl can be
                   committed and merged with ``merge=union`` (git-backed
                   events Phase A, docs/specs/2026-06-10-git-backed-events.md).
    sleep_fn     : injectable sleep used by the flock contention backoff in
                   ``_append_lock``. Defaults to ``time.sleep``; tests inject
                   a fake that advances a fake monotonic counter instead of
                   blocking.
    monotonic_fn : injectable monotonic time source for the ``_append_lock``
                   contention deadline. Defaults to ``time.monotonic`` — NOT
                   ``clock.now()``, which is wall-clock and would let an NTP
                   step stretch or shorten the 5 s timeout.
    schema_probe_fn : optional transport-owned schema probe budget. ``None``
                   keeps the backend's direct byte probe behavior.

    Lifecycle (SL1-RR-1 write-path)
    ---------------------------------
    b = SqliteBackend(db_path=..., events_path=..., clock=...)
    b.initialize()   # open connection, set PRAGMAs, create schema,
                     # seed _next_seq from log max, forward catch-up if needed
    event = b.append(draft)  # validate → assign id → log-first → apply
    ...
    b.close()
    """

    def __init__(
        self,
        *,
        db_path: str,
        events_path: str,
        clock: Clock,
        durability: str = "relaxed",
        events_storage: str = "local",
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        schema_probe_fn: Callable[[str | os.PathLike[str]], int] | None = None,
        project_root: str | os.PathLike[str] | None = None,
        allow_active_claims_migration: bool = False,
    ) -> None:
        self._db_path = db_path
        self._events_path = events_path
        self._clock = clock
        self._durability = durability
        self._events_storage = events_storage
        self._sleep_fn = sleep_fn
        self._monotonic_fn = monotonic_fn
        self._schema_probe_fn = schema_probe_fn
        self._project_root = Path(project_root) if project_root is not None else None
        self._allow_active_claims_migration = allow_active_claims_migration
        self._conn: sqlite3.Connection | None = None
        # In-memory counter; seeded from log max on initialize().
        # Incremented at log-append time inside the flock critical section.
        # Local mode only — git mode derives ids from content hashes.
        self._next_seq: int = 0
        # Git mode (v1.22.0): Lamport high-water mark across every event this
        # process has seen — seeded by the full-log scan in initialize()/replay,
        # advanced on each append. The writer assigns max-seen + 1; ties across
        # writers are legal and broken deterministically at replay by (ts, id).
        self._max_lamport: int = 0
        # Canonical projected PRD content heads, populated once during Git
        # convergence/replay and advanced after successful live content
        # appends. Values are (revision, event_id, source_sha256). This keeps
        # exact causal-parent resolution O(1) instead of reparsing the Git log
        # and rebuilding replay policy for every mutation.
        self._git_prd_content_heads: dict[
            str, tuple[int, str, str | None]
        ] = {}
        # Latest accepted graph event for the current exact content head.
        # Values are (revision, source_sha256, event_id). Chaining the next
        # graph or content revision through this head makes sequential graph
        # state distinguishable from a sibling branch during union replay.
        self._git_prd_graph_heads: dict[
            str, tuple[int, str | None, str]
        ] = {}
        # Identity of the Git event log after its last complete integrity scan.
        # Every append compares this content-authenticated signature under the
        # global flock. The unchanged path hashes bytes without parsing JSON;
        # any external append/rewrite forces complete material validation.
        self._git_validated_log_signature: tuple[int, int, int, int, str] | None = None
        # True only for the one open on which the fingerprint ledger is first
        # introduced to a legacy projection.  Once the table has existed, an
        # empty/partial ledger is corruption rather than permission to bless
        # the current log again.
        self._git_material_ledger_needs_bootstrap: bool = False
        # In-process threading lock nested inside the flock for same-process
        # MCP + CLI thread safety. The outer flock serializes cross-process
        # appends. This is re-entrant because higher-level operations such as
        # ClaimManager.claim() may serialize their pre-append reads on the same
        # lock, then call append(), whose _append_lock() takes it again.
        self._proc_lock = threading.RLock()
        # Reuse one cross-process append-lock ownership for nested logical
        # operations. The integer is safe because every access occurs while
        # ``_proc_lock`` is held; another thread cannot observe a non-zero
        # depth until the owning thread exits.
        self._append_lock_depth = 0
        # Set True during replay_from_empty and _forward_catch_up so that
        # _write_* methods with audit side-effects (e.g. _write_evidence_submitted)
        # suppress those writes — audit lines must not be appended during replay.
        self._replaying: bool = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @classmethod
    def validate_schema_compatibility(cls, on_disk: int) -> None:
        """Refuse incompatible versions before opening live state for writes."""
        if on_disk == SCHEMA_VERSION:
            return
        if on_disk > SCHEMA_VERSION or on_disk < 0:
            raise SchemaMismatch(
                actual=on_disk,
                expected=SCHEMA_VERSION,
                direction="newer" if on_disk > SCHEMA_VERSION else "older",
            )

        # v0/v1 databases are brought to the v2 baseline by the current DDL;
        # every later transition must have a contiguous migration step.  Check
        # the ladder before any live DDL so an accidental gap cannot partially
        # reshape an old database and only then fail.
        available_steps = [from_version for from_version, _ in cls._MIGRATIONS]
        required_steps = list(range(2, SCHEMA_VERSION))
        if available_steps != required_steps:
            raise SchemaMismatch(
                actual=on_disk,
                expected=SCHEMA_VERSION,
                direction="older",
            )

    def _validate_probed_schema_version(self, on_disk: int) -> None:
        """Instance adapter for the shared pre-construction validator."""
        self.validate_schema_compatibility(on_disk)

    def initialize(self) -> None:
        """Reuse one bounded probe across this initialization's admission checks."""
        with (
            nullcontext(self._schema_probe_fn)
            if self._schema_probe_fn is not None else BoundedSchemaProbe()
        ) as owned_probe:
            def schema_probe(path: str) -> int:
                # Missing files have no raw descriptors to isolate. Preserve the
                # caller-supplied probe contract used by CLI preflight.
                if self._schema_probe_fn is None and not os.path.exists(path):
                    return 0
                return owned_probe(path)

            self._initialize_with_probe(schema_probe)

    def _initialize_with_probe(self, schema_probe: Callable[[str], int]) -> None:
        # If existing state has a database but no event log, establish
        # compatibility and require its authority before creating the token. The
        # authoritative probe is repeated under the token below.
        if os.path.exists(self._db_path) and not os.path.exists(self._events_path):
            version = schema_probe(self._db_path)
            self._validate_probed_schema_version(version)
            _require_idle_schema_upgrade(
                self._db_path,
                self._events_path,
                self._events_storage,
                on_disk=version,
            )
        with _schema_initialization_lock(self._db_path, self._events_path):
            _require_event_storage_fence(self._db_path, self._events_storage)
            self._initialize_under_lock(schema_probe)

    def _initialize_under_lock(self, schema_probe: Callable[[str], int]) -> None:
        """Open the SQLite connection, set PRAGMAs, apply DDL if needed.

        Idempotent — safe to call multiple times.  Raises SchemaMismatch if
        the on-disk user_version differs from SCHEMA_VERSION.

        SL1-RR-1 additions on open:
        1. Seed ``_next_seq`` from the log's max id (``scan_tail``). The log is
           the id authority; SQLite ``MAX(id)`` is NOT consulted.
        2. Forward catch-up: if the events table is behind the log (log-ahead
           skew from a previous crash), re-apply the missing tail via
           ``_write_*`` so the projection converges. This reuses the same
           ``_write_*`` path as ``replay_from_empty`` — there is no third
           apply implementation.

        Ordering note (P1-3): the pre-DDL ``user_version`` is captured
        BEFORE ``_apply_ddl`` runs. ``_apply_ddl`` no longer stamps the
        version (BUG 002 — the stamp is deferred to a successful
        ``_check_schema_version``), but the capture still happens up front so
        the migration ladder sees the true on-disk version. A torn migration
        therefore leaves ``user_version`` at the pre-migrate value for a clean
        retry on the next open, instead of looking "already current".
        """
        if self._conn is not None:
            # Already initialised — retained backends share the same custody guard.
            try:
                version = self._conn.execute("PRAGMA user_version").fetchone()[0]
                self._validate_probed_schema_version(version)
                if version != SCHEMA_VERSION:
                    _require_idle_schema_upgrade(
                        self._db_path,
                        self._events_path,
                        self._events_storage,
                        on_disk=version,
                    )
                self._check_schema_version()
            except BaseException:
                self.close()
                raise
            return

        # This probe is the mutation boundary: future schemas and unsupported
        # migration gaps must fail before a write-capable connection, WAL/SHM
        # recovery, PRAGMAs, DDL, event-log scan, or lock-file creation.  The
        # outer OS lock is the linearization boundary shared by every Anvil
        # initializer; direct SQLite schema writes that bypass the state engine
        # are not a supported coordination path.
        probed_version = schema_probe(self._db_path)
        confirmed_version = schema_probe(self._db_path)
        if probed_version != confirmed_version:
            raise SchemaProbeFailed(
                "Database schema changed during compatibility inspection; retry when idle."
            )
        self._validate_probed_schema_version(confirmed_version)
        if confirmed_version != SCHEMA_VERSION and not self._allow_active_claims_migration:
            _require_idle_schema_upgrade(
                self._db_path,
                self._events_path,
                self._events_storage,
                on_disk=confirmed_version,
            )

        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(
                self._db_path,
                check_same_thread=False,
                isolation_level=None,  # autocommit off; we manage transactions explicitly
            )
        except sqlite3.OperationalError as exc:
            raise TransactionAborted(f"Cannot open database at {self._db_path!r}: {exc}") from exc
        try:
            no_checkpoint_on_close = hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE")
            if no_checkpoint_on_close:
                conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            # Re-check immediately after opening to narrow the probe/open race,
            # still before any write-capable PRAGMA or DDL.
            pre_ddl_row = conn.execute("PRAGMA user_version").fetchone()
            pre_ddl_version = pre_ddl_row[0] if pre_ddl_row else 0
            self._validate_probed_schema_version(pre_ddl_version)

            # WAL mode for concurrent readers + one writer.
            conn.execute("PRAGMA journal_mode = WAL")
            # synchronous level is set by durability mode below.
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA foreign_keys = ON")

            # Row factory enables dict(row) in query helpers.
            conn.row_factory = sqlite3.Row
            self._conn = conn

            # Apply durability-mode synchronous pragma.
            if self._durability == "strict":
                conn.execute("PRAGMA synchronous = FULL")
            else:
                conn.execute("PRAGMA synchronous = NORMAL")

            # Apply DDL (CREATE TABLE IF NOT EXISTS — idempotent).
            # Execute statement-by-statement; sqlite3 executescript auto-commits,
            # so we split manually to preserve our transaction control.
            self._apply_ddl()

            # After DDL, verify schema version. Pass the pre-DDL version so the
            # migration logic can decide what (if any) ALTER steps are needed.
            self._check_schema_version(pre_ddl_version=pre_ddl_version)
            if no_checkpoint_on_close:
                conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, False)

            # SL1-RR-1: seed the in-memory counter from the log max (log is the
            # id authority; we never read SQLite MAX(id) for this purpose).
            log_max = self._scan_tail_id()
            self._next_seq = log_max

            # Forward catch-up: if projection is behind the log, re-apply the tail.
            # Suppress audit side-effects during catch-up (same contract as replay).
            # If _replaying is already True (we were called from replay_from_empty),
            # do not run catch-up — replay_from_empty will apply every event itself.
            # Running catch-up AND replay would apply events twice.
            if self._events_storage == "git":
                # Git mode (v1.22.0, Phase A): a `git pull`/merge can splice
                # events ANYWHERE into the file, not just at the tail, so the
                # local-mode assumption behind surgical catch-up — that the
                # projection is a strict prefix of the log — no longer holds.
                # Convergence is instead judged by event-id SET equality and
                # healed by a full order-tolerant rebuild (which is the only way
                # to apply a merged-in interior event at its correct HLC position).
                if not self._replaying:
                    self._git_converge_projection()
            elif log_max > 0 and not self._replaying:
                table_max = self._table_max_id(conn)
                if table_max < log_max:
                    self._replaying = True
                    try:
                        self._forward_catch_up(conn, from_seq=table_max + 1, to_seq=log_max)
                    finally:
                        self._replaying = False
        except BaseException:
            self._conn = None
            try:
                conn.close()
            except BaseException:
                pass
            raise

    def close(self) -> None:
        """Close the SQLite connection cleanly.  Idempotent."""
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None

    def _remove_db_files(self) -> None:
        """Delete state.db and its WAL/SHM sidecars; a missing one is fine.

        One unlink each, not exists-then-remove: SQLite removes the sidecars
        when the last connection closes, and a connection in another process
        can do that between the two calls.
        """
        for suffix in ("", "-wal", "-shm"):
            Path(self._db_path + suffix).unlink(missing_ok=True)

    # ------------------------------------------------------------------
    # Core mutation — SL1-RR-1 write path
    # ------------------------------------------------------------------

    def append(
        self,
        draft: EventDraft,
        *,
        pre_log_check: Callable[[], None] | None = None,
    ) -> Event | None:
        if draft.action == "task.applied" and draft.payload_json.get("invalidation") is not None:
            try:
                payload = TaskAppliedPayload.model_validate(draft.payload_json)
            except ValueError as exc:
                raise EventRejected("acceptance_invalidation: invalid typed decision") from exc
            # Hold the owner lock before the append lock. Replay never consults
            # today's registry; it rechecks the persisted exact binding instead.
            from anvil.roots.registry import RootSetError, RootSetRegistry

            try:
                with RootSetRegistry().locked(require_active=False) as registry:
                    # The custody check reads the shared connection, so it
                    # takes the in-process lock like every other pre-append
                    # read. Order stays registry lock, then in-process lock.
                    with self._proc_lock:
                        self._check_invalidation_root_custody(registry, payload)
                    return self._append(draft, pre_log_check=pre_log_check)
            except RootSetError as exc:
                raise EventRejected(f"{exc.code}: {exc}") from exc
        return self._append(draft, pre_log_check=pre_log_check)
    def _append(
        self,
        draft: EventDraft,
        *,
        pre_log_check: Callable[[], None] | None = None,
    ) -> Event | None:
        """Validate, assign id from log-authority counter, log-first, then apply.

        This is the sole production write entry point (SL1-RR-1). The entire
        critical section is guarded by an flock on ``events.jsonl`` (cross-process
        serialization) nested inside a threading.Lock (same-process serialization).

        Ordering inside the critical section:
          1. ``_check_<action>`` — raises ``EventRejected`` → audit rejection,
             re-raise; raises ``IdempotentNoOp`` → audit idempotent_no_op, return None.
          2. ``id = _next_seq()`` — increments the in-memory counter (log-owned).
             Counter increments at log-append time, not at COMMIT, so a re-run
             after a write failure gets the next id, and the failed event remains
             accounted-for in the log.
          3. Append the materialized Event line to ``events.jsonl`` (log-first).
          4. If ``durability="strict"``: fsync the log file before COMMIT.
          5. ``BEGIN IMMEDIATE; _write_<action>; _insert_event_row; COMMIT``.

        On write failure after log append (step 3 succeeded, step 5 raised):
          - ROLLBACK SQLite.
          - Leave the log line (append-only — do NOT truncate).
          - Write a ``write_failed_after_log`` line to ``audit.jsonl``.
          - Raise ``TransactionAborted``.
          - Forward catch-up on the next ``initialize()`` heals the skew.
        """
        # This live-write guard runs before the SQLite/event-log lock. Replay
        # uses projection routines rather than append(), so it never reads the
        # owner-global registry while rebuilding historical State.
        from anvil.roots.registry import (
            RootSetError,
            require_root_set_lifecycle_authorization,
            require_root_set_use_authorization,
            validate_live_claim_append,
        )

        try:
            validate_live_claim_append(draft.action, draft.payload_json)
        except RootSetError as exc:
            raise EventRejected(f"{exc.code}: {exc}") from exc
        conn = self._require_conn()
        # A direct Backend append must not extend a coordinated lease behind
        # the owner journal.  This check is intentionally local-only and runs
        # before the SQLite/event-log lock; replay never calls append().
        if draft.action == "claim.renewed" and isinstance(draft.payload_json, dict):
            claim_id = draft.payload_json.get("claim_id")
            if isinstance(claim_id, str):
                row = self._pre_append_fetchone(
                    "SELECT root_set FROM claims WHERE id = ?", (claim_id,)
                )
                if row is not None and row[0] is not None:
                    try:
                        require_root_set_lifecycle_authorization(
                            RootSetClaimBinding.model_validate(json.loads(row[0]))
                        )
                    except (RootSetError, ValueError, TypeError, json.JSONDecodeError) as exc:
                        if isinstance(exc, RootSetError):
                            raise EventRejected(f"{exc.code}: {exc}") from exc
                        raise EventRejected(
                            "root_set_authorization_required: coordinated claim binding is invalid."
                        ) from exc
        if draft.action == "progress.noted" and isinstance(draft.payload_json, dict):
            task_id = draft.payload_json.get("task_id")
            if isinstance(task_id, str):
                row = self._pre_append_fetchone(
                    "SELECT root_set FROM claims WHERE task_id = ? AND status = 'active' "
                    "ORDER BY created_at DESC LIMIT 1",
                    (task_id,),
                )
                if row is not None and row[0] is not None:
                    try:
                        require_root_set_use_authorization(
                            RootSetClaimBinding.model_validate(json.loads(row[0]))
                        )
                    except (RootSetError, ValueError, TypeError, json.JSONDecodeError) as exc:
                        if isinstance(exc, RootSetError):
                            raise EventRejected(f"{exc.code}: {exc}") from exc
                        raise EventRejected("root_set_authorization_required") from exc
        if draft.action == "progress.attested" and isinstance(draft.payload_json, dict):
            claim_id = draft.payload_json.get("claim_id")
            if isinstance(claim_id, str):
                row = self._pre_append_fetchone(
                    "SELECT root_set FROM claims WHERE id = ?", (claim_id,)
                )
                if row is not None and row[0] is not None:
                    try:
                        require_root_set_use_authorization(
                            RootSetClaimBinding.model_validate(json.loads(row[0]))
                        )
                    except (RootSetError, ValueError, TypeError, json.JSONDecodeError) as exc:
                        if isinstance(exc, RootSetError):
                            raise EventRejected(f"{exc.code}: {exc}") from exc
                        raise EventRejected("root_set_authorization_required") from exc
        if draft.action == "file_changed":
            # Hooks do not carry a claim id. Conservatively block direct file
            # progress writes while any coordinated claim is active; supported
            # hook callers establish the binding context below.
            row = self._pre_append_fetchone(
                "SELECT root_set FROM claims WHERE status = 'active' AND root_set IS NOT NULL "
                "LIMIT 1"
            )
            if row is not None and row[0] is not None:
                try:
                    require_root_set_use_authorization(
                        RootSetClaimBinding.model_validate(json.loads(row[0]))
                    )
                except (RootSetError, ValueError, TypeError, json.JSONDecodeError) as exc:
                    if isinstance(exc, RootSetError):
                        raise EventRejected(f"{exc.code}: {exc}") from exc
                    raise EventRejected("root_set_authorization_required") from exc
        if draft.action == "evidence.submitted" and isinstance(draft.payload_json, dict):
            claim_id = draft.payload_json.get("claim_id")
            if isinstance(claim_id, str):
                row = self._pre_append_fetchone(
                    "SELECT root_set FROM claims WHERE id = ?", (claim_id,)
                )
                if row is not None and row[0] is not None:
                    try:
                        require_root_set_use_authorization(
                            RootSetClaimBinding.model_validate(json.loads(row[0]))
                        )
                    except (RootSetError, ValueError, TypeError, json.JSONDecodeError) as exc:
                        if isinstance(exc, RootSetError):
                            raise EventRejected(f"{exc.code}: {exc}") from exc
                        raise EventRejected("root_set_authorization_required") from exc

        with self._append_lock():
            self._require_appendable_event_tail()
            if self._events_storage == "git":
                self._validate_git_log_before_append()

            # ---- Phase 1: validation (read-only) ----
            draft = self._bind_live_prd_lifecycle_draft(conn, draft)
            action = draft.action
            dispatch = self._get_action_dispatch()
            if action not in dispatch:
                reason = f"append: action {action!r} is not in the dispatch table."
                self._append_audit_line("rejection", draft, reason)
                raise EventRejected(reason)
            spec = dispatch[action]
            try:
                typed_payload = spec.payload_model.model_validate(draft.payload_json)
            except Exception as exc:
                recovery_owner = self._task_created_recovery_owner(conn, draft)
                if recovery_owner is not None:
                    reason = str(
                        self._task_created_recovery_refusal(
                            draft,
                            owner_prd_id=recovery_owner,
                            code="invalid_task_payload",
                        )
                    )
                else:
                    reason = f"payload validation failed for action {action!r}: {exc}"
                self._append_audit_line("rejection", draft, reason)
                # Pydantic ValidationError objects retain rejected input in
                # ``errors()``.  Do not expose that object as the public
                # backend exception cause, especially for raw PRD source.
                raise EventRejected(reason) from None

            # The typed model is the detached payload snapshot.  Persist only
            # its validated JSON values while retaining the original explicit
            # field set, so legacy/additive payload byte shape does not gain
            # omitted defaults. Caller mutation after validation cannot alter
            # the checked, hashed, logged, or projected event.
            try:
                canonical_payload = typed_payload.model_dump(
                    mode="json", exclude_unset=True, by_alias=True
                )
                # Re-validate the detached JSON tree and use that exact typed
                # object for checks and projection. Some payload fields are
                # intentionally ``Any`` for compatibility; the first Pydantic
                # pass can retain references to caller-owned nested dicts.
                typed_payload = spec.payload_model.model_validate(canonical_payload)
            except Exception as exc:
                recovery_owner = self._task_created_recovery_owner(conn, draft)
                if recovery_owner is not None:
                    reason = str(
                        self._task_created_recovery_refusal(
                            draft,
                            owner_prd_id=recovery_owner,
                            code="invalid_task_payload",
                        )
                    )
                else:
                    reason = (
                        f"payload materialization failed for action {action!r}: {exc}"
                    )
                self._append_audit_line("rejection", draft, reason)
                raise EventRejected(reason) from None
            materialized_draft = draft.model_copy(
                update={"payload_json": canonical_payload}
            )

            try:
                spec.check(conn, typed_payload, materialized_draft)
            except EventRejected as exc:
                reason = str(exc)
                self._append_audit_line("rejection", materialized_draft, reason)
                raise
            except IdempotentNoOp as exc:
                reason = str(exc)
                self._append_audit_line("idempotent_no_op", materialized_draft, reason)
                return None

            prepared_profiles = None
            if action in {"claim.created", "bundle.claimed", "evidence.submitted"} or (
                action == "task.applied" and typed_payload.decision == "accepted"
            ):
                task_ids = (
                    [member.task_id for member in typed_payload.member_claims]
                    if action == "bundle.claimed" else [typed_payload.task_id]
                )
                prepared_profiles = {}
                for task_id in task_ids:
                    task = self.get_task(task_id)
                    prd = self.get_prd(task.prd_id) if task and task.verification.profile else None
                    prepared_profiles[task_id] = (task, prd.revision if prd else None)

            # Final caller-supplied invariant at the append linearization
            # point. This runs after authoritative state validation and before
            # id assignment or log mutation, so refusal cannot leave a usable
            # partial claim that must be compensated afterward.
            if pre_log_check is not None:
                pre_log_check()

            if action == "progress.noted" and typed_payload.timing is not None:
                try:
                    self._check_timing_noted(conn, typed_payload, materialized_draft)
                except EventRejected as exc:
                    self._append_audit_line("rejection", materialized_draft, str(exc))
                    raise

            if prepared_profiles is not None:
                try:
                    if pre_log_check is not None and any(
                        task is not None and task.verification.profile is not None
                        for task, _ in prepared_profiles.values()
                    ):
                        # A reentrant callback cannot change custody after its first check.
                        try:
                            spec.check(conn, typed_payload, materialized_draft)
                        except IdempotentNoOp:
                            raise EventRejected(
                                "verification profile refused: binding_mismatch"
                            ) from None
                    self._check_live_profiles(conn, action, typed_payload, prepared_profiles)
                except EventRejected as exc:
                    self._append_audit_line("rejection", materialized_draft, str(exc))
                    raise

            # ---- Phase 2: id assignment ----
            if self._events_storage == "git":
                # Git mode (v1.22.0): hash-chained id + Lamport counter. The
                # generic chain parent remains the last event in FILE order as
                # seen by this writer. Current PRD lifecycle/content events are
                # different after a union merge: the physical tail may be a
                # replay-losing sibling. Bind those events to the accepted
                # content head for their observed revision so a valid live
                # append remains on the same lineage during a fresh replay.
                tail_event_id, tail_lamport = self._scan_tail_envelope()
                parent_event_id = tail_event_id
                observed_lamport = max(self._max_lamport, tail_lamport)
                if self._uses_git_prd_causal_parent(materialized_draft):
                    # A higher tail Lamport means another process appended
                    # since this instance built its head cache. Refresh even
                    # if the numeric PRD revision happens to match (a legacy
                    # destructive parse can reset it to the same value).
                    cached_parent = (
                        None
                        if tail_lamport > self._max_lamport
                        else self._git_prd_cached_parent(materialized_draft)
                    )
                    if cached_parent is None:
                        # A different writer may have advanced this PRD since
                        # initialize(). Refresh only on cache/revision mismatch;
                        # the normal append path performs no full event parse
                        # or replay-policy rebuild while holding the flock.
                        ordered = self._read_git_events_ordered()
                        prd_policy = self._build_git_prd_replay_policy(ordered)
                        self._git_prd_content_heads = dict(
                            prd_policy.content_heads
                        )
                        self._git_prd_graph_heads = dict(prd_policy.graph_heads)
                        cached_parent = self._git_prd_cached_parent(
                            materialized_draft
                        )
                        observed_lamport = max(
                            observed_lamport,
                            *(event.lamport or 0 for event in ordered),
                        )
                    if cached_parent is not None:
                        parent_event_id = cached_parent
                event_id = hash_event_id(
                    parent_event_id=parent_event_id,
                    action=materialized_draft.action,
                    target_kind=materialized_draft.target_kind,
                    target_id=materialized_draft.target_id,
                    payload=materialized_draft.payload_json,
                    actor=materialized_draft.actor,
                    ts=materialized_draft.timestamp.isoformat(),
                )
                event = Event(
                    id=event_id,
                    parent_event_id=parent_event_id,
                    lamport=observed_lamport + 1,
                    **materialized_draft.model_dump(),
                )
            else:
                # Local mode (log-owned counter). We are inside the flock, so
                # the log tail is the authoritative source of the maximum
                # assigned id.  Reconcile the in-memory counter with the log
                # before incrementing so that two separate processes that both
                # seeded _next_seq from the same stale log_max at initialize()
                # time do NOT assign the same id.  This is the PR #41 Critic-3
                # cross-process id-collision fix (SL1-RR-1).
                #
                # _scan_tail_id() is O(last-line) and already tolerates a torn
                # trailing line, so it is safe to call here under the flock.
                # A coordinated restore can move the authoritative tail
                # backwards while keeping this connection open. Reseed from
                # that tail too: retaining a higher cached counter would leave
                # a gap in the restored local history.
                self._next_seq = self._scan_tail_id()
                self._next_seq += 1
                event_id = f"E{self._next_seq:06d}"
                event = Event(id=event_id, **materialized_draft.model_dump())

            # ---- Phase 3: log-first append ----
            event_line = self._serialize_event_line(event)
            try:
                with open(
                    self._events_path, "a", encoding="utf-8",
                    opener=_state_log_opener,
                ) as log_fh:
                    log_fh.write(event_line)
                    # Phase 4: fsync before COMMIT in strict mode.
                    if self._durability == "strict":
                        log_fh.flush()
                        os.fsync(log_fh.fileno())
            except OSError as exc:
                # Log write failed before COMMIT — nothing was appended. In
                # local mode the counter was already incremented; reverse it
                # so the id is not orphaned (the log has no record of it).
                # Git mode mutates no counter before a successful write — the
                # hash id simply never entered the log.
                if self._events_storage != "git":
                    self._next_seq -= 1
                raise TransactionAborted(
                    f"append: failed to write event {event_id!r} to log: {exc}"
                ) from exc

            if self._events_storage == "git" and event.lamport is not None:
                # Advance the high-water mark HERE — after the log append, not
                # after COMMIT — because the event now exists in the log
                # regardless of how the SQLite mutation below fares, and the
                # next append's "max-seen" must account for it.
                self._max_lamport = event.lamport

            # ---- Phase 5: SQLite mutation ----
            try:
                conn.execute("BEGIN IMMEDIATE")
                spec.write(conn, typed_payload, event)
                # Git mode: a live append is, by construction, the newest
                # event this machine has seen, so it takes the next display
                # seq; a post-merge replay reassigns seq globally in HLC
                # order. Local mode leaves seq NULL — the monotonic id IS the
                # display order.
                self._insert_event_row(
                    conn,
                    event,
                    seq=(
                        self._next_display_seq(conn)
                        if self._events_storage == "git"
                        else None
                    ),
                )
                conn.execute("COMMIT")
            except Exception as exc:
                self._safe_rollback(conn)
                # After the log line has been written (step 3 succeeded), any
                # SQLite failure — including "database is locked" — is a genuine
                # post-log-append failure. The event id is already committed to
                # the log; a caller retry would write a NEW log line with a new
                # id, leaving this one as a phantom. Surface as
                # write_failed_after_log + TransactionAborted so the forward
                # catch-up on the next initialize() can heal the skew.
                #
                # StateLocked is only appropriate BEFORE the log append
                # (the flock-timeout path in _append_lock already handles that).
                # sqlite3.OperationalError is a subclass of Exception so the
                # single branch covers both the "database is locked" case and
                # any other unexpected mutation failure.
                self._append_audit_line(
                    "write_failed_after_log", draft, str(exc), event_id=event_id
                )
                raise TransactionAborted(
                    f"Transaction aborted for event {event_id!r} (log line remains): {exc}"
                ) from exc

            if self._events_storage == "git":
                self._git_validated_log_signature = self._git_log_signature()
                self._remember_git_prd_content_head(event)

        return event

    @staticmethod
    def _bind_live_prd_lifecycle_draft(
        conn: sqlite3.Connection,
        draft: EventDraft,
    ) -> EventDraft:
        """Upgrade legacy-shaped live review calls to exact v21 facts.

        Historical logs remain byte-identifiable by their missing binding and
        demote during replay.  A current in-process caller using the old helper
        shape receives the exact binding from the locked projection before its
        event is canonicalized and written.
        """
        if draft.action not in {"prd.reviewed", "prd.approved"}:
            return draft
        payload = dict(draft.payload_json)
        if payload.get("binding_version") is not None:
            return draft
        prd_id = str(payload.get("prd_id", DEFAULT_PRD_ID))
        row = conn.execute(
            "SELECT revision, status, source_sha256, material_sha256, "
            "content_event_id, review_event_id FROM prds WHERE id = ?",
            (prd_id,),
        ).fetchone()
        if row is None or any(row[index] is None for index in (2, 3, 4)):
            return draft
        payload.update({
            "prd_id": prd_id,
            "expected_revision": int(row[0]),
            "expected_status": payload.get("expected_status") or str(row[1]),
            "binding_version": 1,
            "source_sha256": row[2],
            "material_sha256": row[3],
            "content_event_id": row[4],
        })
        if draft.action == "prd.approved":
            if row[5] is None:
                return draft
            payload["review_event_id"] = row[5]
        return draft.model_copy(update={"payload_json": payload})

    # ------------------------------------------------------------------
    # Replay
    # ------------------------------------------------------------------

    @contextmanager
    def _replay_operation_lock(self) -> Iterator[None]:
        """Fence a live destination while preserving native private scratch replay."""
        with _state_operation_lock(self._db_path):
            _require_no_event_recovery(self._db_path)
            _require_event_storage_fence(self._db_path, self._events_storage)
            if os.path.exists(self._events_path):
                with _schema_initialization_lock(
                    self._db_path, self._events_path, create_missing_log=False,
                ):
                    yield
            else:
                # Backup/repair and explicit CLI replay use an existing scratch
                # database placeholder with a not-yet-created private scratch log.
                # Replay owns removing that placeholder before initialization.
                _require_current_state_lock(self._db_path)
                yield

    def replay_from_empty(self, events_path: str) -> None:
        """Replay under destination custody, fencing retained local converters."""
        with self._replay_operation_lock():
            self._replay_from_empty_under_lock(events_path)

    def _replay_from_empty_under_lock(self, events_path: str) -> None:
        """Reconstruct state.db from events.jsonl. Strict no-skip replay.

        Steps (SL1-RR-1)
        ----------------
        1. Close and delete state.db (+ WAL/SHM sidecars).
        2. Re-open and re-create schema (call initialize()).
        3. Read every line of events_path. Every line is a canonical event fact —
           there is no action-name skip-list. Apply each via ``_write_*`` only
           (no validation, no JSONL logging).
        4. Torn trailing line (from a crash mid-append) is tolerated and skipped.
           Any interior malformed line raises — that is corruption, not a torn write.
        5. Re-seed ``_next_seq`` from the max id seen during replay.
        """
        _require_no_event_recovery(self._db_path)
        _require_no_event_recovery(Path(events_path).parent / "state.db")
        if self._events_storage == "git":
            # v1.22.0 — order-tolerant replay; see _replay_from_empty_git.
            # The strict-sequence body below is the LOCAL path and stays
            # byte-for-byte as shipped (its replay byte-equality guarantee is
            # frozen per the git-backed-events spec, Risks table).
            self._replay_from_empty_git(events_path)
            return

        # Close existing connection.
        self.close()

        # Delete the database file (and any WAL/SHM sidecars).
        self._remove_db_files()

        # Re-open fresh.  initialize() will also seed _next_seq via scan_tail
        # and run forward catch-up — but since we are rebuilding from scratch
        # the catch-up will be a no-op (table_max == log_max after replay).
        # Set _replaying before initialize() so catch-up inside initialize()
        # also suppresses audit side-effects.
        self._replaying = True
        try:
            self.initialize()

            if not os.path.exists(events_path):
                return

            conn = self._require_conn()
            last_event_id = 0

            for i, raw_line, is_last in self._iter_event_log_lines(events_path):
                stripped = raw_line.strip()
                if not stripped:
                    continue

                # Determine if this is the last (possibly torn) line.

                try:
                    raw: dict[str, Any] = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    if is_last:
                        # Torn trailing line — tolerate silently.
                        logger.debug(
                            "replay_from_empty: skipping torn trailing line (line %d): %s",
                            i + 1,
                            exc,
                        )
                        break
                    # Interior malformed line — this is corruption.
                    raise ValueError(
                        f"replay_from_empty: malformed JSON on interior line {i + 1}: {exc}"
                    ) from exc

                try:
                    event = Event.model_validate(raw)
                except Exception as exc:
                    if is_last:
                        # Torn/corrupt trailing line — tolerate.
                        logger.debug(
                            "replay_from_empty: skipping invalid trailing event (line %d): %s",
                            i + 1,
                            exc,
                        )
                        break
                    raise ValueError(
                        f"replay_from_empty: cannot parse Event on interior line {i + 1}: {exc}"
                    ) from exc

                # Apply via _write_* only — no _check_*, no logging.
                self._apply_write_only(conn, event)

                # Track max id for counter re-sync.
                try:
                    seq = int(event.id[1:])
                    if seq > last_event_id:
                        last_event_id = seq
                except (ValueError, IndexError):
                    pass

            # Re-seed counter from the max id replayed. scan_tail already seeded it
            # from the log during initialize() above, but we keep it consistent with
            # what we actually replayed.
            if last_event_id > 0:
                self._next_seq = last_event_id
        finally:
            self._replaying = False

    @staticmethod
    def _git_event_order_key(event: Event) -> tuple[int, datetime.datetime, str]:
        return (event.lamport or 0, event.timestamp, event.id)

    @staticmethod
    def _git_event_material(event: Event) -> str:
        """Return normalized envelope material used to compare duplicate ids."""
        return json.dumps(
            event.model_dump(mode="json", exclude={"id"}),
            sort_keys=True,
            separators=(",", ":"),
        )

    @classmethod
    def _git_event_fingerprint(cls, event: Event) -> str:
        """Return a compact digest of the complete immutable Git envelope."""
        return hashlib.sha256(cls._git_event_material(event).encode("utf-8")).hexdigest()

    @staticmethod
    def _git_projection_material(event: Event) -> str:
        """Return the event material retained by the legacy projection row."""
        return json.dumps(
            event.model_dump(
                mode="json",
                exclude={"id", "parent_event_id", "lamport"},
            ),
            sort_keys=True,
            separators=(",", ":"),
        )

    def _git_validate_projection_material(
        self,
        ordered: list[Event],
        *,
        context: str,
    ) -> None:
        """Validate log envelopes against their last projected fingerprints.

        Event ids are hashes by convention, but a hand edit can retain an id
        while changing the envelope.  The events table predates Git envelopes
        and therefore cannot reconstruct ``parent_event_id`` or ``lamport``.
        A companion fingerprint table preserves that immutable material across
        reopen and lets every external-drift path reject a same-id rewrite.

        A database first opened after this ledger was introduced has no stored
        fingerprints.  For that one compatibility transition, compare every
        field the legacy row *does* retain before seeding the complete digest.
        Subsequent opens validate the full envelope, including parent/clock.
        """
        conn = self._require_conn()
        stored = {
            str(row[0]): str(row[1])
            for row in conn.execute(
                "SELECT event_id, fingerprint FROM git_event_material"
            ).fetchall()
        }
        rows = {
            str(row["id"]): row
            for row in conn.execute(
                "SELECT id, timestamp, actor, action, target_kind, target_id, "
                "payload_json FROM events"
            ).fetchall()
        }
        bootstrap_rows: list[tuple[str, str]] = []
        for event in ordered:
            row = rows.get(event.id)
            if row is None:
                continue
            fingerprint = self._git_event_fingerprint(event)
            prior = stored.get(event.id)
            if prior is not None:
                if prior != fingerprint:
                    raise TransactionAborted(
                        f"{context}: event {event.id!r} has different material "
                        "than the projected Git envelope"
                    )
                continue

            if not self._git_material_ledger_needs_bootstrap:
                raise TransactionAborted(
                    f"{context}: projected Git event {event.id!r} is missing "
                    "its immutable material fingerprint"
                )

            projected = Event(
                id=event.id,
                timestamp=row["timestamp"],
                actor=row["actor"],
                action=row["action"],
                target_kind=row["target_kind"],
                target_id=row["target_id"],
                payload_json=json.loads(row["payload_json"]),
            )
            if self._git_projection_material(projected) != self._git_projection_material(
                event
            ):
                raise TransactionAborted(
                    f"{context}: event {event.id!r} has different material "
                    "than the legacy projection row"
                )
            bootstrap_rows.append((event.id, fingerprint))
        if self._git_material_ledger_needs_bootstrap:
            self._git_bootstrap_material_fingerprints(conn, bootstrap_rows)

    def _git_bootstrap_material_fingerprints(
        self,
        conn: sqlite3.Connection,
        rows: list[tuple[str, str]],
    ) -> None:
        """Seed legacy fingerprints and completion marker atomically."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany(
                "INSERT OR IGNORE INTO git_event_material "
                "(event_id, fingerprint) VALUES (?, ?)",
                rows,
            )
            conn.execute(
                "INSERT OR REPLACE INTO git_event_material_state "
                "(singleton, initialized) VALUES (1, 1)"
            )
            conn.execute("COMMIT")
        except BaseException:
            self._safe_rollback(conn)
            raise
        self._git_material_ledger_needs_bootstrap = False

    def _record_git_event_by_id(
        self,
        events_by_id: dict[str, Event],
        event: Event,
        *,
        context: str,
    ) -> bool:
        """Record one Git event, rejecting an id with conflicting material.

        Returns ``True`` when *event* is an identical duplicate and therefore
        already represented in ``events_by_id``. Every Git-log reader that
        deduplicates by id must use this boundary so a converged projection and
        a fresh rebuild cannot disagree about whether a union log is corrupt.
        """
        existing = events_by_id.get(event.id)
        if existing is None:
            events_by_id[event.id] = event
            return False
        if self._git_event_material(existing) != self._git_event_material(event):
            raise ValueError(
                f"{context}: conflicting duplicate event id {event.id!r}"
            )
        return True

    @staticmethod
    def _git_prd_id(event: Event) -> str:
        value = event.payload_json.get("prd_id", DEFAULT_PRD_ID)
        return value if isinstance(value, str) else DEFAULT_PRD_ID

    @staticmethod
    def _planning_batch_prd_content_operation(
        event: EventDraft | Event,
    ) -> dict[str, Any] | None:
        """Return the sole embedded PRD content operation, when present."""
        if event.action != "planning.batch_applied":
            return None
        operations = event.payload_json.get("operations")
        if not isinstance(operations, list):
            return None
        content = [
            operation
            for operation in operations
            if isinstance(operation, dict)
            and operation.get("action") in {"prd.parsed", "prd.revised"}
        ]
        return content[0] if len(content) == 1 else None

    @classmethod
    def _git_prd_policy_event(cls, event: Event) -> Event:
        """Expose an atomic batch's PRD content to the Git lineage resolver."""
        operation = cls._planning_batch_prd_content_operation(event)
        if operation is None:
            return event
        payload = operation.get("payload_json")
        target_kind = operation.get("target_kind")
        target_id = operation.get("target_id")
        action = operation.get("action")
        if (
            not isinstance(payload, dict)
            or not isinstance(target_kind, str)
            or not isinstance(target_id, str)
            or action not in {"prd.parsed", "prd.revised"}
        ):
            return event
        return event.model_copy(
            update={
                "action": action,
                "target_kind": target_kind,
                "target_id": target_id,
                "payload_json": payload,
            }
        )

    def _build_git_prd_replay_policy(
        self, ordered: list[Event]
    ) -> _GitPrdReplayPolicy:
        """Resolve current PRD branch facts by causal lineage, not file order.

        Historical payloads are deliberately outside this policy: current first
        parses carry ``expected_absent=True``, current revisions carry
        ``expected_status``, and current lifecycle events carry
        ``expected_revision``.  Missing markers retain their original replay
        semantics.
        """
        # One atomic planning event may contain the PRD content transition plus
        # its complete graph. Resolve branch competition using a virtual view of
        # that content operation while retaining the outer event id/ancestry;
        # replay still applies or skips the complete batch as one unit.
        ordered = [self._git_prd_policy_event(event) for event in ordered]
        events_by_id = {event.id: event for event in ordered}
        order_index = {event.id: index for index, event in enumerate(ordered)}

        # Validate the parent graph once with linear auxiliary memory. The old
        # per-event transitive frozenset cache retained O(N^2) ancestor ids for
        # a linear history and was rebuilt under the append flock. A completed
        # set plus one current path detects cycles without materializing any
        # transitive closure; missing parents remain valid historical roots.
        completed: set[str] = set()
        for start_id in events_by_id:
            if start_id in completed:
                continue
            path: list[str] = []
            on_path: set[str] = set()
            current_id: str | None = start_id
            while current_id is not None and current_id in events_by_id:
                if current_id in completed:
                    break
                if current_id in on_path:
                    raise ValueError(
                        "git PRD replay policy: parent_event_id cycle detected"
                    )
                path.append(current_id)
                on_path.add(current_id)
                current_id = events_by_id[current_id].parent_event_id
            completed.update(path)

        # Materialize the parent forest once. Euler intervals make causal
        # ancestry checks O(1), and the DFS also records the nearest same-PRD
        # content ancestor for every event. This replaces repeated parent walks
        # that made long revision/review histories cubic.
        children: dict[str, list[str]] = {event_id: [] for event_id in events_by_id}
        roots: list[str] = []
        for event_id, event in events_by_id.items():
            parent_id = event.parent_event_id
            if parent_id is None or parent_id not in events_by_id:
                roots.append(event_id)
            else:
                children[parent_id].append(event_id)
        roots.sort(key=order_index.__getitem__)
        for child_ids in children.values():
            child_ids.sort(key=order_index.__getitem__)

        entry: dict[str, int] = {}
        exit_: dict[str, int] = {}
        nearest_content_id: dict[str, str | None] = {}
        latest_content: dict[str, str] = {}
        visit_index = 0
        for root_id in roots:
            stack: list[tuple[str, bool, str | None, str]] = [
                (root_id, False, None, "")
            ]
            while stack:
                event_id, leaving, previous_content, prd_id = stack.pop()
                event = events_by_id[event_id]
                if leaving:
                    exit_[event_id] = visit_index
                    if previous_content is None:
                        latest_content.pop(prd_id, None)
                    else:
                        latest_content[prd_id] = previous_content
                    continue
                prd_id = self._git_prd_id(event)
                nearest_content_id[event_id] = latest_content.get(prd_id)
                entry[event_id] = visit_index
                visit_index += 1
                previous_content = latest_content.get(prd_id)
                if event.action in {"prd.parsed", "prd.revised"}:
                    latest_content[prd_id] = event_id
                stack.append((event_id, True, previous_content, prd_id))
                for child_id in reversed(children[event_id]):
                    stack.append((child_id, False, None, ""))

        def descends(event: Event, ancestor_id: str) -> bool:
            if ancestor_id not in entry or event.id not in entry:
                return False
            return (
                entry[ancestor_id] < entry[event.id]
                and entry[event.id] < exit_[ancestor_id]
            )

        def nearest_content_ancestor(event: Event) -> Event | None:
            ancestor_id = nearest_content_id.get(event.id)
            return events_by_id.get(ancestor_id) if ancestor_id is not None else None

        current_parses = [
            event
            for event in ordered
            if event.action == "prd.parsed"
            and event.payload_json.get("expected_absent") is True
        ]
        parse_winners: dict[str, str] = {}
        losing_content: set[str] = set()
        for event in current_parses:
            prd_id = self._git_prd_id(event)
            if prd_id in parse_winners:
                losing_content.add(event.id)
            else:
                parse_winners[prd_id] = event.id

        snapshot_cache: dict[str, _ReplayContentSnapshot] = {}

        def requirement_hash(requirement: dict[str, Any]) -> int:
            canonical_requirement = Requirement.model_validate(requirement).model_dump(
                mode="json"
            )
            canonical = json.dumps(
                canonical_requirement,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            return int.from_bytes(hashlib.sha256(canonical).digest())

        def prior_requirement_hash(
            snapshot: _ReplayContentSnapshot | None, requirement_id: str
        ) -> int | None:
            current = snapshot
            while current is not None:
                if requirement_id in current.requirement_delta:
                    return current.requirement_delta[requirement_id]
                current = current.parent
            return None

        def current_requirement_hash(
            delta: dict[str, int | None],
            base: _ReplayContentSnapshot | None,
            requirement_id: str,
        ) -> int | None:
            if requirement_id in delta:
                return delta[requirement_id]
            return prior_requirement_hash(base, requirement_id)

        def content_snapshot(event: Event) -> _ReplayContentSnapshot:
            pending: list[Event] = []
            current: Event | None = event
            while current is not None and current.id not in snapshot_cache:
                pending.append(current)
                if current.action == "prd.parsed":
                    break
                current = nearest_content_ancestor(current)
            for item_event in reversed(pending):
                payload = item_event.payload_json
                requirement_delta: dict[str, int | None]
                if item_event.action == "prd.parsed":
                    requirements = {
                        str(item.get("id")): item
                        for item in payload.get("requirements", [])
                        if isinstance(item, dict) and item.get("id") is not None
                    }
                    parsed_requirement_delta = {
                        requirement_id: requirement_hash(requirement)
                        for requirement_id, requirement in requirements.items()
                    }
                    requirement_delta = dict(parsed_requirement_delta)
                    requirements_xor = 0
                    for item_hash in parsed_requirement_delta.values():
                        requirements_xor ^= item_hash
                    requirements_count = len(requirement_delta)
                    base_snapshot = None
                else:
                    base = nearest_content_ancestor(item_event)
                    base_snapshot = (
                        snapshot_cache.get(base.id) if base is not None else None
                    )
                    requirement_delta = {}
                    requirements_xor = (
                        base_snapshot.requirements_xor
                        if base_snapshot is not None
                        else 0
                    )
                    requirements_count = (
                        base_snapshot.requirements_count
                        if base_snapshot is not None
                        else 0
                    )

                    for requirement in payload.get("requirements_superseded", []):
                        if not isinstance(requirement, dict):
                            continue
                        requirement_id = str(requirement.get("id"))
                        old_hash = current_requirement_hash(
                            requirement_delta, base_snapshot, requirement_id
                        )
                        if old_hash is not None:
                            requirements_xor ^= old_hash
                            requirements_count -= 1
                        requirement_delta[requirement_id] = None
                    for key in ("requirements_unchanged", "requirements_added"):
                        for requirement in payload.get(key, []):
                            if (
                                isinstance(requirement, dict)
                                and requirement.get("id") is not None
                            ):
                                requirement_id = str(requirement["id"])
                                is_addition = key == "requirements_added"
                                old_hash = None
                                if not is_addition:
                                    old_hash = current_requirement_hash(
                                        requirement_delta,
                                        base_snapshot,
                                        requirement_id,
                                    )
                                new_hash = requirement_hash(requirement)
                                if old_hash is None:
                                    requirements_count += 1
                                else:
                                    requirements_xor ^= old_hash
                                requirements_xor ^= new_hash
                                # Keep the hash carried by this event even when
                                # it is semantically unchanged. Real producers
                                # include every live requirement in
                                # ``requirements_unchanged``; retaining those
                                # compact hashes makes the next revision's
                                # lookup O(1) instead of walking the complete
                                # title-history lineage. This remains linear in
                                # the requirement entries already present in
                                # the event log and never copies full models.
                                requirement_delta[requirement_id] = new_hash
                snapshot_cache[item_event.id] = _ReplayContentSnapshot(
                    parent=base_snapshot,
                    title=str(payload.get("title", "")),
                    target_version=payload.get("target_version"),
                    target_tag=payload.get("target_tag"),
                    summary=payload.get("summary", ""),
                    goals=payload.get("goals", []),
                    non_goals=payload.get("non_goals", []),
                    acceptance_criteria=payload.get("acceptance_criteria", []),
                    risks=payload.get("risks", []),
                    open_questions=payload.get("open_questions", []),
                    assumptions=payload.get("assumptions", []),
                    source_sha256=payload.get("source_sha256"),
                    material_sha256=payload.get("material_sha256"),
                    requirements_xor=requirements_xor,
                    requirements_count=requirements_count,
                    requirement_delta=requirement_delta,
                )
            return snapshot_cache[event.id]

        def is_material(event: Event, base: Event) -> bool:
            current = content_snapshot(event)
            previous = content_snapshot(base)
            # Every semantic content change competes for the causal lineage.
            # A requirement carried in ``requirements_unchanged`` may still
            # edit its text/metadata, and the scalar/list PRD fields are also
            # contract state.  Only a pure title change may merge as an
            # independent overlay; an exact no-op is neither kind.
            return not current.same_content_except_title(previous)

        def is_title_only(event: Event, base: Event) -> bool:
            current = content_snapshot(event)
            previous = content_snapshot(base)
            return (
                current.title != previous.title
                and current.same_content_except_title(previous)
            )

        canonical_content_base_cache: dict[str, Event] = {}

        def canonical_content_base(event: Event) -> Event | None:
            """Collapse non-material ancestors onto their shared content base.

            Concurrent renames are independent overlays and exact no-ops add no
            content at all. Material work descended from either still competes
            for one content lineage. Cache the collapse so a deep transparent
            history remains linear.
            """
            current = nearest_content_ancestor(event)
            if current is None:
                return None
            transparent_path: list[Event] = []
            while current.id not in canonical_content_base_cache:
                parent = nearest_content_ancestor(current)
                if parent is None or is_material(current, parent):
                    canonical_content_base_cache[current.id] = current
                    break
                transparent_path.append(current)
                current = parent
            canonical = canonical_content_base_cache[current.id]
            for transparent_event in transparent_path:
                canonical_content_base_cache[transparent_event.id] = canonical
            return canonical

        current_revisions = [
            event
            for event in ordered
            if event.action == "prd.revised"
            and event.payload_json.get("expected_status") is not None
        ]
        groups: dict[tuple[str, str], list[Event]] = {}
        invalid_current_content: set[str] = set()
        for event in current_revisions:
            base = canonical_content_base(event)
            # Current producers opt into causal replay explicitly. Unlike
            # unmarked historical events, they may not become synthetic roots:
            # a missing/wrong-PRD parent would otherwise graft an unrelated
            # revision onto whichever PRD row happened to project first.
            if base is None or self._git_prd_id(base) != self._git_prd_id(event):
                invalid_current_content.add(event.id)
                continue
            revision = event.payload_json.get("revision")
            if not isinstance(revision, int):
                continue
            # Revision numbers count transparent title/no-op revisions as well
            # as material ones. Two branches can therefore describe competing
            # material descendants of the same semantic base as r2 and r3.
            # Grouping by revision would admit both and splice their diffs into
            # one projection. The canonical content base is the conflict key;
            # the revision remains metadata for title-overlay ranking only.
            key = (self._git_prd_id(event), base.id)
            groups.setdefault(key, []).append(event)

        skip: set[str] = set(losing_content | invalid_current_content)
        losing_content.update(invalid_current_content)
        active_material: list[Event] = []
        # (revision, contribution kind, deterministic event order, title).
        # A same-revision title-only sibling is the independent rename overlay
        # and therefore outranks the material event's title; any accepted
        # higher revision outranks both kinds from an older revision.
        overlay_candidates: dict[str, tuple[int, int, int, str, str]] = {}
        sorted_groups = sorted(
            groups.items(),
            # A malformed union can give a child a lower Lamport value than its
            # parent. Resolve groups in causal/topological order anyway so a
            # losing material parent is known before any transparent descendant
            # can contribute a title overlay. Euler entry is independent of the
            # physical union-file permutation and always visits parents first.
            key=lambda item: (
                min(entry[event.id] for event in item[1]),
                item[0],
            ),
        )
        for (prd_id, base_id), candidates in sorted_groups:
            if base_id in losing_content:
                skip.update(event.id for event in candidates)
                losing_content.update(event.id for event in candidates)
                continue
            base = events_by_id[base_id]
            material = [event for event in candidates if is_material(event, base)]
            # Every accepted title-only group participates in the overlay
            # ranking, not only a group that also contains a material sibling.
            # A title-only descendant can be the next valid revision after a
            # canonical material winner; omitting that group here allowed an
            # older sibling overlay to overwrite the descendant in the final
            # overlay pass. The losing-lineage guard above runs first, so a
            # stale/unrelated descendant cannot enter this ranking.
            title_changes = [
                event for event in candidates if is_title_only(event, base)
            ]
            if title_changes:
                selected = max(
                    title_changes,
                    key=lambda event: (
                        int(event.payload_json["revision"]),
                        order_index[event.id],
                        str(event.payload_json.get("title", "")),
                        event.timestamp.isoformat(),
                    ),
                )
                title = str(selected.payload_json.get("title", ""))
                selected_revision = int(selected.payload_json["revision"])
                rank = (
                    selected_revision,
                    1,
                    order_index[selected.id],
                    title,
                    selected.timestamp.isoformat(),
                )
                if rank > overlay_candidates.get(
                    prd_id, (-1, -1, -1, "", "")
                ):
                    overlay_candidates[prd_id] = rank
            if not material:
                continue
            canonical = min(material, key=self._git_event_order_key)
            # The selected material revision owns the title at its revision
            # even when it restores the semantic base's title. This lets a
            # newer causal revision override an older title-only ancestor while
            # preserving the same-revision sibling-overlay rule above.
            title = str(canonical.payload_json.get("title", ""))
            canonical_revision = int(canonical.payload_json["revision"])
            rank = (
                canonical_revision,
                0,
                order_index[canonical.id],
                title,
                canonical.timestamp.isoformat(),
            )
            if rank > overlay_candidates.get(prd_id, (-1, -1, -1, "", "")):
                overlay_candidates[prd_id] = rank
            active_material.append(canonical)
            for candidate in candidates:
                if candidate.id == canonical.id:
                    continue
                if descends(canonical, candidate.id):
                    # A transparent revision on the causal path to the winner
                    # is history, not a competing branch. It must project so
                    # lifecycle facts between it and the material descendant
                    # survive an exact replay. Only unrelated siblings and
                    # their descendants belong to the losing lineage.
                    continue
                skip.add(candidate.id)
                losing_content.add(candidate.id)

        # A graph-only planning batch is a derived fact, not independent PRD
        # content. It may project only when its exact causal content ancestor
        # survives branch resolution, matches the revision and source digest
        # the planner observed, and belongs to the final accepted lineage. A
        # graph may precede a later accepted content revision only when that
        # revision causally descends from the graph. Sibling graphs are losing
        # derived lineages even when both branches happen to use revision N.
        accepted_content_heads: dict[str, Event] = {}
        for content_event in ordered:
            if content_event.id in skip or content_event.action not in {
                "prd.parsed",
                "prd.revised",
            }:
                continue
            accepted_content_heads[self._git_prd_id(content_event)] = content_event

        losing_graphs: set[str] = set()
        for event in ordered:
            if event.action != "planning.batch_applied":
                continue
            prd_id = self._git_prd_id(event)
            expected_revision = event.payload_json.get("expected_prd_revision")
            expected_source = event.payload_json.get(
                "expected_prd_source_sha256"
            )
            base = nearest_content_ancestor(event)
            base_revision = (
                1
                if base is not None and base.action == "prd.parsed"
                else (
                    base.payload_json.get("revision")
                    if base is not None and base.action == "prd.revised"
                    else None
                )
            )
            base_source = (
                base.payload_json.get("source_sha256")
                if base is not None
                else None
            )
            accepted_head = accepted_content_heads.get(prd_id)
            belongs_to_final_lineage = (
                accepted_head is not None
                and (
                    (base is not None and base.id == accepted_head.id)
                    or descends(accepted_head, event.id)
                )
            )
            if (
                base is None
                or base.id in losing_content
                or base.id in skip
                or not isinstance(expected_revision, int)
                or isinstance(expected_revision, bool)
                or not isinstance(base_revision, int)
                or isinstance(base_revision, bool)
                or expected_revision != base_revision
                or expected_source != base_source
                or not belongs_to_final_lineage
            ):
                skip.add(event.id)
                losing_graphs.add(event.id)

        def entity_key(kind: Any, entity_id: Any) -> tuple[str, str] | None:
            if kind not in {"feature", "task", "claim", "evidence", "bundle"}:
                return None
            if not isinstance(entity_id, str) or not entity_id:
                return None
            return kind, entity_id

        def event_writes(event: Event) -> set[tuple[str, str]]:
            """Entity identities whose projected value this event mutates."""
            writes: set[tuple[str, str]] = set()
            operations = (
                event.payload_json.get("operations")
                if event.action == "planning.batch_applied"
                else None
            )
            if isinstance(operations, list):
                for operation in operations:
                    if not isinstance(operation, dict):
                        continue
                    key = entity_key(
                        operation.get("target_kind"),
                        operation.get("target_id"),
                    )
                    if key is not None:
                        writes.add(key)
                return writes
            if event.action == "task.expanded":
                subtasks = event.payload_json.get("subtasks")
                if isinstance(subtasks, list):
                    for subtask in subtasks:
                        if not isinstance(subtask, dict):
                            continue
                        subtask_key = entity_key("task", subtask.get("id"))
                        if subtask_key is not None:
                            writes.add(subtask_key)
                return writes
            if event.action == "bundle.claimed":
                coordinator = entity_key("claim", event.payload_json.get("id"))
                if coordinator is not None:
                    writes.add(coordinator)
                member_claims = event.payload_json.get("member_claims")
                if isinstance(member_claims, list):
                    for member in member_claims:
                        if not isinstance(member, dict):
                            continue
                        member_claim = entity_key("claim", member.get("id"))
                        if member_claim is not None:
                            writes.add(member_claim)
            key = entity_key(event.target_kind, event.target_id)
            if key is not None:
                writes.add(key)
            return writes

        def payload_references(
            payload: dict[str, Any], *, action: Any = None
        ) -> set[tuple[str, str]]:
            references: set[tuple[str, str]] = set()
            for field, kind in (
                ("feature_id", "feature"),
                ("task_id", "task"),
                ("parent_task_id", "task"),
                ("claim_id", "claim"),
                ("bundle_claim_id", "claim"),
                ("evidence_id", "evidence"),
                ("bundle_id", "bundle"),
                ("replacement_bundle_id", "bundle"),
            ):
                key = entity_key(kind, payload.get(field))
                if key is not None:
                    references.add(key)
            for field, kind in (
                ("dependencies", "task"),
                ("expected_dependencies", "task"),
                ("task_ids", "task"),
                ("member_task_ids", "task"),
                ("claim_ids", "claim"),
            ):
                values = payload.get(field)
                if not isinstance(values, list):
                    continue
                for value in values:
                    key = entity_key(kind, value)
                    if key is not None:
                        references.add(key)
            if action == "feature.created":
                tasks = payload.get("tasks")
                if isinstance(tasks, list):
                    for task_id in tasks:
                        key = entity_key("task", task_id)
                        if key is not None:
                            references.add(key)
            nested_field = {
                "task.dependencies_batch_edited": "edits",
                "task.expanded": "subtasks",
                "bundle.claimed": "member_claims",
            }.get(action)
            nested_values = (
                payload.get(nested_field) if nested_field is not None else None
            )
            if isinstance(nested_values, list):
                for nested in nested_values:
                    if isinstance(nested, dict):
                        references.update(payload_references(nested))
            return references

        def event_references(event: Event) -> set[tuple[str, str]]:
            references = event_writes(event)
            operations = (
                event.payload_json.get("operations")
                if event.action == "planning.batch_applied"
                else None
            )
            if isinstance(operations, list):
                for operation in operations:
                    if not isinstance(operation, dict):
                        continue
                    payload = operation.get("payload_json")
                    if isinstance(payload, dict):
                        references.update(
                            payload_references(
                                payload,
                                action=operation.get("action"),
                            )
                        )
                return references
            references.update(
                payload_references(event.payload_json, action=event.action)
            )
            return references

        # Physical hash ancestry expresses append order, not semantic
        # dependence. Propagate a rejected graph only through events that
        # reference an entity actually written by that graph (and through
        # identities written by those skipped descendants). A same- or
        # cross-PRD transition on pre-existing state remains independent even
        # when its generic hash parent happens to be the losing graph tail.
        active_taint: dict[tuple[str, str], int] = {}
        for root_id in roots:
            taint_stack: list[
                tuple[str, bool, tuple[tuple[str, str], ...]]
            ] = [(root_id, False, ())]
            while taint_stack:
                event_id, leaving, additions = taint_stack.pop()
                if leaving:
                    for key in additions:
                        remaining = active_taint[key] - 1
                        if remaining:
                            active_taint[key] = remaining
                        else:
                            del active_taint[key]
                    continue
                event = events_by_id[event_id]
                added: tuple[tuple[str, str], ...] = ()
                if event_id in losing_graphs:
                    added = tuple(event_writes(event))
                elif active_taint and any(
                    key in active_taint for key in event_references(event)
                ):
                    skip.add(event_id)
                    added = tuple(event_writes(event))
                for key in added:
                    active_taint[key] = active_taint.get(key, 0) + 1
                taint_stack.append((event_id, True, added))
                for child_id in reversed(children[event_id]):
                    taint_stack.append((child_id, False, ()))

        current_lifecycle = [
            event
            for event in ordered
            if event.action in {"prd.reviewed", "prd.approved"}
            and event.payload_json.get("expected_revision") is not None
        ]
        material_events_by_base: dict[tuple[str, str], list[Event]] = {}
        for material_event in active_material:
            # Match lifecycle siblings against the same semantic base used to
            # resolve material conflicts. A material edit may descend through
            # transparent title/no-op revisions; indexing it by only its
            # immediate content parent would let a stale lifecycle fact on the
            # pre-rename base promote the new material content.
            base = canonical_content_base(material_event)
            if base is not None:
                material_events_by_base.setdefault(
                    (self._git_prd_id(material_event), base.id), []
                ).append(material_event)
        for material_events in material_events_by_base.values():
            material_events.sort(key=lambda item: entry[item.id])

        lifecycle_status_rank = {"draft": 0, "reviewed": 1, "approved": 2}

        def material_observed_lifecycle(
            material_event: Event, lifecycle_event: Event
        ) -> bool:
            """Whether a winning material event attests this earlier transition."""
            if self._git_event_order_key(lifecycle_event) >= self._git_event_order_key(
                material_event
            ):
                return False
            observed = material_event.payload_json.get("expected_status")
            required = (
                "reviewed"
                if lifecycle_event.action == "prd.reviewed"
                else "approved"
            )
            return (
                isinstance(observed, str)
                and lifecycle_status_rank.get(observed, -1)
                >= lifecycle_status_rank[required]
            )

        for event in current_lifecycle:
            prd_id = self._git_prd_id(event)
            winning_parse = parse_winners.get(prd_id)
            if winning_parse is not None and not descends(event, winning_parse):
                skip.add(event.id)
                continue
            base = nearest_content_ancestor(event)
            if base is None or base.id in losing_content or base.id in skip:
                skip.add(event.id)
                continue
            expected_revision = event.payload_json.get("expected_revision")
            base_revision = (
                1 if base.action == "prd.parsed" else base.payload_json.get("revision")
            )
            if (
                not isinstance(expected_revision, int)
                or isinstance(expected_revision, bool)
                or not isinstance(base_revision, int)
                or isinstance(base_revision, bool)
                or expected_revision != base_revision
            ):
                skip.add(event.id)
                continue
            if event.payload_json.get("binding_version") == 1:
                base_payload = base.payload_json
                if (
                    event.payload_json.get("source_sha256")
                    != base_payload.get("source_sha256")
                    or event.payload_json.get("material_sha256")
                    != base_payload.get("material_sha256")
                    or event.payload_json.get("content_event_id") != base.id
                ):
                    skip.add(event.id)
                    continue
                if event.action == "prd.approved":
                    review_event_id = event.payload_json.get("review_event_id")
                    review_event = events_by_id.get(review_event_id)
                    if (
                        not isinstance(review_event_id, str)
                        or review_event is None
                        or review_event.action != "prd.reviewed"
                        or review_event.id in skip
                        or not descends(event, review_event.id)
                        or review_event.payload_json.get("content_event_id") != base.id
                    ):
                        skip.add(event.id)
                        continue
            # Material revisions with this exact content base must all descend
            # from a historical lifecycle fact. Otherwise the lifecycle event
            # is a stale sibling and cannot promote the winning revision.
            material_events = material_events_by_base.get((prd_id, base.id), [])
            non_descendants = [
                material_event
                for material_event in material_events
                if not descends(material_event, event.id)
            ]
            if non_descendants and not all(
                material_observed_lifecycle(material_event, event)
                for material_event in non_descendants
            ):
                skip.add(event.id)

        content_heads: dict[str, tuple[int, str, str | None]] = {}
        for event in ordered:
            if event.id in skip:
                continue
            if event.action == "prd.parsed":
                revision = 1
            elif event.action == "prd.revised":
                revision_raw = event.payload_json.get("revision")
                if not isinstance(revision_raw, int) or isinstance(
                    revision_raw, bool
                ):
                    continue
                revision = revision_raw
            else:
                continue
            # Replay applies accepted content in this exact order; assigning
            # on every event reproduces the final projected owner even for
            # historical destructive parses whose revision resets to one.
            source_sha256 = event.payload_json.get("source_sha256")
            content_heads[self._git_prd_id(event)] = (
                revision,
                event.id,
                source_sha256 if isinstance(source_sha256, str) else None,
            )

        graph_heads: dict[str, tuple[int, str | None, str]] = {}
        for event in ordered:
            if event.id in skip or event.action != "planning.batch_applied":
                continue
            prd_id = self._git_prd_id(event)
            content_head = content_heads.get(prd_id)
            base = nearest_content_ancestor(event)
            if content_head is None or base is None or base.id != content_head[1]:
                continue
            expected_revision = event.payload_json.get("expected_prd_revision")
            expected_source = event.payload_json.get(
                "expected_prd_source_sha256"
            )
            if (
                expected_revision == content_head[0]
                and expected_source == content_head[2]
            ):
                graph_heads[prd_id] = (
                    content_head[0],
                    content_head[2],
                    event.id,
                )

        return _GitPrdReplayPolicy(
            skip_projection=frozenset(skip),
            title_overlays={
                prd_id: (rank[3], rank[4])
                for prd_id, rank in overlay_candidates.items()
            },
            content_heads=content_heads,
            graph_heads=graph_heads,
        )

    @staticmethod
    def _apply_git_prd_title_overlays(
        conn: sqlite3.Connection, overlays: dict[str, tuple[str, str]]
    ) -> None:
        if not overlays:
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            for prd_id, (title, timestamp) in overlays.items():
                conn.execute(
                    """
                    UPDATE prds
                       SET title = ?,
                           updated_at = CASE
                               WHEN updated_at IS NULL OR updated_at < ? THEN ?
                               ELSE updated_at
                           END
                     WHERE id = ?
                    """,
                    (title, timestamp, timestamp, prd_id),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def _replay_from_empty_git(self, events_path: str) -> None:
        """Order-tolerant rebuild for ``events_storage: git`` (v1.22.0 Phase A).

        Differences from the strict local replay, each forced by the
        ``merge=union`` git layout:

        1. **Dedupe by event id.** A union merge can duplicate a line (the
           same event present on both sides of the merge). Identical id ⇒
           identical content — the id is a content hash — so the first
           occurrence applies and the rest are skipped (idempotent replay).
        2. **Order by (lamport, ts, event_id)**, not file order. Line order
           across a merge point is arbitrary; the hybrid-logical-clock sort
           makes the rebuild deterministic no matter how two branches'
           suffixes interleaved. Competing events that do not commute (two
           ``claim.created`` on one task) therefore resolve the same way on
           every machine: earliest (lamport, ts, id) applies first and wins
           the task transition. (Materializing the loser as
           ``claim.superseded`` is the Phase B reconciler's job.)
        3. **seq assignment.** Events are applied in HLC order and numbered
           1..N into the projection's ``seq`` column — derived display state,
           never written back to the log.

        Torn-trailing-line tolerance matches the local path exactly: only the
        final line may fail to parse (crash mid-append); interior damage
        raises — that is corruption, not a torn write.
        """
        # A failed/unstable replay must never retain a signature from the
        # projection that is about to be replaced.
        self._git_validated_log_signature = None
        # Close and delete state.db (+ WAL/SHM sidecars), same as local replay.
        self.close()
        self._remove_db_files()

        # Set _replaying before initialize() so the git convergence check is
        # skipped (we ARE the convergence) and audit side-effects in _write_*
        # stay suppressed, same contract as the local path.
        self._replaying = True
        try:
            self.initialize()
            source_signature = self._git_path_signature(events_path)

            if not os.path.exists(events_path):
                if source_signature != self._git_path_signature(events_path):
                    raise TransactionAborted(
                        "git replay integrity: events source changed while "
                        "the projection was being rebuilt"
                    )
                if self._git_material_ledger_needs_bootstrap:
                    self._git_bootstrap_material_fingerprints(
                        self._require_conn(), []
                    )
                if os.path.abspath(events_path) == os.path.abspath(self._events_path):
                    self._git_validated_log_signature = source_signature
                return

            conn = self._require_conn()

            events_by_id: dict[str, Event] = {}
            for i, raw_line, is_last in self._iter_event_log_lines(events_path):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    raw: dict[str, Any] = json.loads(stripped)
                    event = Event.model_validate(raw)
                except Exception as exc:
                    # JSON decode and envelope validation share one tolerance
                    # rule: a damaged FINAL line is a torn write, anything
                    # interior is corruption.
                    if is_last:
                        logger.debug(
                            "git replay: skipping torn trailing line (line %d): %s",
                            i + 1,
                            exc,
                        )
                        break
                    raise ValueError(
                        f"git replay: malformed event on interior line {i + 1}: {exc}"
                    ) from exc
                if self._record_git_event_by_id(
                    events_by_id,
                    event,
                    context="git replay",
                ):
                    # merge=union may duplicate one identical line, but an id
                    # collision or corrupted union must not make replay depend
                    # on whichever physical occurrence appeared first.
                    logger.debug("git replay: duplicate event %s skipped", event.id)
                    continue

            # Hybrid-logical-clock order. A missing lamport (hand-edited or
            # not-yet-migrated line) sorts first as 0 rather than crashing
            # the rebuild; timestamps are tz-aware (model-enforced) so the
            # datetime comparison is total.
            ordered = sorted(
                events_by_id.values(),
                key=self._git_event_order_key,
            )
            prd_policy = self._build_git_prd_replay_policy(ordered)
            self._git_prd_content_heads = dict(prd_policy.content_heads)
            self._git_prd_graph_heads = dict(prd_policy.graph_heads)

            max_lamport = 0
            for seq, event in enumerate(ordered, start=1):
                self._apply_write_only(
                    conn,
                    event,
                    seq=seq,
                    skip_projection=event.id in prd_policy.skip_projection,
                )
                if event.lamport is not None and event.lamport > max_lamport:
                    max_lamport = event.lamport
            self._apply_git_prd_title_overlays(conn, prd_policy.title_overlays)
            self._max_lamport = max_lamport
            if self._git_material_ledger_needs_bootstrap:
                self._git_bootstrap_material_fingerprints(conn, [])
            signature_after = self._git_path_signature(events_path)
            if source_signature != signature_after:
                raise TransactionAborted(
                    "git replay integrity: events source changed while "
                    "the projection was being rebuilt"
                )
            if os.path.abspath(events_path) == os.path.abspath(self._events_path):
                self._git_validated_log_signature = signature_after
        finally:
            self._replaying = False

    def replay_to_event_id(self, events_path: str, stop_after_event_id: str) -> None:
        """Replay a prefix under the same destination coordination as writers."""
        with self._replay_operation_lock():
            self._replay_to_event_id_under_lock(events_path, stop_after_event_id)

    def _replay_to_event_id_under_lock(self, events_path: str, stop_after_event_id: str) -> None:
        """Reconstruct state.db AS OF a bounded prefix of the log (read-only).

        Like :meth:`replay_from_empty`, but stops after applying the event whose
        id equals ``stop_after_event_id`` — every event ordered after it is left
        unapplied. This rebuilds the projection exactly as it stood the instant
        that event committed, which is how a caller inspects a PRD at an earlier
        revision: replaying ``[prd.parsed(rev1), prd.revised(rev2)]`` and
        stopping after the ``prd.parsed`` id yields the rev1 live set; stopping
        after the ``prd.revised`` id yields the rev2 set.

        Bounded replay reuses the SAME ``_apply_write_only`` path and the SAME
        per-mode ordering / torn-trailing-line tolerance as
        :meth:`replay_from_empty`, so the rebuilt prefix is byte-identical to the
        prefix a full replay would produce — there is no second apply
        implementation and no divergence between the bounded and unbounded
        variants.

        - **Local mode**: events apply in file order (the canonical local order),
          stopping after the line whose id matches.
        - **Git mode**: events apply in hybrid-logical-clock order
          ``(lamport, ts, id)`` after deduping by id — identical to
          ``_replay_from_empty_git`` — stopping after the matching id in that
          order.

        Read-only: applying via ``_apply_write_only`` writes ONLY the projection
        (state.db); no new line is appended to events.jsonl. The counter
        (``_next_seq`` / ``_max_lamport``) is re-seeded from the events that were
        actually applied, so a subsequent append would continue from the bounded
        prefix — callers using this for inspection should treat the backend as
        a throwaway snapshot.

        Raises ``ValueError`` if ``stop_after_event_id`` is not found in the log
        (an unbounded replay would have applied a different set, so silently
        replaying everything would be a lie about the bound).
        """
        _require_no_event_recovery(self._db_path)
        _require_no_event_recovery(Path(events_path).parent / "state.db")
        if self._events_storage == "git":
            self._replay_to_event_id_git(events_path, stop_after_event_id)
            return

        # Close existing connection.
        self.close()

        # Delete the database file (and any WAL/SHM sidecars).
        self._remove_db_files()

        self._replaying = True
        try:
            self.initialize()

            if not os.path.exists(events_path):
                raise ValueError(
                    f"replay_to_event_id: events.jsonl does not exist but "
                    f"stop_after_event_id {stop_after_event_id!r} was requested."
                )

            conn = self._require_conn()
            last_event_id = 0
            found = False

            for i, raw_line, is_last in self._iter_event_log_lines(events_path):
                stripped = raw_line.strip()
                if not stripped:
                    continue

                try:
                    raw: dict[str, Any] = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    if is_last:
                        logger.debug(
                            "replay_to_event_id: skipping torn trailing line "
                            "(line %d): %s",
                            i + 1,
                            exc,
                        )
                        break
                    raise ValueError(
                        f"replay_to_event_id: malformed JSON on interior line "
                        f"{i + 1}: {exc}"
                    ) from exc

                try:
                    event = Event.model_validate(raw)
                except Exception as exc:
                    if is_last:
                        logger.debug(
                            "replay_to_event_id: skipping invalid trailing event "
                            "(line %d): %s",
                            i + 1,
                            exc,
                        )
                        break
                    raise ValueError(
                        f"replay_to_event_id: cannot parse Event on interior line "
                        f"{i + 1}: {exc}"
                    ) from exc

                self._apply_write_only(conn, event)

                try:
                    seq = int(event.id[1:])
                    if seq > last_event_id:
                        last_event_id = seq
                except (ValueError, IndexError):
                    pass

                if event.id == stop_after_event_id:
                    found = True
                    break

            if not found:
                raise ValueError(
                    f"replay_to_event_id: stop_after_event_id "
                    f"{stop_after_event_id!r} not found in {events_path}."
                )

            if last_event_id > 0:
                self._next_seq = last_event_id
        finally:
            self._replaying = False

    def _replay_to_event_id_git(
        self, events_path: str, stop_after_event_id: str
    ) -> None:
        """Bounded rebuild for ``events_storage: git`` — the git-mode half of
        :meth:`replay_to_event_id`.

        Mirrors :meth:`_replay_from_empty_git` exactly (dedupe by id,
        hybrid-logical-clock ordering, torn-trailing-line tolerance, seq
        assignment) but stops after the event whose id equals
        ``stop_after_event_id`` in HLC order. Raises ``ValueError`` if that id
        is absent from the log.
        """
        self._git_validated_log_signature = None
        self.close()
        self._remove_db_files()

        self._replaying = True
        try:
            self.initialize()
            source_signature = self._git_path_signature(events_path)

            if not os.path.exists(events_path):
                raise ValueError(
                    f"replay_to_event_id: events.jsonl does not exist but "
                    f"stop_after_event_id {stop_after_event_id!r} was requested."
                )

            conn = self._require_conn()

            events_by_id: dict[str, Event] = {}
            for i, raw_line, is_last in self._iter_event_log_lines(events_path):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    raw: dict[str, Any] = json.loads(stripped)
                    event = Event.model_validate(raw)
                except Exception as exc:
                    if is_last:
                        logger.debug(
                            "git bounded replay: skipping torn trailing line "
                            "(line %d): %s",
                            i + 1,
                            exc,
                        )
                        break
                    raise ValueError(
                        f"git bounded replay: malformed event on interior line "
                        f"{i + 1}: {exc}"
                    ) from exc
                if self._record_git_event_by_id(
                    events_by_id,
                    event,
                    context="git bounded replay",
                ):
                    logger.debug(
                        "git bounded replay: duplicate event %s skipped", event.id
                    )
                    continue

            if stop_after_event_id not in events_by_id:
                raise ValueError(
                    f"replay_to_event_id: stop_after_event_id "
                    f"{stop_after_event_id!r} not found in {events_path}."
                )

            ordered = sorted(
                events_by_id.values(),
                key=self._git_event_order_key,
            )
            stop_index = next(
                index
                for index, event in enumerate(ordered)
                if event.id == stop_after_event_id
            )
            bounded_ordered = ordered[: stop_index + 1]
            prd_policy = self._build_git_prd_replay_policy(bounded_ordered)
            self._git_prd_content_heads = dict(prd_policy.content_heads)
            self._git_prd_graph_heads = dict(prd_policy.graph_heads)

            max_lamport = 0
            for seq, event in enumerate(bounded_ordered, start=1):
                self._apply_write_only(
                    conn,
                    event,
                    seq=seq,
                    skip_projection=event.id in prd_policy.skip_projection,
                )
                if event.lamport is not None and event.lamport > max_lamport:
                    max_lamport = event.lamport
            self._apply_git_prd_title_overlays(conn, prd_policy.title_overlays)
            self._max_lamport = max_lamport
            if self._git_material_ledger_needs_bootstrap:
                self._git_bootstrap_material_fingerprints(conn, [])
            if source_signature != self._git_path_signature(events_path):
                raise TransactionAborted(
                    "git bounded replay integrity: events source changed while "
                    "the projection was being rebuilt"
                )
        finally:
            self._replaying = False

    # ------------------------------------------------------------------
    # Query methods
    # ------------------------------------------------------------------

    def get_task(self, task_id: str) -> Task | None:
        """Return the Task with the given ID, or None if not found."""
        conn = self._require_conn()
        row = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            return None
        return self._row_to_task(row, conn)

    def list_tasks(
        self,
        *,
        status: str | None = None,
        feature_id: str | None = None,
        task_type: str | None = None,
        prd_id: str | None = None,
    ) -> list[Task]:
        """Return tasks, optionally filtered by status, feature_id, task_type, prd_id.

        ``task_type`` (T015) pushes a ``task_type = ?`` clause to SQL so the
        ready queue / list surfaces can scope to feature / bugfix / refactor /
        modify work. Omitting it keeps the pre-T015 behaviour (all types).

        ``prd_id`` (T009) is the multi-PRD partition filter: ``None`` means all
        PRDs (the pre-T009 behaviour — byte-identical for existing callers),
        an explicit id adds ``prd_id = ?``.
        """
        conn = self._require_conn()
        clauses: list[str] = []
        params: list[str] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if feature_id is not None:
            clauses.append("feature_id = ?")
            params.append(feature_id)
        if task_type is not None:
            clauses.append("task_type = ?")
            params.append(task_type)
        if prd_id is not None:
            clauses.append("prd_id = ?")
            params.append(prd_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(f"SELECT * FROM tasks {where}", params).fetchall()
        return [self._row_to_task(row, conn) for row in rows]

    def get_bundle(self, bundle_id: str) -> ExecutionBundle | None:
        """Return one execution bundle with ordered membership, or None."""
        conn = self._require_conn()
        row = conn.execute(
            "SELECT * FROM execution_bundles WHERE id = ?", (bundle_id,)
        ).fetchone()
        if row is None:
            return None
        return self._row_to_bundle(row, conn)

    def list_bundles(
        self, *, prd_id: str | None = None, status: str | None = None
    ) -> list[ExecutionBundle]:
        """Return execution bundles in deterministic ID order."""
        conn = self._require_conn()
        clauses: list[str] = []
        params: list[str] = []
        if prd_id is not None:
            clauses.append("prd_id = ?")
            params.append(prd_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM execution_bundles {where}ORDER BY id", params
        ).fetchall()
        return [self._row_to_bundle(row, conn) for row in rows]

    def get_bundle_claim(self, bundle_id: str) -> BundleClaim | None:
        """Return the public coordinator claim for a bundle, if present."""
        conn = self._require_conn()
        row = conn.execute(
            "SELECT * FROM bundle_claims WHERE bundle_id = ? "
            "ORDER BY (status = 'active') DESC, created_at DESC, id DESC LIMIT 1",
            (bundle_id,),
        ).fetchone()
        return self._row_to_bundle_claim(row) if row is not None else None

    def list_bundle_claims(self, *, status: str | None = None) -> list[BundleClaim]:
        conn = self._require_conn()
        if status is None:
            rows = conn.execute("SELECT * FROM bundle_claims ORDER BY id").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM bundle_claims WHERE status = ? ORDER BY id", (status,)
            ).fetchall()
        return [self._row_to_bundle_claim(row) for row in rows]

    def list_bundle_reviews(
        self, bundle_id: str, *, disposition_event_id: str | None = None
    ) -> list[BundleReviewVerdict]:
        conn = self._require_conn()
        if disposition_event_id is None:
            rows = conn.execute(
                "SELECT * FROM bundle_review_verdicts WHERE bundle_id = ? "
                "ORDER BY disposition_event_id, review_round, angle, reviewed_by, id",
                (bundle_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM bundle_review_verdicts WHERE bundle_id = ? "
                "AND disposition_event_id = ? "
                "ORDER BY review_round, angle, reviewed_by, id",
                (bundle_id, disposition_event_id),
            ).fetchall()
        return [BundleReviewVerdict.model_validate(dict(row)) for row in rows]

    def get_claim(self, claim_id: str) -> Claim | None:
        """Return the Claim with the given ID, or None if not found."""
        conn = self._require_conn()
        row = conn.execute(
            "SELECT * FROM claims WHERE id = ?", (claim_id,)
        ).fetchone()
        if row is None:
            return None
        return self._row_to_claim(row)

    def next_claim_generation(self, task_id: str) -> int:
        """Return the advisory next per-task generation for claim construction."""
        conn = self._require_conn()
        row = conn.execute(
            "SELECT COALESCE(MAX(generation), 0) + 1 FROM claims WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        return int(row[0])

    def get_progress_attestation(
        self, semantic_digest: str
    ) -> ClaimProgressAttestation | None:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT * FROM claim_progress_attestations WHERE semantic_digest = ?",
            (semantic_digest,),
        ).fetchone()
        return None if row is None else self._row_to_progress_attestation(row)

    def get_pending_progress_attestation(
        self, claim_id: str, generation: int
    ) -> ClaimProgressAttestation | None:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT * FROM claim_progress_attestations "
            "WHERE claim_id = ? AND generation = ? "
            "AND consumed_by_event_id IS NULL "
            "AND invalidated_by_event_id IS NULL "
            "AND collision_detected = 0",
            (claim_id, generation),
        ).fetchone()
        return None if row is None else self._row_to_progress_attestation(row)

    def list_active_claims(self) -> list[Claim]:
        """Return all claims with status == 'active'."""
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT * FROM claims WHERE status = ?",
            (ClaimStatus.active,),
        ).fetchall()
        return [self._row_to_claim(row) for row in rows]

    def list_claims(self) -> list[Claim]:
        """Return ALL claims regardless of status, sorted by id ASC.

        Includes active, released, stale, and force_released claims.
        The id-based ordering is deterministic because claim IDs follow
        the same C-prefixed format (e.g. 'CFF1F8489') assigned at claim creation
        and never mutate.
        """
        conn = self._require_conn()
        rows = conn.execute(
            # ORDER BY id ASC: claim ids are 'C' plus eight random hex digits,
            # so this order is stable but is not creation order.
            "SELECT * FROM claims ORDER BY id ASC"
        ).fetchall()
        return [self._row_to_claim(row) for row in rows]

    def task_action_context(self, task_id: str) -> tuple[list[Claim], bool]:
        """Read only the selected task's custody, including expired active leases."""
        conn = self._require_conn()
        claims = [self._row_to_claim(row) for row in conn.execute(
            "SELECT * FROM claims WHERE task_id = ?", (task_id,),
        )]
        terminal = tuple(str(status) for status in TERMINAL_BUNDLE_STATUSES)
        placeholders = ",".join("?" for _ in terminal)
        bundle_owned = conn.execute(
            "SELECT 1 FROM execution_bundle_members AS members "
            "JOIN execution_bundles AS bundles ON bundles.id = members.bundle_id "
            f"WHERE members.task_id = ? AND bundles.status NOT IN ({placeholders}) LIMIT 1",
            (task_id, *terminal),
        ).fetchone() is not None
        return claims, bundle_owned

    def list_reviews(self) -> list[Review]:
        """Return all Review rows sorted by id ASC.

        Covers both prd.approved reviews (id = RV-E{n}) and task.applied
        reviews (id = RV-E{n}).  The id-based ordering is deterministic
        because review IDs are derived deterministically from event IDs
        inside their handlers.
        """
        conn = self._require_conn()
        rows = conn.execute(
            # ORDER BY id ASC: lexical order matches numeric only while the
            # zero-padded event/id suffix stays within its digit width.
            "SELECT id, target_kind, target_id, reviewed_by, decision, notes, "
            "rejection_category, rejection_reason_code, claim_id, "
            "review_attempt_id, supporting_evidence_digest, quality_findings, "
            "matched_process_predicate, counts_toward_accept_rate, created_at "
            "FROM reviews ORDER BY id ASC"
        ).fetchall()
        return [self._row_to_review(row) for row in rows]

    def list_task_review_decisions(
        self,
    ) -> list[tuple[str, str, str, str, str | None, str | None]]:
        """Return stable task review and persisted work-attempt attribution.

        Each item is ``(task_id, decision, created_at_iso, review_id,
        review_attempt_id, submitted_by)``. Historical rows without an exact
        attempt binding retain ``None`` and are handled by the metrics legacy
        fallback.

        Reads the raw reviews table rather than the Review model: the
        ``ReviewDecision`` enum covers the PRD/finish-gate vocabulary
        (approve/reject/needs_changes), whereas task.applied records the
        accepted/rejected acceptance outcomes the B49 accept-rate governor needs.
        """
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT r.target_id, r.decision, r.created_at, r.id, "
            "r.review_attempt_id, e.submitted_by FROM reviews AS r "
            "LEFT JOIN evidence AS e ON e.id = r.review_attempt_id "
            "WHERE r.target_kind = 'task' AND (r.decision = 'accepted' OR "
            "(r.decision = 'rejected' AND r.counts_toward_accept_rate = 1)) "
            "ORDER BY r.created_at DESC, r.id DESC"
        ).fetchall()
        return [(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows]

    def list_evidence(self) -> list[Evidence]:
        """Return all Evidence rows sorted by id ASC.

        The id-based ordering is deterministic because evidence IDs are
        assigned by callers before emitting evidence.submitted events and
        are stable across replay.
        """
        conn = self._require_conn()
        rows = conn.execute(
            # ORDER BY id ASC: lexical order matches numeric only while the
            # zero-padded event/id suffix stays within its digit width.
            "SELECT id, task_id, claim_id, commands_run, output_excerpt, "
            "files_changed, pr_url, commit_sha, screenshots, "
            "known_limitations, submitted_at, submitted_by, proofs, "
            "category, observed_files "
            "FROM evidence ORDER BY id ASC"
        ).fetchall()
        return [self._row_to_evidence(row) for row in rows]

    def list_requirements(
        self, *, prd_id: str | None = None, include_superseded: bool = False
    ) -> list[Requirement]:
        """Return Requirement rows sorted by id ASC.

        The id-based ordering is deterministic because requirement IDs are
        assigned at prd.parsed time and never mutate.

        T023 — by default this returns only the LIVE set (rows still current:
        ``revision_superseded IS NULL``). ``prd.revised`` is non-destructive — a
        superseded requirement keeps its row (stamped with the revision that
        retired it) so the lineage survives replay — but it is no longer part of
        the current requirement set, so it is filtered out by default. A
        single-parse PRD (the only shape a pre-T023 db ever had) has every row
        at ``revision_superseded IS NULL``, so this is byte-identical for those.

        ``include_superseded=True`` returns the FULL lineage (live + superseded)
        — used by ``serialize_state`` so the replay-equivalence oracle compares
        superseded-row lineage too. A superseded row carries a non-NULL
        ``revision_superseded`` on the returned model, so divergence in a
        retired row is observable in the snapshot.

        ``prd_id`` (T009) is the multi-PRD partition filter: ``None`` means all
        PRDs, an explicit id adds ``AND prd_id = ?``.
        """
        conn = self._require_conn()
        clauses: list[str] = []
        params: list[str] = []
        if not include_superseded:
            clauses.append("revision_superseded IS NULL")
        if prd_id is not None:
            clauses.append("prd_id = ?")
            params.append(prd_id)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        rows = conn.execute(
            "SELECT id, prd_section, text, source_paragraph, derived, "
            "revision_introduced, revision_superseded, prd_id "
            f"FROM requirements {where}ORDER BY id ASC",
            tuple(params),
        ).fetchall()
        return [self._row_to_requirement(row) for row in rows]

    def get_prd(self, prd_id: str | None = None) -> PRD | None:
        """Return a PRD, or None if not found.

        ``prd_id is None`` (the legacy no-arg call shape used by the 12 existing
        call sites) resolves the ``is_default = 1`` row — the single PRD on a
        single-PRD DB. ``ORDER BY id`` keeps the result deterministic if more
        than one default row ever existed (the ``ux_prds_default`` partial unique
        index makes that impossible per project, but the ORDER BY costs nothing
        and removes the ambiguity by construction).

        An explicit ``prd_id`` resolves ``WHERE id = ?`` — the partition lookup
        T008 adds for the multi-PRD phases.
        """
        conn = self._require_conn()
        if prd_id is None:
            row = conn.execute(
                "SELECT * FROM prds WHERE is_default = 1 ORDER BY id LIMIT 1"
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM prds WHERE id = ? LIMIT 1", (prd_id,)
            ).fetchone()
        if row is None:
            return None
        return self._row_to_prd(row, conn)

    def list_prds(self) -> list[PRD]:
        """Return every PRD ordered by ``id`` ASC (deterministic for replay)."""
        conn = self._require_conn()
        rows = conn.execute("SELECT * FROM prds ORDER BY id").fetchall()
        return [self._row_to_prd(row, conn) for row in rows]

    def default_prd_id(self) -> str | None:
        """Return the ``is_default = 1`` PRD's id, or None if no PRD exists."""
        conn = self._require_conn()
        row = conn.execute(
            "SELECT id FROM prds WHERE is_default = 1 ORDER BY id LIMIT 1"
        ).fetchone()
        return row[0] if row else None

    def get_prd_for_task(self, task: Task) -> PRD | None:
        """Return the PRD that OWNS ``task``, resolved via ``task.prd_id`` (T011).

        Reads ``task.prd_id`` directly (no ``Feature`` join) and resolves it with
        ``get_prd(prd_id)`` — a single-column partition lookup. When the task
        carries no ``prd_id`` it falls back to the default PRD via the plain
        ``get_prd()`` (``is_default = 1``) resolver. On a single-PRD DB every
        task's ``prd_id`` is the default id, so this returns the same PRD the
        legacy no-arg ``get_prd()`` did — behaviour is unchanged there.
        """
        if not task.prd_id:
            return self.get_prd()
        return self.get_prd(task.prd_id)

    def get_project(self) -> Project | None:
        """Return the Project record, or None if not initialised."""
        conn = self._require_conn()
        row = conn.execute("SELECT * FROM projects").fetchone()
        if row is None:
            return None
        return self._row_to_project(row)

    def get_schema_version(self) -> int:
        """Return the schema version stamped on this database.

        T007/B11: reads ``PRAGMA user_version`` — the per-DB schema version
        that ``initialize()`` stamps (and ``_check_schema_version`` migrates).
        For a healthy, initialized DB this equals
        :data:`anvil.state.schema.SCHEMA_VERSION`; exposing the on-disk
        value lets tooling detect a DB that has not yet been migrated.
        """
        conn = self._require_conn()
        row = conn.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row else 0

    def get_feature(self, feature_id: str) -> Feature | None:
        """Return the Feature with the given ID, or None if not found."""
        conn = self._require_conn()
        row = conn.execute(
            "SELECT id, prd_id, title, description, status, requirements, tasks "
            "FROM features WHERE id = ?",
            (feature_id,),
        ).fetchone()
        if row is None:
            return None
        return Feature(
            id=row[0],
            prd_id=row[1],
            title=row[2],
            description=row[3],
            status=row[4],
            requirements=json.loads(row[5] or "[]"),
            tasks=json.loads(row[6] or "[]"),
        )

    def list_features(self, *, prd_id: str | None = None) -> list[Feature]:
        """Return Feature rows ordered by ID — see Protocol docstring.

        ``prd_id`` (T009) is the multi-PRD partition filter: ``None`` means all
        PRDs (byte-identical to the pre-T009 call), an explicit id adds
        ``WHERE prd_id = ?``.
        """
        conn = self._require_conn()
        where = "WHERE prd_id = ? " if prd_id is not None else ""
        params: tuple[str, ...] = (prd_id,) if prd_id is not None else ()
        rows = conn.execute(
            "SELECT id, prd_id, title, description, status, requirements, tasks "
            f"FROM features {where}ORDER BY id",
            params,
        ).fetchall()
        return [
            Feature(
                id=r[0],
                prd_id=r[1],
                title=r[2],
                description=r[3],
                status=r[4],
                requirements=json.loads(r[5] or "[]"),
                tasks=json.loads(r[6] or "[]"),
            )
            for r in rows
        ]

    def list_conflict_groups(self) -> list[ConflictGroup]:
        """Return all persisted ConflictGroup rows ordered by ID (CL-4).

        Read-only. The ``conflict_groups`` table is populated by
        ``conflict_group.upserted`` events emitted during planning/inference.
        """
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT id, name, task_ids, reason FROM conflict_groups ORDER BY id"
        ).fetchall()
        return [
            ConflictGroup(
                id=r[0],
                name=r[1],
                task_ids=json.loads(r[2] or "[]"),
                reason=r[3],
            )
            for r in rows
        ]

    def list_events(
        self,
        *,
        target_id: str,
        target_kind: str | None = None,
        limit: int = 10,
    ) -> list[tuple[str, str]]:
        """Return recent events for target as (action, timestamp_iso) tuples, most-recent first."""
        conn = self._require_conn()
        if target_kind is not None:
            rows = conn.execute(
                "SELECT action, timestamp FROM events "
                "WHERE target_id = ? AND target_kind = ? "
                "ORDER BY timestamp DESC LIMIT ?",
                (target_id, target_kind, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT action, timestamp FROM events "
                "WHERE target_id = ? "
                "ORDER BY timestamp DESC LIMIT ?",
                (target_id, limit),
            ).fetchall()
        return [(r[0], r[1]) for r in rows]

    def latest_event_payload(
        self, target_id: str, action: str
    ) -> tuple[dict, str] | None:
        """Return the most recent *action* event's (payload, timestamp_iso)
        for ``target_id``, or None (retro-opps T012).

        ``list_events`` deliberately drops payloads, so the heartbeat-bus
        read-back (latest ``progress.noted`` phase per active claim) needs
        this one-row fetch. Ordered by rowid (insertion order) like
        ``first_event_id`` so it is scheme-agnostic. A malformed payload
        row returns None rather than raising — status surfaces are
        best-effort readers.
        """
        import json as _json

        conn = self._require_conn()
        row = conn.execute(
            "SELECT payload_json, timestamp FROM events "
            "WHERE target_id = ? AND action = ? "
            "ORDER BY rowid DESC LIMIT 1",
            (target_id, action),
        ).fetchone()
        if row is None:
            return None
        try:
            payload = _json.loads(row[0]) if isinstance(row[0], str) else row[0]
        except (ValueError, TypeError):
            return None
        if not isinstance(payload, dict):
            return None
        return payload, row[1]

    def first_event_id(self, target_id: str) -> str | None:
        """Return the id of the earliest-recorded event for ``target_id``.

        Ordered by ``rowid`` (insertion order) so it is robust across both the
        local (zero-padded ``E000001``) and git (hash-chained ``E-<hex>``)
        event-id schemes. Used to bind an ``AcceptanceProof`` to the event-log
        range it covers. Returns None if the target has no events.
        """
        conn = self._require_conn()
        row = conn.execute(
            "SELECT id FROM events WHERE target_id = ? ORDER BY rowid ASC LIMIT 1",
            (target_id,),
        ).fetchone()
        return row[0] if row else None

    def get_latest_evidence(self, task_id: str) -> Evidence | None:
        """Return the most recently submitted Evidence for task_id, or None."""
        conn = self._require_conn()
        row = self._latest_evidence_row(conn, task_id)
        if row is None:
            return None
        return self._row_to_evidence(row)

    @staticmethod
    def _latest_evidence_row(
        conn: sqlite3.Connection,
        task_id: str,
    ) -> sqlite3.Row | None:
        # Evidence IDs are caller-generated and timestamps can tie under a
        # frozen/coarse clock. The projected event rowid is the causal append
        # order, so it must dominate both fields when selecting the review
        # attempt. The claim generation is a deterministic fallback for old or
        # test-injected evidence rows with no corresponding projected event.
        return conn.execute(
            "SELECT e.id, e.task_id, e.claim_id, e.commands_run, "
            "e.output_excerpt, e.files_changed, e.pr_url, e.commit_sha, "
            "e.screenshots, e.known_limitations, e.submitted_at, "
            "e.submitted_by, e.proofs, e.category, e.observed_files "
            "FROM evidence AS e "
            "LEFT JOIN events AS ev ON ev.action = 'evidence.submitted' "
            "AND ev.target_id = e.task_id "
            "AND json_extract(ev.payload_json, '$.evidence_id') = e.id "
            "LEFT JOIN claims AS c ON c.id = e.claim_id "
            "WHERE e.task_id = ? "
            "ORDER BY (ev.rowid IS NULL) ASC, ev.rowid DESC, "
            "c.generation DESC, e.submitted_at DESC, e.id DESC LIMIT 1",
            (task_id,),
        ).fetchone()

    def derive_task_rejection_provenance(
        self,
        task_id: str,
        *,
        reason_code: RejectionReasonCode,
        quality_findings: list[RejectionQualityFinding],
    ) -> TaskRejectionProvenance:
        """Derive a rejection class from current persisted task/evidence state.

        Public adapters call this before constructing ``task.applied``. The
        append checker repeats the same derivation under the event-log lock, so
        a concurrent evidence/claim change cannot turn a stale classification
        into a committed fact.
        """
        return self._derive_task_rejection_provenance(
            self._require_conn(),
            task_id,
            reason_code=reason_code,
            quality_findings=quality_findings,
        )

    def _derive_task_rejection_provenance(
        self,
        conn: sqlite3.Connection,
        task_id: str,
        *,
        reason_code: RejectionReasonCode,
        quality_findings: list[RejectionQualityFinding],
    ) -> TaskRejectionProvenance:
        task_row = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if task_row is None:
            raise EventRejected("task.applied: rejection task not found")
        task = self._row_to_task(task_row, conn)

        evidence_row = self._latest_evidence_row(conn, task_id)
        if evidence_row is None:
            raise EventRejected(
                "task.applied: rejection requires a persisted review attempt"
            )
        evidence = self._row_to_evidence(evidence_row)
        claim_row = conn.execute(
            "SELECT * FROM claims WHERE id = ?", (evidence.claim_id,)
        ).fetchone()
        if claim_row is None:
            raise EventRejected(
                "task.applied: rejection review attempt has no persisted claim"
            )
        claim = self._row_to_claim(claim_row)
        if claim.task_id != task_id:
            raise EventRejected(
                "task.applied: rejection claim/task binding is inconsistent"
            )

        # Finding presence always wins: quality observations must never be
        # hidden behind an evidence/process assertion. Omission is ambiguous
        # and therefore also remains quality unless one exact persisted
        # eligibility predicate below proves a narrower category.
        category = RejectionCategory.quality
        matched_process_predicate: RejectionProcessPredicate | None = None
        if not quality_findings and reason_code is RejectionReasonCode.evidence_incomplete:
            from anvil.review.gates import evidence_complete

            gate_passed, _missing = evidence_complete(task, evidence)
            if not gate_passed:
                category = RejectionCategory.evidence_resubmission
        elif not quality_findings and reason_code in _PROCESS_REASON_PREDICATES:
            candidate = _PROCESS_REASON_PREDICATES[reason_code]
            bundle_review_pending = False
            if (
                candidate is RejectionProcessPredicate.bundle_member_claim
                and claim.bundle_claim_id is not None
            ):
                bundle_row = conn.execute(
                    "SELECT b.id, b.status, b.creation_event_id "
                    "FROM bundle_claims AS c "
                    "JOIN execution_bundles AS b ON b.id = c.bundle_id "
                    "WHERE c.id = ?",
                    (claim.bundle_claim_id,),
                ).fetchone()
                if bundle_row is not None:
                    review_passed = self._bundle_review_round_passes(
                        conn, bundle_row[0], bundle_row[2]
                    ) or self._legacy_bundle_review_round_passes(
                        conn, bundle_row[0], bundle_row[2]
                    )
                    bundle_review_pending = (
                        bundle_row[1] == BundleStatus.implemented_unreviewed.value
                        and not review_passed
                    )
            predicate_matches = {
                RejectionProcessPredicate.claim_status_stale: (
                    claim.status is ClaimStatus.stale
                ),
                RejectionProcessPredicate.claim_status_force_released: (
                    claim.status is ClaimStatus.force_released
                ),
                RejectionProcessPredicate.bundle_member_claim: (
                    bundle_review_pending
                ),
            }[candidate]
            if predicate_matches:
                category = RejectionCategory.process
                matched_process_predicate = candidate

        return TaskRejectionProvenance(
            category=category,
            reason_code=reason_code,
            claim_id=claim.id,
            review_attempt_id=evidence.id,
            supporting_evidence_digest=supporting_evidence_digest(evidence),
            quality_findings=quality_findings,
            matched_process_predicate=matched_process_predicate,
            counts_toward_accept_rate=(category is RejectionCategory.quality),
        )

    def acceptance_invalidation_binding(
        self, task_id: str, *, connection: sqlite3.Connection | None = None
    ) -> dict[str, Any]:
        """Read the complete exact accepted-attempt CAS identity."""
        return self._acceptance_invalidation_binding(
            connection if connection is not None else self._require_conn(), task_id
        )

    def _acceptance_invalidation_binding(
        self,
        conn: sqlite3.Connection,
        task_id: str,
    ) -> dict[str, Any]:
        task_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        accepted = conn.execute(
            "SELECT id, payload_json FROM events WHERE action = 'task.applied' "
            "AND target_id = ? AND json_extract(payload_json, '$.decision') = 'accepted' "
            "ORDER BY rowid DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        evidence_row = self._latest_evidence_row(conn, task_id)
        if task_row is None or accepted is None or evidence_row is None:
            raise EventRejected("acceptance_invalidation: exact accepted attempt unavailable")
        task = self._row_to_task(task_row, conn)
        evidence = self._row_to_evidence(evidence_row)
        accepted_payload = json.loads(accepted[1])
        if accepted_payload.get("review_attempt_id") != evidence.id:
            raise EventRejected(
                "acceptance_invalidation: latest evidence differs from accepted attempt"
            )
        claim_row = conn.execute(
            "SELECT * FROM claims WHERE id = ?", (evidence.claim_id,)
        ).fetchone()
        if claim_row is None:
            raise EventRejected("acceptance_invalidation: accepted claim unavailable")
        claim = self._row_to_claim(claim_row)
        latest_claim = conn.execute(
            "SELECT id FROM claims WHERE task_id = ? ORDER BY generation DESC, rowid DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if latest_claim is None or latest_claim[0] != claim.id:
            raise EventRejected("acceptance_invalidation: newer claim generation exists")
        evidence_event = conn.execute(
            "SELECT payload_json FROM events WHERE action = 'evidence.submitted' "
            "AND target_id = ? AND json_extract(payload_json, '$.evidence_id') = ? "
            "ORDER BY rowid DESC LIMIT 1",
            (task_id, evidence.id),
        ).fetchone()
        if evidence_event is None:
            raise EventRejected("acceptance_invalidation: accepted evidence event unavailable")
        project = conn.execute("SELECT id FROM projects LIMIT 1").fetchone()
        prd_row = (
            conn.execute("SELECT * FROM prds WHERE id = ? LIMIT 1", (task.prd_id,)).fetchone()
            if task.prd_id
            else conn.execute(
                "SELECT * FROM prds WHERE is_default = 1 ORDER BY id LIMIT 1"
            ).fetchone()
        )
        prd = self._row_to_prd(prd_row, conn) if prd_row is not None else None
        if project is None or prd is None:
            raise EventRejected("acceptance_invalidation: canonical project/PRD unavailable")
        material = {
            "project_id": project[0],
            "task": task.model_dump(mode="json"),
            "prd": prd.model_dump(mode="json"),
            "accepted_event_id": accepted[0],
            "accepted_payload": accepted_payload,
            "evidence": evidence.model_dump(mode="json"),
            "evidence_payload": json.loads(evidence_event[0]),
            "claim": claim.model_dump(mode="json"),
        }
        return {
            "accepted_event_id": accepted[0],
            "review_attempt_id": evidence.id,
            "claim_id": claim.id,
            "generation": claim.generation,
            "actor": claim.claimed_by,
            "session_id": claim.session_id,
            "supporting_evidence_digest": supporting_evidence_digest(evidence),
            "root_set": claim.root_set.model_dump(mode="json") if claim.root_set else None,
            "binding_digest": hashlib.sha256(canonical_json_bytes(material)).hexdigest(),
        }


    def _retained_invalidation(
        self,
        conn: sqlite3.Connection,
        task_id: str,
        reference: AcceptedAttemptInvalidation,
    ) -> sqlite3.Row | None:
        row: sqlite3.Row | None = conn.execute(
            "SELECT id, payload_json FROM events WHERE action = 'task.applied' "
            "AND target_id = ? "
            "AND json_extract(payload_json, '$.invalidation.accepted_event_id') = ? "
            "ORDER BY rowid DESC LIMIT 1",
            (task_id, reference.accepted_event_id),
        ).fetchone()
        return row


    def _check_invalidation_root_custody(
        self,
        registry: dict[str, Any],
        payload: TaskAppliedPayload,
    ) -> None:
        assert payload.invalidation is not None
        # An exact retained retry is harmless even after a new successful claim.
        if self._retained_invalidation(self._require_conn(), payload.task_id, payload.invalidation):
            return
        attempt = self.get_latest_evidence(payload.task_id)
        claim = self.get_claim(attempt.claim_id) if attempt is not None else None
        if claim is None or claim.root_set is None:
            return
        roots = claim.root_set
        reservation = registry["reservations"].get(roots.request_id)
        if reservation is None or (
            reservation.get("reservation_id") != roots.reservation_id
            or reservation.get("digest") != roots.request_digest
            or reservation.get("actor") != claim.claimed_by
            or reservation.get("claim_id") != claim.id
            or reservation.get("state_identity") != str(Path(self._db_path).parent.resolve())
            or reservation.get("state") != "released"
        ):
            raise EventRejected(
                "acceptance_invalidation: original owner root custody is not released"
            )


    def _check_acceptance_invalidation(
        self,
        conn: sqlite3.Connection,
        payload: TaskAppliedPayload,
        event: EventDraft | Event,
    ) -> None:
        reference = payload.invalidation
        assert reference is not None
        if event.target_kind != "task" or event.target_id != payload.task_id:
            raise EventRejected("acceptance_invalidation: event/task binding mismatch")
        if (
            event.actor != payload.reviewer
            or payload.reviewer != reference.evidence_gap_reviewed_by
        ):
            raise EventRejected("acceptance_invalidation: explicit independent reviewer required")
        retained = self._retained_invalidation(conn, payload.task_id, reference)
        if retained is not None:
            if json.loads(retained[1]) != payload.model_dump(mode="json", exclude_unset=True):
                raise EventRejected("acceptance_invalidation: conflicting invalidation decision")
            raise IdempotentNoOp("acceptance invalidation already retained")
        binding = self._acceptance_invalidation_binding(conn, payload.task_id)
        if (
            binding["accepted_event_id"] != reference.accepted_event_id
            or binding["binding_digest"] != reference.binding_digest
        ):
            raise EventRejected("acceptance_invalidation: exact accepted binding changed")
        row = conn.execute("SELECT status FROM tasks WHERE id = ?", (payload.task_id,)).fetchone()
        if row is None or row[0] != "done":
            raise EventRejected("acceptance_invalidation: task must be done")
        if conn.execute(
            "SELECT 1 FROM claims WHERE task_id = ? AND claimed_by = ?",
            (payload.task_id, payload.reviewer),
        ).fetchone():
            raise EventRejected(
                "acceptance_invalidation: reviewer must differ from evidence producer"
            )
        if conn.execute(
            "SELECT 1 FROM claims WHERE task_id = ? AND status = 'active'",
            (payload.task_id,),
        ).fetchone():
            raise EventRejected("acceptance_invalidation: active claim exists")
        # Refuse every active or completed transitive consumer; do not infer
        # independence or silently reset a successor. Declared safe disposition
        # is intentionally left to separately reviewed normal lifecycle work.
        tasks = self.list_tasks()
        consumers = {payload.task_id}
        while True:
            expanded = consumers | {
                task.id for task in tasks if consumers.intersection(task.dependencies)
            }
            if expanded == consumers:
                break
            consumers = expanded
        active_consumers = {
            row[0]
            for row in conn.execute("SELECT task_id FROM claims WHERE status = 'active'").fetchall()
            if row[0] in consumers and row[0] != payload.task_id
        }
        blocked = sorted(
            task.id
            for task in tasks
            if task.id != payload.task_id
            and task.id in consumers
            and (
                task.id in active_consumers
                or task.status.value
                not in {"proposed", "drafted", "reviewed", "ready", "blocked", "rejected"}
            )
        )
        if blocked:
            raise EventRejected(
                "acceptance_invalidation: dependent consumers require reviewed disposition: "
                + ", ".join(blocked)
            )


    def invalidate_task_acceptance(
        self,
        *,
        task_id: str,
        reviewer: str,
        reference: AcceptedAttemptInvalidation,
        timestamp: datetime.datetime,
    ) -> Event | None:
        retained = self._retained_invalidation(self._require_conn(), task_id, reference)
        if retained is not None:
            payload = json.loads(retained[1])
            if (
                payload.get("invalidation") != reference.model_dump(mode="json")
                or payload.get("reviewer") != reviewer
            ):
                raise EventRejected("acceptance_invalidation: conflicting invalidation decision")
        else:
            provenance = self.derive_task_rejection_provenance(
                task_id,
                reason_code=RejectionReasonCode.unspecified_quality,
                quality_findings=[],
            )
            payload = {
                "schema_version": 1,
                "task_id": task_id,
                "reviewer": reviewer,
                "decision": "rejected",
                "notes": reference.reason,
                "rejection": provenance.model_dump(mode="json"),
                "invalidation": reference.model_dump(mode="json"),
            }
        return self.append(
            EventDraft(
                timestamp=timestamp,
                actor=reviewer,
                action="task.applied",
                target_kind="task",
                target_id=task_id,
                payload_json=payload,
            )
        )
    # ------------------------------------------------------------------
    # Phase 8 — sync mapping query helpers
    # ------------------------------------------------------------------

    def get_sync_mapping(
        self,
        task_id: str,
        *,
        external_system: str | None = None,
    ) -> SyncMapping | None:
        """Return the SyncMapping for ``task_id``, or None if not mapped.

        If ``external_system`` is None, returns the first mapping by
        ``external_system`` ASC — kept for backward-compat single-provider
        callers. Multi-provider callers MUST pass ``external_system``
        explicitly to get a scoped lookup; otherwise which provider's
        mapping wins is ASC-sort-position-dependent and brittle.
        """
        conn = self._require_conn()
        base = (
            "SELECT task_id, external_system, external_id, external_url, "
            "last_synced_at, sync_state, conflict_resolution_strategy, "
            "provider_metadata_json, prd_id, entity_kind FROM sync_mappings "
            "WHERE task_id = ?"
        )
        if external_system is None:
            row = conn.execute(
                base + " ORDER BY external_system ASC LIMIT 1",
                (task_id,),
            ).fetchone()
        else:
            row = conn.execute(
                base + " AND external_system = ? LIMIT 1",
                (task_id, external_system),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_sync_mapping(row)

    def list_sync_mappings(
        self,
        external_system: str | None = None,
    ) -> list[SyncMapping]:
        """Return SyncMapping rows, optionally filtered by external_system.

        Sorted by (task_id, external_system) ASC for deterministic output —
        important for replay-equality tests and for any CLI rendering that
        relies on stable ordering across runs.
        """
        conn = self._require_conn()
        base = (
            "SELECT task_id, external_system, external_id, external_url, "
            "last_synced_at, sync_state, conflict_resolution_strategy, "
            "provider_metadata_json, prd_id, entity_kind FROM sync_mappings"
        )
        if external_system is None:
            rows = conn.execute(
                base + " ORDER BY task_id ASC, external_system ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                base + " WHERE external_system = ? "
                "ORDER BY task_id ASC, external_system ASC",
                (external_system,),
            ).fetchall()
        return [self._row_to_sync_mapping(r) for r in rows]

    def apply_sync_mapping(
        self,
        mapping: SyncMapping,
        *,
        actor: str = "system",
    ) -> Event:
        """Build a sync_mapping.upserted draft and dispatch via ``append()``.

        Convenience for callers that want to write a mapping without having to
        construct the EventDraft/payload boilerplate. ``append`` assigns the id
        from the log-authority counter.

        Serializes the mapping through the canonical
        :class:`SyncMappingUpsertedPayload` model EXPLICITLY — not via
        ``mapping.model_dump()`` — so a hypothetical extra field on
        ``SyncMapping`` that hasn't been added to the payload model fails
        fast at THIS call site with a ``ValidationError`` rather than
        surfacing as ``TransactionAborted`` inside the lock. (Wave 1 critic fix MF-2.)
        """
        # prd_id / entity_kind are exclude=True on SyncMapping, so they are NOT
        # in mapping.model_dump() — pass them explicitly. A task-kind mapping
        # whose prd_id was never stamped (None) writes the default partition, so
        # replay matches the v6->v7 migration backfill (every legacy mapping is
        # owned by the default PRD).
        payload = SyncMappingUpsertedPayload(
            task_id=mapping.task_id,
            external_system=str(mapping.external_system),
            external_id=mapping.external_id,
            external_url=mapping.external_url,
            last_synced_at=mapping.last_synced_at.isoformat(),
            sync_state=str(mapping.sync_state),
            conflict_resolution_strategy=str(mapping.conflict_resolution_strategy),
            provider_metadata=dict(mapping.provider_metadata),
            prd_id=mapping.prd_id if mapping.prd_id is not None else DEFAULT_PRD_ID,
            entity_kind=mapping.entity_kind,
        )
        draft = EventDraft(
            timestamp=self._clock.now(),
            actor=actor,
            action="sync_mapping.upserted",
            target_kind=mapping.entity_kind,
            target_id=(mapping.task_id or mapping.prd_id or DEFAULT_PRD_ID),
            payload_json=payload.model_dump(mode="json"),
        )
        result = self.append(draft)
        if result is None:  # pragma: no cover — idempotent no-op
            raise TransactionAborted(
                "apply_sync_mapping: append returned None (idempotent no-op); "
                "this is unexpected for sync_mapping.upserted."
            )
        return result

    # ------------------------------------------------------------------
    # Internal helpers — DDL & version
    # ------------------------------------------------------------------

    def _apply_ddl(self) -> None:
        """Execute the DDL script statement-by-statement.

        Crucially this does NOT stamp ``PRAGMA user_version`` (BUG 002): the
        stamp is deferred to ``_check_schema_version``, which sets it ONLY
        after the migration ladder has actually run to completion. Stamping
        here — before the ladder — is what let a torn v6→v7 migration leave the
        DB permanently at user_version=7 while the schema was still partial:
        the next open would early-return on ``on_disk == SCHEMA_VERSION`` and
        never retry the ladder.
        """
        conn = self._require_conn()
        # Split on semicolons; filter blanks and PRAGMA user_version (stamped by
        # _check_schema_version, never here).
        statements = [s.strip() for s in DDL.split(";") if s.strip()]
        non_version = [s for s in statements if "user_version" not in s.lower()]
        conn.execute("BEGIN")
        try:
            for stmt in non_version:
                if not stmt:
                    continue
                try:
                    conn.execute(stmt)
                except sqlite3.OperationalError as e:
                    # A new index that references a column the pending migration
                    # has not added yet (e.g. v7's idx_*_prd / ux_prds_default on
                    # the prd_id / is_default columns) fails against a pre-existing
                    # older-shaped table. The DDL runs BEFORE _check_schema_version,
                    # so on an UPGRADING DB swallow exactly that "no such column"
                    # case for CREATE INDEX statements — the matching migration step
                    # re-creates the index (IF NOT EXISTS) right after it ALTERs the
                    # column in. A fresh/current DB must NOT swallow it (its CREATE
                    # TABLE already has the column, so a miss is a real bug).
                    msg = str(e).lower()
                    # Strip leading SQL line-comments / blank lines so the keyword
                    # check sees the actual statement (DDL statements can carry a
                    # ``-- ...`` comment line before the verb).
                    body = "\n".join(
                        line
                        for line in stmt.splitlines()
                        if line.strip() and not line.strip().startswith("--")
                    ).lower()
                    is_index = body.startswith("create index") or body.startswith(
                        "create unique index"
                    )
                    # Swallow ONLY the legitimate pre-migration case: a CREATE INDEX
                    # on a v7 column (prd_id / is_default) that an older-shaped table
                    # has not been ALTERed to yet — the ladder re-creates the index
                    # IF NOT EXISTS right after. A typo'd / unknown column name still
                    # propagates on every DB, incl. fresh/current (review FIX 4).
                    after = msg.partition("no such column:")[2].strip().split()
                    missing_col = after[0] if after else ""
                    if is_index and missing_col in (
                        "prd_id",
                        "is_default",
                        "disposition_event_id",
                        "generation",
                    ):
                        continue
                    raise
            # Git event ids alone cannot prove that an existing line retained
            # its immutable parent/clock/payload material.  Keep the digest in
            # projection state so reopen and long-lived writers can detect a
            # same-id rewrite before accepting any further mutation.  This is
            # projection-only metadata, not a domain-schema revision.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS git_event_material (
                    event_id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS git_event_material_state (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    initialized INTEGER NOT NULL CHECK (initialized = 1)
                )
                """
            )
            conn.execute("COMMIT")
            self._git_material_ledger_needs_bootstrap = conn.execute(
                "SELECT 1 FROM git_event_material_state WHERE singleton = 1"
            ).fetchone() is None
        except BaseException:
            # A non-swallowed DDL failure leaves the BEGIN open; roll it back so the
            # connection isn't left mid-transaction before propagating (review FIX 5).
            self._safe_rollback(conn)
            raise
        # NOTE: user_version is intentionally NOT stamped here — see the
        # docstring. _check_schema_version stamps it after a successful ladder.

    def _check_schema_version(self, *, pre_ddl_version: int | None = None) -> None:
        """Raise SchemaMismatch if on-disk version is incompatible with SCHEMA_VERSION.

        Auto-upgrade follows the ordered, idempotent ``_MIGRATIONS`` chain
        through the current schema (v19). ``v0`` and ``v1`` are normalized to
        the v2 baseline by current DDL before the explicit ladder runs. The
        early historical transitions remain noteworthy because they repair
        pre-existing tables that ``CREATE TABLE IF NOT EXISTS`` cannot alter:

        - ``v0 / v1 → v5``: ``sync_mappings`` never existed pre-v2, so the
          IF NOT EXISTS DDL created the current-shaped table from scratch;
          only the v4 ``events.seq`` and v5 ``tasks.task_type`` columns must
          be retrofitted onto the pre-existing tables.
        - ``v2 → v5``: NOT purely additive. The v2 db has a real
          ``sync_mappings`` table that ``CREATE TABLE IF NOT EXISTS``
          cannot retroactively modify — we must explicitly ALTER it to
          add ``external_url``, ``provider_metadata_json``, and the v3
          UNIQUE(external_system, external_id) index. Pre-fix this branch
          was a no-op stamp; queries against the new columns raised
          ``OperationalError`` until the v3 ALTERs landed. The v4
          ``events.seq`` and v5 ``tasks.task_type`` ALTERs ride along.
        - ``v3 → v5``: retrofit the nullable ``events.seq`` (v4) and
          ``tasks.task_type`` (v5) columns. The legacy table's strict
          events id CHECK (``E[0-9]*``) is deliberately left in place: SQLite
          cannot ALTER a CHECK, local mode never writes a hash id, and the
          git-mode entry path (``migrate-events`` → projection rebuild)
          recreates the table from the current DDL with the widened CHECK.
        - ``v4 → v5``: purely additive — ``tasks`` gains
          ``task_type TEXT NOT NULL DEFAULT 'feature'``. The DEFAULT
          backfills every existing row to ``'feature'`` (the pre-v5
          meaning), so no data migration is required.

        ``pre_ddl_version`` carries the user_version that was on disk
        BEFORE ``_apply_ddl`` re-stamped it. Required for every upgrade
        path: without it we'd always observe the post-DDL stamp (always
        equal to SCHEMA_VERSION) and the migration branches would never
        fire.

        Every later step, v5→v6 through v18→v19, is represented by one
        contiguous tuple in ``_MIGRATIONS``. Any gap between the on-disk version
        and ``SCHEMA_VERSION`` fails closed. See docs/migrations.md.
        """
        conn = self._require_conn()
        # Use the pre-DDL version when provided (initialize path); fall back
        # to whatever PRAGMA reports now (early-return path where DDL did
        # not run between captures).
        if pre_ddl_version is not None:
            on_disk = pre_ddl_version
        else:
            row = conn.execute("PRAGMA user_version").fetchone()
            on_disk = row[0] if row else 0
        if on_disk == SCHEMA_VERSION:
            return
        # De-literalized migration ladder (was a chain of literal per-version
        # branches gated on the SCHEMA_VERSION constant). ``_MIGRATIONS`` is
        # an ordered list of ``(from_version, migrate_fn)`` steps; each ``fn``
        # applies exactly the additive delta that takes the DB from
        # ``from_version`` to ``from_version + 1`` and is idempotent
        # (duplicate-column tolerant) so a crash mid-migrate re-runs cleanly.
        # We apply every step whose ``from_version >= on_disk`` in order, then
        # stamp ``user_version``. Adding the next schema step is ONE new tuple;
        # no literal version comparison elsewhere needs updating.
        #
        # An older DB that is already past a given step (e.g. a v3 DB whose DDL
        # already grew current-shaped tables) still runs that step's helpers:
        # they no-op via duplicate-column tolerance / IF NOT EXISTS, so running
        # the full ordered ladder from ``on_disk`` is always safe.
        if on_disk > SCHEMA_VERSION or on_disk < 0:
            raise SchemaMismatch(
                actual=on_disk,
                expected=SCHEMA_VERSION,
                direction="newer" if on_disk > SCHEMA_VERSION else "older",
            )
        applied = False
        for from_version, migrate_fn in self._MIGRATIONS:
            if on_disk <= from_version < SCHEMA_VERSION:
                migrate_fn(self, conn)
                applied = True
        if not applied:
            # No ladder step covers this on_disk version (e.g. a gap between a
            # known floor and SCHEMA_VERSION) — fail loudly rather than stamp a
            # version we did not actually migrate to.
            raise SchemaMismatch(
                actual=on_disk,
                expected=SCHEMA_VERSION,
                direction="older",
            )
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    # ------------------------------------------------------------------
    # Migration ladder steps. Each ``_m_to_vN`` applies the additive delta
    # from vN-1 to vN. All are idempotent (duplicate-column tolerant /
    # IF NOT EXISTS) so re-running after a crash is a no-op.
    # ------------------------------------------------------------------

    def _m_to_v3(self, conn: sqlite3.Connection) -> None:
        """v2 → v3: the three sync_mappings additions the IF NOT EXISTS DDL
        cannot retroactively apply to a real (pre-existing) v2 table.

        On a v0/v1 DB (no pre-existing sync_mappings — DDL created the current
        shape) these ALTERs hit duplicate-column tolerance and no-op.
        """
        try:
            conn.execute("ALTER TABLE sync_mappings ADD COLUMN external_url TEXT")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise
        try:
            conn.execute(
                "ALTER TABLE sync_mappings ADD COLUMN provider_metadata_json TEXT"
            )
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise
        # SQLite cannot add a table-level UNIQUE via ALTER; a UNIQUE INDEX has
        # the same enforcement. IF NOT EXISTS makes it replay-safe.
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "idx_sync_mappings_external_unique "
            "ON sync_mappings (external_system, external_id)"
        )

    def _m_to_v4(self, conn: sqlite3.Connection) -> None:
        """v3 → v4: retrofit the nullable ``events.seq`` column."""
        self._ensure_events_seq_column(conn)

    def _m_to_v5(self, conn: sqlite3.Connection) -> None:
        """v4 → v5: retrofit ``tasks.task_type`` (DEFAULT 'feature')."""
        self._ensure_task_type_column(conn)

    def _m_to_v6(self, conn: sqlite3.Connection) -> None:
        """v5 → v6: retrofit ``evidence.proofs`` (DEFAULT '[]')."""
        self._ensure_evidence_proofs_column(conn)

    def _m_to_v7(self, conn: sqlite3.Connection) -> None:
        """v6 → v7: v0.3 multi-PRD persistence foundation.

        Steps, all idempotent / crash-safe:
        1. Rebuild ``prds`` (SQLite cannot ALTER a PRIMARY KEY; atomicity comes
           from the outer transaction — see "Atomicity (BUG 002)" below):
           CREATE ``prds_new`` with the single-column ``id`` PK + the new
           identity/release columns, INSERT-SELECT the existing single row as
           ``id='default'`` / ``is_default=1`` / ``created_at`` =
           COALESCE(last_reviewed_at, project.created_at), DROP old, RENAME.
           Guarded so a re-run after a torn rebuild (prds already migrated)
           is a no-op.
        2. ALTER requirements/features/tasks ADD COLUMN ``prd_id`` TEXT NOT NULL
           DEFAULT 'default' — the DEFAULT backfills every existing row in one
           statement. requirements also gains nullable revision lineage columns.
        3. ALTER sync_mappings ADD ``prd_id`` + ``entity_kind``; backfill
           ``prd_id`` by joining mapping.task_id -> task.prd_id (== 'default').
        4. CREATE the new indexes + ux_prds_default IF NOT EXISTS.

        The 'default' literal MUST equal ``DEFAULT_PRD_ID`` (models.py) or
        replay forks: a pre-v7 log replays into the same partition this
        migration mints.

        Atomicity (BUG 002): the connection runs in autocommit
        (``isolation_level=None``), so every statement would otherwise commit
        individually — a crash part-way (disk full, lock, SIGKILL) would leave
        a partial-v7 schema on disk. We wrap the ENTIRE body in one explicit
        ``BEGIN IMMEDIATE … COMMIT`` (ROLLBACK on any exception). SQLite DDL is
        transactional, so a torn migration rolls back every change atomically
        and ``user_version`` stays at the pre-migrate value (6) for a clean
        retry on the next open. The body remains idempotent (duplicate-column
        tolerant / IF NOT EXISTS) so a completed-then-rerun ladder no-ops.
        """
        conn.execute("BEGIN IMMEDIATE")
        try:
            self._m_to_v7_body(conn)
        except BaseException:
            # BaseException, not Exception: a SIGKILL surfaces as
            # KeyboardInterrupt; we still want the in-flight transaction rolled
            # back so nothing partial lands on disk. Use _safe_rollback so a
            # ROLLBACK against an already-auto-aborted transaction (SQLITE_FULL/
            # IOERR) does not mask the original migration failure (review FIX 2).
            self._safe_rollback(conn)
            raise
        conn.execute("COMMIT")

    def _m_to_v7_body(self, conn: sqlite3.Connection) -> None:
        """The v6→v7 migration statements, run inside the explicit transaction
        opened by ``_m_to_v7``. Kept idempotent / crash-safe."""
        # ---- 1. Rebuild prds (PK change requires table rebuild) ----
        # Detect whether the rebuild already ran (idempotency after a crash).
        prds_cols = {
            r[1] for r in conn.execute("PRAGMA table_info(prds)").fetchall()
        }
        if "is_default" not in prds_cols:
            # project.created_at is the fallback timestamp for the default PRD.
            proj_row = conn.execute(
                "SELECT created_at FROM projects"
            ).fetchone()
            project_created_at = proj_row[0] if proj_row else None
            # Crash-safety: a previous migration that died AFTER
            # ``CREATE TABLE prds_new`` but BEFORE the ``DROP TABLE prds`` /
            # ``RENAME`` leaves a stray ``prds_new`` behind while ``prds``
            # still lacks ``is_default`` — so the guard above does not catch
            # it and the CREATE below would raise "table prds_new already
            # exists". Drop any stale ``prds_new`` first so a re-run after a
            # torn rebuild heals cleanly instead of crashing. (With the
            # outer transaction a torn run rolls back fully, but the guard is
            # retained as defence in depth.)
            conn.execute("DROP TABLE IF EXISTS prds_new")
            conn.execute(
                """
                CREATE TABLE prds_new (
                    id                  TEXT PRIMARY KEY DEFAULT 'default',
                    project_id          TEXT NOT NULL DEFAULT '',
                    title               TEXT NOT NULL DEFAULT '',
                    status              TEXT NOT NULL DEFAULT 'draft',
                    summary             TEXT NOT NULL DEFAULT '',
                    goals               TEXT NOT NULL DEFAULT '[]',
                    non_goals           TEXT NOT NULL DEFAULT '[]',
                    requirements        TEXT NOT NULL DEFAULT '[]',
                    acceptance_criteria TEXT NOT NULL DEFAULT '[]',
                    risks               TEXT NOT NULL DEFAULT '[]',
                    open_questions      TEXT NOT NULL DEFAULT '[]',
                    last_reviewed_at    TEXT,
                    last_reviewed_by    TEXT,
                    target_version      TEXT,
                    target_tag          TEXT,
                    is_default          INTEGER NOT NULL DEFAULT 0,
                    created_at          TEXT,
                    updated_at          TEXT
                )
                """
            )
            # Carry the single existing PRD row forward as the default PRD.
            conn.execute(
                """
                INSERT INTO prds_new (
                    id, project_id, title, status, summary, goals, non_goals,
                    requirements, acceptance_criteria, risks, open_questions,
                    last_reviewed_at, last_reviewed_by, target_version,
                    target_tag, is_default, created_at, updated_at
                )
                SELECT
                    'default', project_id, '', status, summary, goals,
                    non_goals, requirements, acceptance_criteria, risks,
                    open_questions, last_reviewed_at, last_reviewed_by,
                    NULL, NULL, 1,
                    COALESCE(last_reviewed_at, ?),
                    COALESCE(last_reviewed_at, ?)
                FROM prds
                """,
                (project_created_at, project_created_at),
            )
            conn.execute("DROP TABLE prds")
            conn.execute("ALTER TABLE prds_new RENAME TO prds")

        # NOTE: the per-PRD ``revision`` column is NOT added here — it is a v8
        # change (``_m_to_v8``). v7 already shipped without it, so a DB stamped
        # at v7 must grow it via the v8 ladder step, not a retroactive edit to
        # the v7 shape.

        # ---- 2. Additive prd_id + revision lineage on entity tables ----
        for table in ("requirements", "features", "tasks"):
            try:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN "
                    "prd_id TEXT NOT NULL DEFAULT 'default'"
                )
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise
        for col in ("revision_introduced", "revision_superseded"):
            try:
                conn.execute(
                    f"ALTER TABLE requirements ADD COLUMN {col} INTEGER"
                )
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise

        # ---- 3. sync_mappings partition columns ----
        try:
            conn.execute("ALTER TABLE sync_mappings ADD COLUMN prd_id TEXT")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise
        try:
            conn.execute(
                "ALTER TABLE sync_mappings ADD COLUMN "
                "entity_kind TEXT NOT NULL DEFAULT 'task'"
            )
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise
        # Backfill prd_id from the owning task (every task is 'default' now).
        conn.execute(
            "UPDATE sync_mappings SET prd_id = ("
            "  SELECT t.prd_id FROM tasks t WHERE t.id = sync_mappings.task_id"
            ") WHERE prd_id IS NULL"
        )

        # ---- 4. New indexes + partial unique default index ----
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_requirements_prd "
            "ON requirements (prd_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_features_prd ON features (prd_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_prd_status "
            "ON tasks (prd_id, status)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_prds_default "
            "ON prds (project_id) WHERE is_default = 1"
        )

    def _m_to_v8(self, conn: sqlite3.Connection) -> None:
        """v7 → v8: per-PRD ``revision`` counter on ``prds`` (T023).

        Purely additive: ALTER ADD COLUMN ``revision INTEGER NOT NULL
        DEFAULT 1`` backfills every existing PRD row to revision 1 (the correct
        pre-revision meaning). Duplicate-column tolerant so a re-run after a
        crash (or a fresh v6→v8 DB whose v7 rebuild already grew the column from
        the current DDL) no-ops.

        This is a SEPARATE step from ``_m_to_v7`` on purpose: v7 shipped without
        ``revision`` (PR #80), so a DB already stamped at v7 early-returns on
        ``on_disk == SCHEMA_VERSION`` and never re-enters the v7 body. Bumping
        SCHEMA_VERSION to 8 and adding this step is what re-arms the ladder for
        those DBs.
        """
        try:
            conn.execute(
                "ALTER TABLE prds ADD COLUMN revision INTEGER NOT NULL DEFAULT 1"
            )
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise

    def _m_to_v9(self, conn: sqlite3.Connection) -> None:
        """v8 → v9: evidence contracts (issue #153 / evidence-contracts PRD).

        Purely additive, duplicate-column tolerant like every ladder step:

        - ``tasks.claims TEXT NOT NULL DEFAULT '[]'`` — the task's named
          TaskClaims; ``'[]'`` backfills every existing row to "no claims",
          the correct pre-feature meaning.
        - ``evidence.category TEXT NOT NULL DEFAULT 'completion'`` — the
          evidence role; ``'completion'`` backfills the historical meaning
          (all pre-feature evidence was completion evidence).
        """
        for ddl in (
            "ALTER TABLE tasks ADD COLUMN claims TEXT NOT NULL DEFAULT '[]'",
            "ALTER TABLE evidence ADD COLUMN "
            "category TEXT NOT NULL DEFAULT 'completion'",
        ):
            try:
                conn.execute(ddl)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise

    # Ordered migration ladder: (from_version, bound-method). Applied while
    # ``on_disk <= from_version < SCHEMA_VERSION``. Append one tuple per future
    # schema bump; never edit a literal version comparison again.
    def _m_to_v10(self, conn: sqlite3.Connection) -> None:
        """v9 -> v10: distinct-actor fail-fast (retro corpus, concurrency theme).

        Purely additive, duplicate-column tolerant like every ladder step:

        - ``claims.session_id TEXT`` (nullable) — the claiming loop's session
          discriminator, recorded independently of the actor string. NULL
          backfills every existing row to "session unknown", the correct
          pre-feature meaning (the fail-fast skips NULL-session claims).
        """
        try:
            conn.execute("ALTER TABLE claims ADD COLUMN session_id TEXT")
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise

    def _m_to_v11(self, conn: sqlite3.Connection) -> None:
        """v10 -> v11: first-class execution bundle persistence.

        The current DDL runs before the migration ladder, so these statements
        are intentionally idempotent. Keeping the ladder step is load-bearing:
        it is what permits a genuine v10 database to be stamped v11 only after
        every bundle table and index exists.
        """
        statements = (
            """CREATE TABLE IF NOT EXISTS execution_bundles (
                id TEXT PRIMARY KEY,
                creation_event_id TEXT NOT NULL UNIQUE,
                prd_id TEXT NOT NULL REFERENCES prds(id) ON DELETE RESTRICT,
                coordinator TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'planned',
                review_disposition_event_id TEXT,
                superseded_by TEXT REFERENCES execution_bundles(id) ON DELETE RESTRICT,
                last_result_at TEXT,
                branch TEXT,
                worktree_path TEXT,
                review_policy TEXT NOT NULL DEFAULT '{}',
                throughput_budget TEXT NOT NULL DEFAULT '{}',
                delegated_agents TEXT NOT NULL DEFAULT '[]',
                checkpoint TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )""",
            "CREATE INDEX IF NOT EXISTS idx_execution_bundles_status "
            "ON execution_bundles (status)",
            "CREATE INDEX IF NOT EXISTS idx_execution_bundles_prd_status "
            "ON execution_bundles (prd_id, status)",
            """CREATE TABLE IF NOT EXISTS execution_bundle_members (
                bundle_id TEXT NOT NULL REFERENCES execution_bundles(id) ON DELETE RESTRICT,
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
                position INTEGER NOT NULL CHECK (position >= 0),
                PRIMARY KEY (bundle_id, task_id),
                UNIQUE (bundle_id, position)
            )""",
            "CREATE INDEX IF NOT EXISTS idx_execution_bundle_members_task "
            "ON execution_bundle_members (task_id)",
            """CREATE TABLE IF NOT EXISTS bundle_review_verdicts (
                id TEXT PRIMARY KEY,
                bundle_id TEXT NOT NULL
                    REFERENCES execution_bundles(id) ON DELETE RESTRICT,
                creation_event_id TEXT NOT NULL,
                disposition_event_id TEXT NOT NULL,
                review_round INTEGER NOT NULL CHECK (review_round >= 1),
                angle TEXT NOT NULL,
                reviewed_by TEXT NOT NULL,
                decision TEXT NOT NULL,
                notes TEXT,
                created_at TEXT NOT NULL,
                UNIQUE (bundle_id, creation_event_id, disposition_event_id,
                        review_round, angle, reviewed_by)
            )""",
            "CREATE INDEX IF NOT EXISTS idx_bundle_review_verdicts_round "
            "ON bundle_review_verdicts "
            "(bundle_id, creation_event_id, disposition_event_id, review_round)",
            """CREATE TABLE IF NOT EXISTS claim_replay_lineages (
                claim_id TEXT PRIMARY KEY REFERENCES claims(id) ON DELETE RESTRICT,
                creation_fingerprint TEXT NOT NULL,
                collision_detected INTEGER NOT NULL DEFAULT 0
                    CHECK (collision_detected IN (0, 1))
            )""",
        )
        for ddl in statements:
            conn.execute(ddl)

        # Genuine v10 projections already contain claims. Seed their immutable
        # creation fingerprint from the earliest stored creation event before
        # forward catch-up can encounter a divergent duplicate. If historical
        # event data is unavailable or malformed, use an explicit unknown
        # sentinel: any future claim.created payload will differ and therefore
        # fail closed by marking the lineage collided.
        claim_rows = conn.execute("SELECT id FROM claims ORDER BY id").fetchall()
        for claim_row in claim_rows:
            claim_id = claim_row[0]
            event_row = conn.execute(
                "SELECT payload_json FROM events "
                "WHERE action = 'claim.created' AND target_kind = 'claim' "
                "AND target_id = ? ORDER BY rowid LIMIT 1",
                (claim_id,),
            ).fetchone()
            fingerprint = f"legacy-unknown:{claim_id}"
            if event_row is not None:
                try:
                    creation_payload = ClaimCreatedPayload.model_validate(
                        json.loads(event_row[0])
                    )
                    fingerprint = self._claim_creation_fingerprint(creation_payload)
                except (json.JSONDecodeError, TypeError, ValueError):
                    pass
            conn.execute(
                "INSERT OR IGNORE INTO claim_replay_lineages "
                "(claim_id, creation_fingerprint) VALUES (?, ?)",
                (claim_id, fingerprint),
            )

    def _m_to_v12(self, conn: sqlite3.Connection) -> None:
        """v11 -> v12: coordinator bundle claims and member authorizations."""
        conn.execute(
            """CREATE TABLE IF NOT EXISTS bundle_claims (
                id TEXT PRIMARY KEY,
                bundle_id TEXT NOT NULL
                    REFERENCES execution_bundles(id) ON DELETE RESTRICT,
                claimed_by TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                branch TEXT,
                worktree_path TEXT,
                session_id TEXT,
                expected_files TEXT NOT NULL DEFAULT '[]',
                member_claim_ids TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                lease_expires_at TEXT NOT NULL,
                last_heartbeat_at TEXT NOT NULL,
                released_at TEXT,
                release_reason TEXT
            )"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_bundle_claims_status "
            "ON bundle_claims (status)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_bundle_claims_active_bundle "
            "ON bundle_claims (bundle_id) WHERE status = 'active'"
        )
        try:
            conn.execute(
                "ALTER TABLE claims ADD COLUMN bundle_claim_id TEXT "
                "REFERENCES bundle_claims(id) ON DELETE RESTRICT"
            )
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise

    def _m_to_v13(self, conn: sqlite3.Connection) -> None:
        """v12 -> v13: bind reviews to one implemented disposition event."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            self._m_to_v13_body(conn)
        except BaseException:
            self._safe_rollback(conn)
            raise
        conn.execute("COMMIT")

    def _m_to_v13_body(self, conn: sqlite3.Connection) -> None:
        """Run the v13 table rebuild atomically and recover an old torn rename."""
        bundle_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(execution_bundles)")
        }
        if "review_disposition_event_id" not in bundle_columns:
            conn.execute(
                "ALTER TABLE execution_bundles "
                "ADD COLUMN review_disposition_event_id TEXT"
            )

        backup_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'bundle_review_verdicts_v12'"
        ).fetchone() is not None
        review_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(bundle_review_verdicts)")
        }
        if review_columns and "disposition_event_id" not in review_columns:
            conn.execute("ALTER TABLE bundle_review_verdicts RENAME TO bundle_review_verdicts_v12")
            backup_exists = True
            review_columns = set()
        if not review_columns:
            conn.execute(
                """CREATE TABLE bundle_review_verdicts (
                    id TEXT PRIMARY KEY,
                    bundle_id TEXT NOT NULL
                        REFERENCES execution_bundles(id) ON DELETE RESTRICT,
                    creation_event_id TEXT NOT NULL,
                    disposition_event_id TEXT NOT NULL,
                    review_round INTEGER NOT NULL CHECK (review_round >= 1),
                    angle TEXT NOT NULL,
                    reviewed_by TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    notes TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE (bundle_id, creation_event_id, disposition_event_id,
                            review_round, angle, reviewed_by)
                )"""
            )
        if backup_exists:
            conn.execute(
                "INSERT OR IGNORE INTO bundle_review_verdicts "
                "(id, bundle_id, creation_event_id, disposition_event_id, "
                "review_round, angle, reviewed_by, decision, notes, created_at) "
                "SELECT id, bundle_id, creation_event_id, 'legacy-unbound', "
                "review_round, angle, reviewed_by, decision, notes, created_at "
                "FROM bundle_review_verdicts_v12"
            )
            conn.execute("DROP TABLE bundle_review_verdicts_v12")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_bundle_review_verdicts_round "
            "ON bundle_review_verdicts "
            "(bundle_id, creation_event_id, disposition_event_id, review_round)"
        )

        latest_by_bundle: dict[str, str] = {}
        rows = conn.execute(
            "SELECT id, target_id, payload_json FROM events "
            "WHERE action = 'bundle.status_changed' AND target_kind = 'bundle' "
            "ORDER BY rowid"
        ).fetchall()
        for event_id, bundle_id, payload_json in rows:
            try:
                payload = json.loads(payload_json)
            except (json.JSONDecodeError, TypeError):
                continue
            if payload.get("to") == BundleStatus.implemented_unreviewed.value:
                latest_by_bundle[bundle_id] = event_id
        for bundle_id, event_id in latest_by_bundle.items():
            conn.execute(
                "UPDATE execution_bundles SET review_disposition_event_id = ? "
                "WHERE id = ?",
                (event_id, bundle_id),
            )

    def _m_to_v14(self, conn: sqlite3.Connection) -> None:
        """v13 -> v14: named, history-preserving bundle supersession."""
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(execution_bundles)")
        }
        if "superseded_by" not in columns:
            conn.execute(
                "ALTER TABLE execution_bundles ADD COLUMN superseded_by TEXT "
                "REFERENCES execution_bundles(id) ON DELETE RESTRICT"
            )

    def _m_to_v15(self, conn: sqlite3.Connection) -> None:
        """v14 -> v15: authoritative applied lifecycle-result timestamp."""
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(execution_bundles)")
        }
        if "last_result_at" not in columns:
            conn.execute("ALTER TABLE execution_bundles ADD COLUMN last_result_at TEXT")
        # v14 did not retain the exact result transition separately. Use the
        # projection's own last-applied mutation time as a conservative
        # baseline; never inspect raw event payloads, which may include replay
        # no-ops. New v15 transitions record the exact result time.
        conn.execute(
            "UPDATE execution_bundles SET last_result_at = updated_at "
            "WHERE last_result_at IS NULL AND status IN "
            "('reviewed_unintegrated', 'integrated', 'merged', 'completed')"
        )

    def _m_to_v16(self, conn: sqlite3.Connection) -> None:
        """v15 -> v16: persist typed PRD assumptions as canonical JSON."""
        columns = {row[1] for row in conn.execute("PRAGMA table_info(prds)")}
        if "assumptions" not in columns:
            conn.execute(
                "ALTER TABLE prds ADD COLUMN assumptions TEXT NOT NULL DEFAULT '[]'"
            )

    def _m_to_v17(self, conn: sqlite3.Connection) -> None:
        """v16 -> v17: claim generations and consume-once attestations."""
        claim_columns = {row[1] for row in conn.execute("PRAGMA table_info(claims)")}
        if "generation" not in claim_columns:
            conn.execute(
                "ALTER TABLE claims ADD COLUMN generation "
                "INTEGER NOT NULL DEFAULT 1 CHECK (generation >= 1)"
            )
        if "attestation_context" not in claim_columns:
            conn.execute("ALTER TABLE claims ADD COLUMN attestation_context TEXT")

        # Legacy claims never carried an explicit generation.  Assign their
        # lifecycle order deterministically without fabricating an attestation
        # context; they remain fully usable for ordinary renew/release flows.
        conn.execute(
            """UPDATE claims AS current
                  SET generation = (
                      SELECT COUNT(*)
                        FROM claims AS prior
                       WHERE prior.task_id = current.task_id
                         AND (
                              prior.created_at < current.created_at
                              OR (prior.created_at = current.created_at
                                  AND prior.id <= current.id)
                         )
                  )"""
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_claims_task_generation "
            "ON claims (task_id, generation)"
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS claim_progress_attestations (
                semantic_digest TEXT PRIMARY KEY,
                accepted_event_id TEXT NOT NULL UNIQUE,
                envelope_id TEXT,
                claim_id TEXT NOT NULL REFERENCES claims(id) ON DELETE RESTRICT,
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
                claimed_by TEXT NOT NULL,
                generation INTEGER NOT NULL CHECK (generation >= 1),
                repository_id TEXT NOT NULL,
                claim_start_sha TEXT NOT NULL,
                prd_id TEXT NOT NULL,
                prd_revision INTEGER NOT NULL CHECK (prd_revision >= 1),
                task_revision TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('commit', 'file')),
                commit_sha TEXT,
                changed_paths TEXT NOT NULL DEFAULT '[]',
                path TEXT,
                file_sha256 TEXT,
                attested_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                trust_mode TEXT NOT NULL CHECK (
                    trust_mode IN ('claim_owner_self_attested', 'configured_issuer_verified')
                ),
                issuer_id TEXT,
                consumed_by_event_id TEXT,
                consumed_at TEXT,
                invalidated_by_event_id TEXT,
                collision_detected INTEGER NOT NULL DEFAULT 0
                    CHECK (collision_detected IN (0, 1))
            )"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_claim_progress_attestations_claim_generation "
            "ON claim_progress_attestations (claim_id, generation)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_claim_progress_attestations_pending "
            "ON claim_progress_attestations (claim_id, generation) "
            "WHERE consumed_by_event_id IS NULL AND invalidated_by_event_id IS NULL "
            "AND collision_detected = 0"
        )

    def _m_to_v18(self, conn: sqlite3.Connection) -> None:
        """v17 -> v18: persist exact revision-bound PRD source provenance."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(prds)")}
            additions = (
                ("source_bytes", "BLOB"),
                ("source_sha256", "TEXT"),
                (
                    "source_size_bytes",
                    "INTEGER CHECK (source_size_bytes IS NULL OR "
                    "source_size_bytes BETWEEN 0 AND 2097152)",
                ),
                (
                    "source_encoding",
                    "TEXT CHECK (source_encoding IS NULL OR "
                    "source_encoding = 'utf-8')",
                ),
                (
                    "source_revision",
                    "INTEGER CHECK (source_revision IS NULL OR "
                    "source_revision >= 1)",
                ),
                (
                    "provenance_state",
                    "TEXT NOT NULL DEFAULT 'legacy_unbound' CHECK "
                    "(provenance_state IN ('available', 'legacy_unbound'))",
                ),
                (
                    "content_available",
                    "INTEGER NOT NULL DEFAULT 0 CHECK "
                    "(content_available IN (0, 1))",
                ),
            )
            for column, definition in additions:
                if column not in columns:
                    conn.execute(f"ALTER TABLE prds ADD COLUMN {column} {definition}")
            # Every row crossing the v17 boundary predates authoritative
            # provenance. Do not bless or retain any partially added/out-of-band
            # source values: the only faithful migration is explicitly
            # unavailable with the entire source tuple cleared.
            conn.execute(
                "UPDATE prds SET source_bytes = NULL, source_sha256 = NULL, "
                "source_size_bytes = NULL, source_encoding = NULL, "
                "source_revision = NULL, provenance_state = 'legacy_unbound', "
                "content_available = 0"
            )
        except BaseException:
            self._safe_rollback(conn)
            raise
        conn.execute("COMMIT")

    def _m_to_v19(self, conn: sqlite3.Connection) -> None:
        """v18 -> v19: persist engine-derived task-rejection provenance."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(reviews)")}
            additions = (
                (
                    "rejection_category",
                    "TEXT CHECK (rejection_category IS NULL OR "
                    "rejection_category IN ('quality', 'evidence_resubmission', "
                    "'process'))",
                ),
                (
                    "rejection_reason_code",
                    "TEXT CHECK (rejection_reason_code IS NULL OR "
                    "rejection_reason_code IN ('unspecified_quality', "
                    "'quality_findings', 'evidence_incomplete', 'claim_stale', "
                    "'claim_force_released', 'bundle_review_required'))",
                ),
                ("claim_id", "TEXT"),
                ("review_attempt_id", "TEXT"),
                (
                    "supporting_evidence_digest",
                    "TEXT CHECK (supporting_evidence_digest IS NULL OR "
                    "length(supporting_evidence_digest) = 64)",
                ),
                ("quality_findings", "TEXT NOT NULL DEFAULT '[]'"),
                (
                    "matched_process_predicate",
                    "TEXT CHECK (matched_process_predicate IS NULL OR "
                    "matched_process_predicate IN ('claim_status_stale', "
                    "'claim_status_force_released', 'bundle_member_claim'))",
                ),
                (
                    "counts_toward_accept_rate",
                    "INTEGER NOT NULL DEFAULT 1 CHECK "
                    "(counts_toward_accept_rate IN (0, 1))",
                ),
            )
            for column, definition in additions:
                if column not in columns:
                    conn.execute(
                        f"ALTER TABLE reviews ADD COLUMN {column} {definition}"
                    )
            # Historical task rejections are deliberately conservative: they
            # had no typed provenance, so migration classifies them as quality
            # and keeps their existing governor impact.
            conn.execute(
                "UPDATE reviews SET rejection_category = 'quality', "
                "rejection_reason_code = 'unspecified_quality', "
                "counts_toward_accept_rate = 1 "
                "WHERE target_kind = 'task' AND decision = 'rejected'"
            )
        except BaseException:
            self._safe_rollback(conn)
            raise
        conn.execute("COMMIT")

    def _m_to_v20(self, conn: sqlite3.Connection) -> None:
        """v19 -> v20: add nullable versioned Git bindings to claim projections."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            for table in ("claims", "bundle_claims"):
                columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                if "git_metadata" not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN git_metadata TEXT")
        except BaseException:
            self._safe_rollback(conn)
            raise
        conn.execute("COMMIT")

    def _m_to_v21(self, conn: sqlite3.Connection) -> None:
        """v20 -> v21: exact material-content and lifecycle lineage bindings."""
        from types import SimpleNamespace

        from anvil.planning.prd_persistence import material_content_sha256
        from anvil.planning.template import parse_prd

        conn.execute("BEGIN IMMEDIATE")
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(prds)")}
            additions = (
                ("material_sha256", "TEXT"),
                ("content_event_id", "TEXT"),
                (
                    "lifecycle_revision",
                    "INTEGER CHECK (lifecycle_revision IS NULL OR "
                    "lifecycle_revision >= 1)",
                ),
                ("lifecycle_source_sha256", "TEXT"),
                ("lifecycle_material_sha256", "TEXT"),
                ("lifecycle_content_event_id", "TEXT"),
                ("review_event_id", "TEXT"),
            )
            for column, definition in additions:
                if column not in columns:
                    conn.execute(f"ALTER TABLE prds ADD COLUMN {column} {definition}")

            content_events = conn.execute(
                "SELECT id, payload_json FROM events "
                "WHERE action IN ('prd.parsed', 'prd.revised') ORDER BY rowid"
            ).fetchall()
            rows = conn.execute(
                "SELECT id, source_bytes, source_sha256, source_size_bytes, "
                "source_encoding FROM prds"
            ).fetchall()
            for prd_id, raw_bytes, source_sha256, source_size, source_encoding in rows:
                if raw_bytes is None or source_sha256 is None:
                    continue
                source_bytes = bytes(raw_bytes)
                try:
                    markdown = source_bytes.decode("utf-8", errors="strict")
                    parsed = parse_prd(
                        markdown,
                        prd_id="prd" if prd_id == DEFAULT_PRD_ID else prd_id,
                    )
                    if parsed.errors:
                        continue
                    source = SimpleNamespace(
                        source_bytes=source_bytes,
                        markdown=markdown,
                        source_sha256=source_sha256,
                        source_size_bytes=source_size,
                        source_encoding=source_encoding,
                    )
                    material = material_content_sha256(source, parsed.prd.title)
                except (UnicodeDecodeError, ValueError):
                    continue
                content_event_id: str | None = None
                for event_id, payload_json in content_events:
                    try:
                        payload = json.loads(payload_json)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if payload.get("prd_id", DEFAULT_PRD_ID) != prd_id:
                        continue
                    if payload.get("source_sha256") == source_sha256:
                        content_event_id = event_id
                if content_event_id is not None:
                    conn.execute(
                        "UPDATE prds SET material_sha256 = ?, content_event_id = ? "
                        "WHERE id = ?",
                        (material, content_event_id, prd_id),
                    )

            # No pre-v21 lifecycle event carried the exact content/review
            # binding. Preserve those events in the log, but do not project a
            # review or approval that cannot be proven against current content.
            conn.execute(
                "UPDATE prds SET status = 'draft', last_reviewed_at = NULL, "
                "last_reviewed_by = NULL, lifecycle_revision = NULL, "
                "lifecycle_source_sha256 = NULL, lifecycle_material_sha256 = NULL, "
                "lifecycle_content_event_id = NULL, review_event_id = NULL "
                "WHERE status IN ('reviewed', 'approved')"
            )
            conn.execute("DELETE FROM reviews WHERE target_kind = 'prd'")
        except BaseException:
            self._safe_rollback(conn)
            raise
        conn.execute("COMMIT")

    def _m_to_v22(self, conn: sqlite3.Connection) -> None:
        """v21 -> v22: immutable root-set claim binding (additive)."""
        try:
            conn.execute("ALTER TABLE claims ADD COLUMN root_set TEXT")
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise

    def _m_to_v24(self, conn: sqlite3.Connection) -> None:
        """v23 → v24: retain an audited non-success task closure."""
        if "closure" not in {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}:
            conn.execute("ALTER TABLE tasks ADD COLUMN closure TEXT")

    def _m_to_v25(self, conn: sqlite3.Connection) -> None:
        """v24 → v25: bind scoped authorization to the winning bundle claim."""
        columns = {row[1] for row in conn.execute("PRAGMA table_info(bundle_claims)")}
        if "expected_scope_digest" not in columns:
            conn.execute("ALTER TABLE bundle_claims ADD COLUMN expected_scope_digest TEXT")
    def _m_to_v23(self, conn: sqlite3.Connection) -> None:
        """v22 -> v23: fence older readers from bundle withdrawal events."""
        del conn

    def _m_to_v26(self, conn: sqlite3.Connection) -> None:
        """Fence schema-25 readers that do not understand bundle withdrawal."""
        del conn

    def _m_to_v27(self, conn: sqlite3.Connection) -> None:
        """v26 -> v27: persist observed changed files on evidence rows (#299)."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            self._ensure_evidence_observed_files_column(conn)
        except BaseException:
            self._safe_rollback(conn)
            raise
        conn.execute("COMMIT")

    def _m_to_v28(self, conn: sqlite3.Connection) -> None:
        """v27 -> v28: add monotonic tasks.revision for task.revised events."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            self._ensure_task_revision_column(conn)
        except BaseException:
            self._safe_rollback(conn)
            raise
        conn.execute("COMMIT")

    _MIGRATIONS: list[tuple[int, Any]] = [
        (2, _m_to_v3),
        (3, _m_to_v4),
        (4, _m_to_v5),
        (5, _m_to_v6),
        (6, _m_to_v7),
        (7, _m_to_v8),
        (8, _m_to_v9),
        (9, _m_to_v10),
        (10, _m_to_v11),
        (11, _m_to_v12),
        (12, _m_to_v13),
        (13, _m_to_v14),
        (14, _m_to_v15),
        (15, _m_to_v16),
        (16, _m_to_v17),
        (17, _m_to_v18),
        (18, _m_to_v19),
        (19, _m_to_v20),
        (20, _m_to_v21),
        (21, _m_to_v22),
        (22, _m_to_v23),
        (23, _m_to_v24),
        (24, _m_to_v25),
        (25, _m_to_v26),
        (26, _m_to_v27),
        (27, _m_to_v28),
    ]

    @staticmethod
    def _ensure_task_revision_column(conn: sqlite3.Connection) -> None:
        """ALTER tasks ADD COLUMN revision if it is missing (v28, idempotent)."""
        try:
            conn.execute(
                "ALTER TABLE tasks ADD COLUMN revision INTEGER NOT NULL DEFAULT 1 "
                "CHECK (revision >= 1)"
            )
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise

    @staticmethod
    def _ensure_evidence_observed_files_column(conn: sqlite3.Connection) -> None:
        """ALTER evidence ADD COLUMN observed_files if it is missing (v27, idempotent)."""
        try:
            conn.execute("ALTER TABLE evidence ADD COLUMN observed_files TEXT")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise

    @staticmethod
    def _ensure_events_seq_column(conn: sqlite3.Connection) -> None:
        """ALTER events ADD COLUMN seq if it is missing (v4, idempotent).

        Wrapped in duplicate-column tolerance for the same reason as the
        v2→v3 ALTERs: re-running the migration after a crash must not fail.
        """
        try:
            conn.execute("ALTER TABLE events ADD COLUMN seq INTEGER")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise

    @staticmethod
    def _ensure_task_type_column(conn: sqlite3.Connection) -> None:
        """ALTER tasks ADD COLUMN task_type if it is missing (v5, idempotent).

        The DEFAULT 'feature' backfills every pre-v5 row to the value that
        matches its original meaning, so the column is purely additive.
        Wrapped in duplicate-column tolerance so re-running the migration
        after a crash (or a v4-DDL table that already grew the column from
        the current ``CREATE TABLE``) is a silent no-op.
        """
        try:
            conn.execute(
                "ALTER TABLE tasks ADD COLUMN "
                "task_type TEXT NOT NULL DEFAULT 'feature'"
            )
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise

    @staticmethod
    def _ensure_evidence_proofs_column(conn: sqlite3.Connection) -> None:
        """ALTER evidence ADD COLUMN proofs if missing (v6, idempotent).

        SL-3 / B48 typed proofs. The DEFAULT '[]' backfills every pre-v6 row to
        "no typed proofs," which is the correct pre-SL-3 meaning, so the column
        is purely additive. Wrapped in duplicate-column tolerance so re-running
        the migration after a crash (or a v5-DDL table that already grew the
        column from the current ``CREATE TABLE``) is a silent no-op.
        """
        try:
            conn.execute(
                "ALTER TABLE evidence ADD COLUMN "
                "proofs TEXT NOT NULL DEFAULT '[]'"
            )
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise

    def _pre_append_fetchone(self, sql: str, parameters: tuple[Any, ...] = ()) -> Any:
        """Fetch one row for an authorization check that precedes the append lock.

        These checks stay ahead of the event-log lock, but they share one
        connection with every other thread of this process. Unserialized, they
        overlap a concurrent append on that connection, which SQLite reports as
        API misuse. The in-process lock serializes them against appends, which
        hold it for their whole critical section. It does not cover the public
        read methods: a caller that reads from several threads still takes
        ``claim_operation_lock``.
        """
        with self._proc_lock:
            return self._require_conn().execute(sql, parameters).fetchone()

    def _require_conn(self) -> sqlite3.Connection:
        """Return the open connection or raise if not initialised."""
        _require_no_event_recovery(self._db_path)
        if self._conn is None:
            raise RuntimeError(
                "SqliteBackend.initialize() must be called before any query or mutation."
            )
        return self._conn

    # ------------------------------------------------------------------
    # Internal helpers — SL1-RR-1 log-authority / lock / audit
    # ------------------------------------------------------------------

    @contextmanager
    def _append_lock(self) -> Iterator[None]:
        with self._proc_lock:
            with _state_operation_lock(
                self._db_path, sleep_fn=self._sleep_fn, monotonic_fn=self._monotonic_fn,
            ):
                with self._append_event_lock():
                    yield

    @contextmanager
    def _append_event_lock(self) -> Iterator[None]:
        """Serialize appends with a threading.Lock + flock on events.jsonl.

        The threading.Lock serializes concurrent appends from different threads
        in the same process (e.g., MCP server + CLI in one process). The flock
        on ``events.jsonl`` serializes concurrent appends from different processes
        (e.g., two CLI invocations). Together they guarantee no id collision and
        no lost events.

        The flock uses a 5-second contention timeout matching SQLite's
        ``busy_timeout``; contention beyond it raises ``StateLocked``. Retries
        follow the jittered exponential schedule of ``_flock_backoff_delays``
        so a coordinated wave of claimants does not poll in lockstep.
        """
        with self._proc_lock:
            if self._append_lock_depth:
                self._append_lock_depth += 1
                try:
                    yield
                finally:
                    self._append_lock_depth -= 1
                return
            # Initialization owns log creation; retained writers cannot replace
            # missing authority with an empty log.
            log_path = self._events_path
            try:
                lock_file = open(log_path, "r+b")
            except FileNotFoundError as exc:
                raise SchemaProbeFailed(
                    "Existing State authority log is unavailable; append refused."
                ) from exc
            # Binary handle: the Windows lock path os.lseek()s this fd to a
            # sentinel offset, which a text handle would refuse. The handle is a
            # pure lock token — only its fileno() is used, never read/written.
            with lock_file as _lock_fh:
                # Try a non-blocking exclusive lock first; if contended, retry
                # with jittered exponential backoff until the 5 s budget is
                # spent. The deadline is measured on the monotonic clock, NOT
                # self._clock: a wall-clock NTP step mid-contention would
                # silently stretch or shorten the timeout.
                delays = _flock_backoff_delays()
                deadline = self._monotonic_fn() + _FLOCK_TIMEOUT_S
                while True:
                    try:
                        # No-op when neither fcntl nor msvcrt exists, so the loop
                        # breaks immediately and we rely on self._proc_lock alone.
                        _append_lock_acquire_nb(_lock_fh)
                        break
                    except OSError as lock_exc:
                        remaining = deadline - self._monotonic_fn()
                        if remaining <= 0:
                            raise StateLocked(
                                "append: flock contention on events.jsonl exceeded "
                                f"{_FLOCK_TIMEOUT_S:g} s timeout"
                            ) from lock_exc
                        # Clamp so the final sleep cannot overshoot the budget.
                        self._sleep_fn(min(next(delays), remaining))
                try:
                    _require_current_state_lock(self._db_path)
                    _require_current_file_handle(_lock_fh, log_path)
                    _require_no_event_recovery(self._db_path)
                    _require_event_storage_fence(self._db_path, self._events_storage)
                    # An already-open process must not write after another
                    # engine has upgraded this State beyond its semantics.
                    version = self._require_conn().execute("PRAGMA user_version").fetchone()[0]
                    if version != SCHEMA_VERSION:
                        raise SchemaMismatch(
                            actual=version, expected=SCHEMA_VERSION,
                            direction="newer" if version > SCHEMA_VERSION else "older",
                        )
                    self._append_lock_depth = 1
                    yield
                finally:
                    self._append_lock_depth = 0
                    _append_lock_release(_lock_fh)

    @contextmanager
    def claim_operation_lock(self) -> Iterator[None]:
        """Serialize one logical claim operation across threads and processes.

        The append path already serializes writes, but claim also performs
        pre-append reads (task status, PRD gate, conflict checks). A single
        sqlite3 connection is not safe for overlapping reads from many threads,
        even with ``check_same_thread=False``. This lock lets ClaimManager make
        those reads and the eventual append one same-process critical section.
        The events-log flock spans precondition reads, the claim append, and
        any caller-owned Git mutation/compensation. ``append()`` is reentrant
        under this lock, so the state event and external Git plan share one
        cross-process ownership boundary.
        """
        with self._append_lock():
            yield

    @contextmanager
    def collect_planning_batch(self, *, actor: str) -> Iterator[Any]:
        """Run legacy planning code on a serialized rollback-only view.

        The event-log flock remains owned from the first simulated write until
        the one outer event commits. This prevents another process from
        logging an event whose projection is blocked by the collector's open
        SQLite savepoint.
        """
        backend = self
        operations: list[EventDraft] = []
        batch_prd_id: str | None = None

        class _Collector:
            def __getattr__(self, name: str) -> Any:
                return getattr(backend, name)

            def append(self, draft: EventDraft) -> None:
                nonlocal batch_prd_id
                if draft.actor != actor:
                    raise EventRejected("planning batch refused: code=actor_mismatch")
                candidate = draft.payload_json.get("prd_id", DEFAULT_PRD_ID)
                if batch_prd_id is None:
                    batch_prd_id = str(candidate)
                operation = {
                    "action": draft.action,
                    "target_kind": draft.target_kind,
                    "target_id": draft.target_id,
                    "payload_json": draft.payload_json,
                }
                is_content = draft.action in {"prd.parsed", "prd.revised"}
                expected_revision: int | None = None
                expected_source_sha256: str | None = None
                if not is_content:
                    row = backend._require_conn().execute(  # noqa: SLF001
                        "SELECT revision, source_sha256 FROM prds WHERE id = ?",
                        (batch_prd_id,),
                    ).fetchone()
                    if row is None:
                        raise EventRejected(
                            "planning batch refused: code=missing_prd"
                        )
                    expected_revision = int(row["revision"])
                    expected_source_sha256 = row["source_sha256"]
                single = PlanningBatchAppliedPayload.model_validate({
                    "schema_version": 1,
                    "prd_id": batch_prd_id,
                    "expected_prd_revision": expected_revision,
                    "expected_prd_source_sha256": expected_source_sha256,
                    "operations": [operation],
                })
                outer = EventDraft(
                    timestamp=draft.timestamp,
                    actor=actor,
                    action="planning.batch_applied",
                    target_kind="prd",
                    target_id=batch_prd_id,
                    payload_json={},
                )
                backend._apply_planning_batch_operations(  # noqa: SLF001
                    backend._require_conn(),  # noqa: SLF001
                    single,
                    outer,
                    check=True,
                    index_offset=len(operations),
                )
                operations.append(draft)

        conn = self._require_conn()
        with self._append_lock():
            conn.execute("SAVEPOINT planning_batch_collection")
            succeeded = False
            try:
                yield _Collector()
                succeeded = True
            finally:
                conn.execute("ROLLBACK TO planning_batch_collection")
                conn.execute("RELEASE planning_batch_collection")
            if succeeded and operations:
                if batch_prd_id is None:
                    raise EventRejected("planning batch refused: code=missing_prd")
                first = operations[0]
                contains_content = any(
                    operation.action in {"prd.parsed", "prd.revised"}
                    for operation in operations
                )
                expected_revision: int | None = None
                expected_source_sha256: str | None = None
                if not contains_content:
                    row = conn.execute(
                        "SELECT revision, source_sha256 FROM prds WHERE id = ?",
                        (batch_prd_id,),
                    ).fetchone()
                    if row is None:
                        raise EventRejected(
                            "planning batch refused: code=missing_prd"
                        )
                    expected_revision = int(row["revision"])
                    expected_source_sha256 = row["source_sha256"]
                self.append(
                    EventDraft(
                        timestamp=first.timestamp,
                        actor=actor,
                        action="planning.batch_applied",
                        target_kind="prd",
                        target_id=batch_prd_id,
                        payload_json={
                            "schema_version": 1,
                            "prd_id": batch_prd_id,
                            "expected_prd_revision": expected_revision,
                            "expected_prd_source_sha256": expected_source_sha256,
                            "operations": [
                                {
                                    "action": operation.action,
                                    "target_kind": operation.target_kind,
                                    "target_id": operation.target_id,
                                    "payload_json": operation.payload_json,
                                }
                                for operation in operations
                            ],
                        },
                    )
                )

    def _require_appendable_event_tail(self) -> None:
        """Refuse unsafe final records before append can make them interior."""
        refusal = (
            "Append refused: the event log ends with an incomplete or invalid record. "
            "Explicit restoration or recovery is required; the original log is unchanged."
        )
        with open(self._events_path, "rb") as stream:
            if stream.seek(0, os.SEEK_END) == 0:
                return
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                raise SchemaProbeFailed(refusal)
        tail = next(
            (line.strip() for line in reversed(self._read_tail_window()) if line.strip()), None,
        )
        if tail is None:
            return
        try:
            event = Event.model_validate_json(tail)
            if self._events_storage == "git":
                if not event.id.startswith("E-") or event.lamport is None:
                    raise ValueError("invalid Git event envelope")
            elif (
                not event.id[1:].isdigit()
                or event.lamport is not None
                or event.parent_event_id is not None
            ):
                raise ValueError("invalid local event envelope")
        except ValueError:
            raise SchemaProbeFailed(refusal) from None

    def _read_tail_window(self) -> list[bytes]:
        """Return candidate raw lines from the end of events.jsonl, oldest first.

        Shared by ``_scan_tail_id`` (local mode) and ``_scan_tail_envelope``
        (git mode). Reads a window from the end of the file — O(window), not
        O(file size). Returns ``[]`` when the file is missing or empty.

        Large-line tolerance (SHOULD FIX 1): starts with a 4096-byte window
        and doubles until the window contains at least two newline separators
        (ensuring a complete prior line before a possibly torn final line) or
        spans the entire file, so events with large ``prd.parsed`` /
        ``task.expanded`` payloads are handled correctly.
        """
        log_path = self._events_path
        if not os.path.exists(log_path):
            return []
        file_size = os.path.getsize(log_path)
        if file_size == 0:
            return []

        chunk_size = min(4096, file_size)
        with open(log_path, "rb") as fh:
            while True:
                fh.seek(-chunk_size, 2)  # 2 = os.SEEK_END
                chunk = fh.read(chunk_size)
                # Strip trailing whitespace/newlines to ignore blank trailing lines.
                stripped = chunk.rstrip(b"\n\r ")
                # The first line can be partial when the window starts mid-file.
                # Two separators bound a complete fallback before the last line.
                if stripped.count(b"\n") >= 2 or chunk_size >= file_size:
                    break
                # Expand until the fallback line or the start of the file fits.
                chunk_size = min(chunk_size * 2, file_size)

        return stripped.split(b"\n")

    def _scan_tail_id(self) -> int:
        """Return the numeric part of the last event id in events.jsonl.

        Local mode. If the file does not exist or is empty, returns 0.

        Torn-line tolerance (MUST FIX — SL1-RR-1 critic issue 1 + SHOULD FIX 1):
        The final line of the file may be a torn partial write (crash mid-append).
        A torn line will fail JSON parsing or carry no valid E###### id. We walk
        backward through the candidate lines in the tail window and return the
        *first* line that carries a valid E###### id — skipping the torn/idless
        trailing line and falling back to the previous complete line.
        """
        # Walk from the last line backwards; return the first valid E###### id found.
        # This skips a torn or id-less trailing line and falls back to the previous
        # complete line, matching replay_from_empty's torn-trailing-line tolerance.
        for candidate in reversed(self._read_tail_window()):
            candidate = candidate.strip()
            if not candidate:
                continue
            try:
                raw = json.loads(candidate.decode("utf-8"))
                event_id: str = raw.get("id", "")
                if event_id.startswith("E") and event_id[1:].isdigit():
                    return int(event_id[1:])
            except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
                continue

        return 0

    def _scan_tail_envelope(self) -> tuple[str | None, int]:
        """Return (event_id, lamport) of the last valid log line — git mode.

        The chain parent for the next append is the last event in FILE order,
        not HLC order: the spec defines the parent as "the previous event as
        seen by the writer", and under the flock the file tail is exactly
        that. Torn or id-less trailing lines are skipped with fallback to the
        previous complete line, mirroring ``_scan_tail_id``. Returns
        ``(None, 0)`` for an empty/missing log — the first event is the chain
        root and has no parent.
        """
        for candidate in reversed(self._read_tail_window()):
            candidate = candidate.strip()
            if not candidate:
                continue
            try:
                raw = json.loads(candidate.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            event_id = raw.get("id")
            if not isinstance(event_id, str) or not event_id:
                continue
            lamport_raw = raw.get("lamport")
            # bool is an int subclass — `lamport: true` must not count as 1.
            if isinstance(lamport_raw, int) and not isinstance(lamport_raw, bool):
                return event_id, lamport_raw
            return event_id, 0
        return None, 0

    @staticmethod
    def _iter_event_log_lines(
        events_path: str,
    ) -> Iterator[tuple[int, str, bool]]:
        """Yield lines with a bounded, exact final-line marker.

        Replay accepts damaged JSON only for the physical final line (a torn
        append). One line of lookahead preserves that distinction without
        holding the whole JSONL source in memory.
        """
        _require_no_event_recovery(Path(events_path).parent / "state.db")
        previous: tuple[int, str] | None = None
        with open(events_path, encoding="utf-8") as fh:
            for line_number, raw_line in enumerate(fh, start=1):
                if previous is not None:
                    yield previous[0], previous[1], False
                previous = line_number, raw_line
        if previous is not None:
            yield previous[0], previous[1], True

    def _read_git_events_ordered(
        self, *, context: str = "git append parent scan"
    ) -> list[Event]:
        """Read, deduplicate, and HLC-order the current Git event log.

        This is the read-only half of Git replay, used under the append flock
        when a current PRD event needs a causal parent. It intentionally uses
        the same duplicate and torn-tail rules as ``_replay_from_empty_git``;
        interior corruption fails before a new log line can be appended.
        """
        if not os.path.exists(self._events_path):
            return []

        events_by_id: dict[str, Event] = {}
        for index, raw_line, is_last in self._iter_event_log_lines(
            self._events_path
        ):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                raw: dict[str, Any] = json.loads(stripped)
                event = Event.model_validate(raw)
            except Exception as exc:
                if is_last:
                    logger.debug(
                        "git append parent scan: skipping torn trailing line "
                        "(line %d): %s",
                        index + 1,
                        exc,
                    )
                    break
                raise ValueError(
                    "git append parent scan: malformed event on interior line "
                    f"{index + 1}: {exc}"
                ) from exc
            if self._record_git_event_by_id(
                events_by_id,
                event,
                context=context,
            ):
                logger.debug(
                    "git append parent scan: duplicate event %s skipped", event.id
                )
        return sorted(events_by_id.values(), key=self._git_event_order_key)

    @staticmethod
    def _git_path_signature(
        events_path: str,
    ) -> tuple[int, int, int, int, str] | None:
        """Return filesystem identity plus a digest of one event source.

        Metadata alone is not authoritative: a same-length rewrite can restore
        ``mtime`` and bypass validation.  Hashing is linear in bytes but avoids
        JSON parsing on the unchanged path, preserving the cheapest safe fast
        path available without a trusted filesystem change journal.
        """
        try:
            stat = os.stat(events_path)
        except FileNotFoundError:
            return None
        digest = hashlib.sha256()
        try:
            with open(events_path, "rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    digest.update(chunk)
        except FileNotFoundError:
            return None
        return (
            stat.st_dev,
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns,
            digest.hexdigest(),
        )

    def _git_log_signature(self) -> tuple[int, int, int, int, str] | None:
        """Return the content-authenticated signature of ``events.jsonl``."""
        return self._git_path_signature(self._events_path)

    def _validate_git_log_before_append(self) -> None:
        """Fail closed on externally changed Git logs before any mutation.

        ``events.jsonl`` is guarded by the append flock for cooperating writers,
        so an unchanged filesystem signature means the complete log material is
        still the version already validated at initialize/replay or after this
        instance's last successful append. External drift invalidates that proof:
        rescan every event, reject conflicting duplicate ids, and refresh causal
        heads plus the Lamport high-water mark before authoring another event.
        """
        signature_before = self._git_log_signature()
        if signature_before == self._git_validated_log_signature:
            return
        ordered = self._read_git_events_ordered()
        signature_after = self._git_log_signature()
        if signature_before != signature_after:
            raise TransactionAborted(
                "git append integrity: events.jsonl changed while its material "
                "was being validated; retry from a stable log snapshot"
            )
        self._git_validate_projection_material(
            ordered,
            context="git append integrity",
        )
        log_ids = {event.id for event in ordered}
        table_ids = {
            row[0]
            for row in self._require_conn()
            .execute("SELECT id FROM events")
            .fetchall()
        }
        if log_ids != table_ids:
            raise TransactionAborted(
                "git append integrity: events.jsonl and the projection have "
                "different event ids; reopen the backend to converge before "
                "appending"
            )
        policy = self._build_git_prd_replay_policy(ordered)
        self._git_prd_content_heads = dict(policy.content_heads)
        self._git_prd_graph_heads = dict(policy.graph_heads)
        self._max_lamport = max(
            self._max_lamport,
            max((event.lamport or 0 for event in ordered), default=0),
        )
        # Cache exactly the byte identity that produced ``ordered``. Never
        # sample and cache a later, unvalidated version of the file.
        self._git_validated_log_signature = signature_after

    @classmethod
    def _uses_git_prd_causal_parent(cls, draft: EventDraft) -> bool:
        """Whether a newly authored PRD fact opts into causal replay policy."""
        operation = cls._planning_batch_prd_content_operation(draft)
        if draft.action == "planning.batch_applied" and operation is None:
            revision = draft.payload_json.get("expected_prd_revision")
            return isinstance(revision, int) and not isinstance(revision, bool)
        action = operation.get("action") if operation is not None else draft.action
        payload = (
            operation.get("payload_json")
            if operation is not None
            else draft.payload_json
        )
        if not isinstance(payload, dict):
            return False
        if action == "prd.revised":
            return payload.get("expected_status") is not None
        if action in {"prd.reviewed", "prd.approved"}:
            return payload.get("expected_revision") is not None
        return False

    @classmethod
    def _git_prd_observed_revision(
        cls,
        draft: EventDraft,
    ) -> tuple[str, int] | None:
        """Return (PRD id, revision observed by a current producer)."""
        operation = cls._planning_batch_prd_content_operation(draft)
        if draft.action == "planning.batch_applied" and operation is None:
            revision = draft.payload_json.get("expected_prd_revision")
            prd_id_raw = draft.payload_json.get("prd_id", DEFAULT_PRD_ID)
            if not isinstance(revision, int) or isinstance(revision, bool):
                return None
            return (
                prd_id_raw if isinstance(prd_id_raw, str) else DEFAULT_PRD_ID,
                revision,
            )
        action = operation.get("action") if operation is not None else draft.action
        payload = (
            operation.get("payload_json")
            if operation is not None
            else draft.payload_json
        )
        if not isinstance(payload, dict):
            return None
        prd_id_raw = payload.get(
            "prd_id",
            draft.payload_json.get("prd_id", DEFAULT_PRD_ID),
        )
        prd_id = prd_id_raw if isinstance(prd_id_raw, str) else DEFAULT_PRD_ID
        if action == "prd.revised":
            revision_raw = payload.get("revision")
            observed_revision = (
                revision_raw - 1
                if isinstance(revision_raw, int)
                and not isinstance(revision_raw, bool)
                else None
            )
        else:
            expected_raw = payload.get("expected_revision")
            observed_revision = (
                expected_raw
                if isinstance(expected_raw, int)
                and not isinstance(expected_raw, bool)
                else None
            )
        if observed_revision is None:
            return None
        return prd_id, observed_revision

    def _git_prd_cached_parent(self, draft: EventDraft) -> str | None:
        """Resolve a current append from the replay-built O(1) head cache."""
        observed = self._git_prd_observed_revision(draft)
        if observed is None:
            return None
        prd_id, revision = observed
        cached = self._git_prd_content_heads.get(prd_id)
        if cached is None or cached[0] != revision:
            return None
        if draft.action == "planning.batch_applied" and (
            self._planning_batch_prd_content_operation(draft) is None
            and draft.payload_json.get("expected_prd_source_sha256") != cached[2]
        ):
            return None
        if draft.action == "prd.approved" and draft.payload_json.get("binding_version") == 1:
            # append has validated this exact review against the current content.
            review_event_id = draft.payload_json.get("review_event_id")
            return review_event_id if isinstance(review_event_id, str) else None

        operation = self._planning_batch_prd_content_operation(draft)
        action = operation.get("action") if operation is not None else draft.action
        graph_only = draft.action == "planning.batch_applied" and operation is None
        if graph_only or action == "prd.revised":
            graph_head = self._git_prd_graph_heads.get(prd_id)
            if graph_head is not None and graph_head[:2] == (cached[0], cached[2]):
                return graph_head[2]
        return cached[1]

    def _remember_git_prd_content_head(self, event: Event) -> None:
        """Advance exact content/graph heads after a successful projection."""
        policy_event = self._git_prd_policy_event(event)
        prd_id = self._git_prd_id(policy_event)
        if policy_event.action not in {"prd.parsed", "prd.revised"}:
            if event.action != "planning.batch_applied":
                return
            revision = event.payload_json.get("expected_prd_revision")
            source_sha256 = event.payload_json.get(
                "expected_prd_source_sha256"
            )
            cached = self._git_prd_content_heads.get(prd_id)
            if (
                isinstance(revision, int)
                and not isinstance(revision, bool)
                and cached is not None
                and (revision, source_sha256) == (cached[0], cached[2])
            ):
                self._git_prd_graph_heads[prd_id] = (
                    revision,
                    source_sha256 if isinstance(source_sha256, str) else None,
                    event.id,
                )
            return
        if policy_event.action == "prd.parsed":
            revision = 1
        else:
            revision_raw = policy_event.payload_json.get("revision")
            if not isinstance(revision_raw, int) or isinstance(revision_raw, bool):
                return
            revision = revision_raw
        source_sha256 = policy_event.payload_json.get("source_sha256")
        normalized_source = source_sha256 if isinstance(source_sha256, str) else None
        self._git_prd_content_heads[prd_id] = (
            revision,
            event.id,
            normalized_source,
        )
        operations = (
            event.payload_json.get("operations")
            if event.action == "planning.batch_applied"
            else None
        )
        if isinstance(operations, list) and any(
            isinstance(operation, dict)
            and operation.get("action") not in {"prd.parsed", "prd.revised"}
            for operation in operations
        ):
            self._git_prd_graph_heads[prd_id] = (
                revision,
                normalized_source,
                event.id,
            )
        else:
            self._git_prd_graph_heads.pop(prd_id, None)

    def _scan_log_ids_and_lamport(self) -> tuple[set[str], int]:
        """Full-log scan: every event id + the Lamport high-water mark (git mode).

        O(file size) by design — git mode needs the full id set for the
        convergence check (a merge can splice events into the interior), and
        the same pass seeds ``_max_lamport``. Tolerates the torn trailing
        line exactly like replay; an interior malformed line raises because
        that is corruption, not a torn write.
        """
        ids: set[str] = set()
        max_lamport = 0
        if not os.path.exists(self._events_path):
            return ids, max_lamport
        for i, raw_line, is_last in self._iter_event_log_lines(self._events_path):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                raw: dict[str, Any] = json.loads(stripped)
            except json.JSONDecodeError as exc:
                if is_last:
                    continue  # torn trailing line — same tolerance as replay
                raise ValueError(
                    f"events log scan: malformed JSON on interior line {i + 1}: {exc}"
                ) from exc
            event_id = raw.get("id")
            if isinstance(event_id, str) and event_id:
                ids.add(event_id)
            lamport_raw = raw.get("lamport")
            if (
                isinstance(lamport_raw, int)
                and not isinstance(lamport_raw, bool)
                and lamport_raw > max_lamport
            ):
                max_lamport = lamport_raw
        return ids, max_lamport

    def _git_converge_projection(self) -> None:
        """Heal the projection in git mode: full rebuild when log/table diverge.

        Loads every event id in the log (tolerating the torn trailing line),
        seeds the in-memory Lamport high-water mark, then compares the id SET
        against the events table. On any difference — log ahead (fresh clone,
        crash between log append and COMMIT), log rewritten (migrate-events),
        or merged-in interior events — the projection is rebuilt from scratch
        via the order-tolerant git replay. Set comparison (not max/count) is
        the only sound convergence test once ``merge=union`` can splice
        events into the interior of the file.
        """
        self._git_validated_log_signature = None
        signature_before = self._git_log_signature()
        conn = self._require_conn()
        scanned_ids, _scanned_lamport = self._scan_log_ids_and_lamport()
        table_ids = {
            row[0] for row in conn.execute("SELECT id FROM events").fetchall()
        }
        ordered = self._read_git_events_ordered(
            context=(
                "git append parent scan"
                if scanned_ids == table_ids
                else "git replay"
            )
        )
        self._git_validate_projection_material(
            ordered,
            context="git projection convergence",
        )
        log_ids = {event.id for event in ordered}
        max_lamport = max((event.lamport or 0 for event in ordered), default=0)
        self._max_lamport = max_lamport
        if log_ids != table_ids:
            self.replay_from_empty(self._events_path)
            return
        else:
            policy = self._build_git_prd_replay_policy(ordered)
            self._git_prd_content_heads = dict(policy.content_heads)
            self._git_prd_graph_heads = dict(policy.graph_heads)
        signature_after = self._git_log_signature()
        if signature_before != signature_after:
            raise TransactionAborted(
                "git projection convergence: events.jsonl changed while "
                "its material was being projected"
            )
        self._git_validated_log_signature = signature_after

    def _serialize_event_line(self, event: Event) -> str:
        """Serialize *event* to its newline-terminated JSONL line.

        Local mode omits the git-mode envelope fields (``parent_event_id``,
        ``lamport`` — always None here) so the line bytes stay identical to
        every pre-1.22.0 log: existing fixtures, goldens, and on-disk logs
        must not churn. Git mode always emits both keys — a uniform line
        shape per mode beats per-line optionality (the chain root's parent is
        an explicit ``null``).
        """
        if self._events_storage == "git":
            return event.model_dump_json() + "\n"
        return event.model_dump_json(exclude={"parent_event_id", "lamport"}) + "\n"

    def _next_display_seq(self, conn: sqlite3.Connection) -> int:
        """Return MAX(seq)+1 from the events table (git-mode live append)."""
        row = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM events").fetchone()
        return int(row[0])

    def _table_max_id(self, conn: sqlite3.Connection) -> int:
        """Return the numeric part of the MAX event id in the SQLite events table."""
        row = conn.execute(
            "SELECT MAX(CAST(SUBSTR(id, 2) AS INTEGER)) FROM events"
        ).fetchone()
        return row[0] if row and row[0] is not None else 0

    def _forward_catch_up(
        self,
        conn: sqlite3.Connection,
        *,
        from_seq: int,
        to_seq: int,
    ) -> None:
        """Re-apply log lines with ids in [from_seq, to_seq] to SQLite.

        Used during ``initialize()`` when the log is ahead of the projection
        (log-ahead skew from a crash after log-append but before COMMIT).
        Applies via ``_write_*`` only (same code path as replay), so there is
        no third apply implementation.

        Raises ``TransactionAborted`` (integrity alarm) if any target id is
        not found after scanning the entire log — the log is missing an event
        the projection expected to converge on.

        Audit side-effects in ``_write_*`` are suppressed during catch-up via
        the ``_replaying`` flag set by the caller (``initialize()`` sets it
        via ``replay_from_empty``, or ``initialize()`` sets it directly when
        catch-up runs outside of replay).
        """
        if not os.path.exists(self._events_path):
            if from_seq <= to_seq:
                raise TransactionAborted(
                    f"forward_catch_up: events.jsonl does not exist but "
                    f"expected events {from_seq}–{to_seq}."
                )
            return

        target_ids = {f"E{n:06d}" for n in range(from_seq, to_seq + 1)}

        with open(self._events_path, encoding="utf-8") as fh:
            for raw_line in fh:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    raw: dict[str, Any] = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                event_id = raw.get("id", "")
                if event_id not in target_ids:
                    continue
                try:
                    event = Event.model_validate(raw)
                except Exception as exc:
                    raise TransactionAborted(
                        f"forward_catch_up: cannot parse event {event_id!r}: {exc}"
                    ) from exc
                self._apply_write_only(conn, event)
                target_ids.discard(event_id)
                if not target_ids:
                    break

        if target_ids:
            raise TransactionAborted(
                f"forward_catch_up: log is missing events the projection expected "
                f"to converge on: {sorted(target_ids)}"
            )

    def _apply_write_only(
        self,
        conn: sqlite3.Connection,
        event: Event,
        *,
        seq: int | None = None,
        skip_projection: bool = False,
    ) -> None:
        """Apply a single event via ``_write_*`` only — no validation, no logging.

        Used by ``replay_from_empty``, ``_replay_from_empty_git``, and
        ``_forward_catch_up``. Raises ``TransactionAborted`` on any failure so
        the caller knows the projection is inconsistent. ``seq`` is the
        replay-assigned display order (git mode); the local-mode callers leave
        it None.
        """
        action = event.action
        dispatch = self._get_action_dispatch()
        if action not in dispatch:
            raise TransactionAborted(
                f"_apply_write_only: unsupported action {action!r} during replay/catch-up."
            )
        spec = dispatch[action]
        try:
            typed_payload = spec.payload_model.model_validate(event.payload_json)
        except Exception as exc:
            if action == "task.dependencies_batch_edited":
                expected_prd_id = event.payload_json.get("prd_id")
                reason = (
                    "dependency batch refused: code=invalid_payload "
                    f"event_id={event.id} "
                    "action=task.dependencies_batch_edited "
                    "expected_prd="
                    f"{self._dependency_batch_prd_label(expected_prd_id)} "
                    "inferred_prd="
                    f"{self._dependency_batch_prd_label(event.target_id)}"
                )
                encoded = reason.encode("utf-8", errors="replace")
                if len(encoded) > _AUDIT_LINE_MAX_UTF8_BYTES:
                    reason = encoded[: _AUDIT_LINE_MAX_UTF8_BYTES - 3].decode(
                        "utf-8", errors="ignore"
                    ) + "..."
                raise TransactionAborted(reason) from None
            recovery_owner = self._task_created_recovery_owner(conn, event)
            if recovery_owner is not None:
                refusal = self._task_created_recovery_refusal(
                    event,
                    owner_prd_id=recovery_owner,
                    code="invalid_task_payload",
                )
                raise TransactionAborted(
                    f"_apply_write_only: {refusal}"
                ) from None
            raise TransactionAborted(
                f"_apply_write_only: payload parse failed for {action!r}: {exc}"
            ) from exc

        try:
            conn.execute("BEGIN IMMEDIATE")
            if not skip_projection:
                spec.write(conn, typed_payload, event)
            self._insert_event_row(conn, event, seq=seq)
            conn.execute("COMMIT")
        except sqlite3.OperationalError as exc:
            self._safe_rollback(conn)
            if "database is locked" in str(exc).lower():
                raise StateLocked(
                    f"SQLite busy_timeout exceeded during replay of event {event.id!r}: {exc}"
                ) from exc
            raise TransactionAborted(
                f"Transaction aborted during replay of event {event.id!r}: {exc}"
            ) from exc
        except TransactionAborted:
            self._safe_rollback(conn)
            raise
        except Exception as exc:
            self._safe_rollback(conn)
            raise TransactionAborted(
                f"Transaction aborted during replay of event {event.id!r}: {exc}"
            ) from exc

    def _append_audit_line(
        self,
        kind: str,
        draft: EventDraft,
        reason: str,
        *,
        event_id: str | None = None,
    ) -> None:
        """Append a line to audit.jsonl (sibling of events.jsonl, never replayed).

        Shapes (spec section 4):
          rejection:             {ts, kind, actor, attempted_action, target_id, reason}
          idempotent_no_op:      {ts, kind, action, target_id, reason}
          write_failed_after_log:{ts, kind, event_id, action, target_id, reason}

        No ``id`` field — these are not events and never collide with the
        ``E######`` space.
        """
        audit_path = self._audit_path()
        now = self._clock.now().isoformat()
        recovery_refusal = reason.startswith(_OWNERSHIP_RECOVERY_REFUSAL_PREFIX)
        if kind == "rejection":
            record: dict[str, Any] = {
                "ts": now,
                "kind": "rejection",
                "actor": (
                    _redacted_identifier(draft.actor)
                    if recovery_refusal
                    else draft.actor
                ),
                "attempted_action": draft.action,
                "target_id": (
                    _redacted_identifier(draft.target_id)
                    if recovery_refusal
                    else draft.target_id
                ),
                "reason": reason,
            }
        elif kind == "idempotent_no_op":
            record = {
                "ts": now,
                "kind": "idempotent_no_op",
                "action": draft.action,
                "target_id": draft.target_id,
                "reason": reason,
            }
        elif kind == "write_failed_after_log":
            record = {
                "ts": now,
                "kind": "write_failed_after_log",
                "event_id": event_id or "",
                "action": draft.action,
                "target_id": draft.target_id,
                "reason": reason,
            }
        else:
            record = {
                "ts": now,
                "kind": kind,
                "action": draft.action,
                "target_id": draft.target_id,
                "reason": reason,
            }

        try:
            line = json.dumps(record) + "\n"
            if (
                recovery_refusal
                and len(line.encode("utf-8")) > _AUDIT_LINE_MAX_UTF8_BYTES
            ):
                # Every identifier is already fingerprinted. This also bounds
                # an unexpectedly long future recovery reason without leaking it.
                record["reason"] = _redacted_identifier(reason)
                line = json.dumps(record) + "\n"
            if (
                recovery_refusal
                and len(line.encode("utf-8")) > _AUDIT_LINE_MAX_UTF8_BYTES
            ):
                # Defensive last resort: preserve only fixed metadata plus one
                # stable record fingerprint; this is always bounded ASCII.
                record = {
                    "ts": now,
                    "kind": "rejection",
                    "reason": _redacted_identifier(
                        json.dumps(record, sort_keys=True)
                    ),
                }
                line = json.dumps(record) + "\n"
            with open(audit_path, "a", encoding="utf-8", opener=_state_log_opener) as fh:
                fh.write(line)
        except OSError as exc:
            logger.error(
                "Failed to write audit line (kind=%r, action=%r): %s",
                kind,
                draft.action,
                exc,
            )

    def _audit_path(self) -> str:
        """Return the path to audit.jsonl (sibling of events.jsonl)."""
        events_dir = os.path.dirname(self._events_path)
        return os.path.join(events_dir, "audit.jsonl")

    # ------------------------------------------------------------------
    # Internal helpers — event routing
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Dispatch table — maps action name to (PayloadModel, bound handler).
    # Built lazily on first access to allow self-referential bound methods.
    # ------------------------------------------------------------------

    def _get_action_dispatch(self) -> dict[str, ActionSpec]:
        """Return the dispatch table mapping action → ``ActionSpec``.

        SL1-RR-1 architecture move #1: each action resolves to an
        ``ActionSpec(payload_model, check, write)`` rather than a single
        interleaved handler. The check/write phases share the normalised
        signature ``(conn, payload: TypedPayload, event: Event) -> None``; the
        payload is validated against ``payload_model`` before either phase runs.

        The table is built once per instance and cached. Bound-method values
        capture ``self``, so the cache is invalidated naturally if the instance
        is replaced.
        """
        cached: dict[str, ActionSpec] | None = getattr(
            self, "_action_dispatch_cache", None
        )
        if cached is not None:
            return cached
        table: dict[str, ActionSpec] = {
            "project.created": ActionSpec(
                ProjectCreatedPayload,
                self._check_project_created,
                self._write_project_created,
            ),
            "state.initialized": ActionSpec(
                StateInitializedPayload,
                self._check_audit_only,
                self._write_audit_only,
            ),
            "prd.parsed": ActionSpec(
                PrdParsedPayload, self._check_prd_parsed, self._write_prd_parsed
            ),
            # T023 — amend-aware, non-destructive PRD revision. Supersedes the
            # diff's retired requirements in place (NEVER DELETE), inserts the
            # added ones at the new revision, and bumps the per-PRD revision
            # counter. Registered alongside prd.parsed (the destructive
            # first-parse path).
            "prd.revised": ActionSpec(
                PrdRevisedPayload, self._check_prd_revised, self._write_prd_revised
            ),
            "prd.reviewed": ActionSpec(
                PrdReviewedPayload, self._check_prd_reviewed, self._write_prd_reviewed
            ),
            "prd.approved": ActionSpec(
                PrdApprovedPayload, self._check_prd_approved, self._write_prd_approved
            ),
            # T018 — decision back-propagation. Audit-only: the PRD source is
            # edited on disk and refreshed by a later prd.parsed; this event is
            # the immutable record that a decision was answered and written back.
            "prd.decision_resolved": ActionSpec(
                PrdDecisionResolvedPayload,
                self._check_audit_only,
                self._write_audit_only,
            ),
            "feature.created": ActionSpec(
                FeatureCreatedPayload,
                self._check_feature_created,
                self._write_feature_created,
            ),
            "planning.batch_applied": ActionSpec(
                PlanningBatchAppliedPayload,
                self._check_planning_batch_applied,
                self._write_planning_batch_applied,
            ),
            "task.created": ActionSpec(
                TaskCreatedPayload, self._check_task_created, self._write_task_created
            ),
            "task.dependencies_batch_edited": ActionSpec(
                TaskDependenciesBatchEditedPayload,
                self._check_task_dependencies_batch_edited,
                self._write_task_dependencies_batch_edited,
            ),
            "task.scored": ActionSpec(
                TaskScoredPayload, self._check_task_scored, self._write_task_scored
            ),
            "task.expanded": ActionSpec(
                TaskExpandedPayload,
                self._check_task_expanded,
                self._write_task_expanded,
            ),
            "task.status_changed": ActionSpec(
                TaskStatusChangedPayload,
                self._check_task_status_changed,
                self._write_task_status_changed,
            ),
            "task.transitioned": ActionSpec(
                TaskTransitionedPayload,
                self._check_task_transitioned, self._write_task_transitioned,
            ),
            "task.closed": ActionSpec(
                TaskClosedPayload, self._check_task_closed, self._write_task_closed,
            ),
            "task.revised": ActionSpec(
                TaskRevisedPayload, self._check_task_revised, self._write_task_revised,
            ),
            # v1.15.0 — orphan cleanup on re-parse.
            "task.deleted": ActionSpec(
                TaskDeletedPayload, self._check_task_deleted, self._write_task_deleted
            ),
            "feature.deleted": ActionSpec(
                FeatureDeletedPayload,
                self._check_feature_deleted,
                self._write_feature_deleted,
            ),
            # CL-4 — persist ConflictGroups computed during planning/inference
            # so the conflict_groups table round-trips them.
            "conflict_group.upserted": ActionSpec(
                ConflictGroupUpsertedPayload,
                self._check_conflict_group_upserted,
                self._write_conflict_group_upserted,
            ),
            "bundle.created": ActionSpec(
                BundleCreatedPayload,
                self._check_bundle_created,
                self._write_bundle_created,
            ),
            "bundle.status_changed": ActionSpec(
                BundleStatusChangedPayload,
                self._check_bundle_status_changed,
                self._write_bundle_status_changed,
            ),
            "bundle.agent_observed": ActionSpec(
                BundleAgentObservedPayload,
                self._check_bundle_agent_observed,
                self._write_bundle_agent_observed,
            ),
            "bundle.review_recorded": ActionSpec(
                BundleReviewRecordedPayload,
                self._check_bundle_review_recorded,
                self._write_bundle_review_recorded,
            ),
            "bundle.plan_acknowledged": ActionSpec(
                BundlePlanAcknowledgedPayload,
                self._check_bundle_plan_acknowledged,
                self._write_audit_only,
            ),
            "bundle.checkpoint_recorded": ActionSpec(
                BundleCheckpointRecordedPayload,
                self._check_bundle_checkpoint_recorded,
                self._write_bundle_checkpoint_recorded,
            ),
            "bundle.superseded": ActionSpec(
                BundleSupersededPayload,
                self._check_bundle_superseded,
                self._write_bundle_superseded,
            ),
            "bundle.withdrawn": ActionSpec(
                BundleWithdrawnPayload,
                self._check_bundle_withdrawn,
                self._write_bundle_withdrawn,
            ),
            "bundle.claimed": ActionSpec(
                BundleClaimedPayload,
                self._check_bundle_claimed,
                self._write_bundle_claimed,
            ),
            "bundle.progress_noted": ActionSpec(
                BundleProgressNotedPayload,
                self._check_bundle_progress_noted,
                self._write_audit_only,
            ),
            "bundle.claim_renewed": ActionSpec(
                BundleClaimRenewedPayload,
                self._check_bundle_claim_renewed,
                self._write_bundle_claim_renewed,
            ),
            "bundle.claim_released": ActionSpec(
                BundleClaimReleasedPayload,
                self._check_bundle_claim_released,
                self._write_bundle_claim_released,
            ),
            "bundle.claim_stale": ActionSpec(
                BundleClaimStalePayload,
                self._check_bundle_claim_stale,
                self._write_bundle_claim_stale,
            ),
            # Phase 8: pull-applies-remote — local Task gets title/desc/status
            # rewritten from the remote payload after a non-conflict pull.
            "task.synced_from_remote": ActionSpec(
                TaskSyncedFromRemotePayload,
                self._check_task_synced_from_remote,
                self._write_task_synced_from_remote,
            ),
            "claim.created": ActionSpec(
                ClaimCreatedPayload,
                self._check_claim_created,
                self._write_claim_created,
            ),
            "claim.released": ActionSpec(
                ClaimReleasedPayload,
                self._check_claim_released,
                self._write_claim_released,
            ),
            "claim.renewed": ActionSpec(
                ClaimRenewedPayload,
                self._check_claim_renewed,
                self._write_claim_renewed,
            ),
            "claim.stale": ActionSpec(
                ClaimStalePayload, self._check_claim_stale, self._write_claim_stale
            ),
            "evidence.submitted": ActionSpec(
                EvidenceSubmittedPayload,
                self._check_evidence_submitted,
                self._write_evidence_submitted,
            ),
            "task.applied": ActionSpec(
                TaskAppliedPayload, self._check_task_applied, self._write_task_applied
            ),
            "file_changed": ActionSpec(
                FileChangedPayload, self._check_audit_only, self._write_audit_only
            ),
            # Phase 6: MCP submit_progress — audit-only, no SQLite mutation.
            "progress.noted": ActionSpec(
                ProgressNotedPayload,
                self._check_progress_noted,
                self._write_audit_only,
            ),
            "progress.attested": ActionSpec(
                ProgressAttestedPayload,
                self._check_progress_attested,
                self._write_progress_attested,
            ),
            # Phase 8: sync_mappings table — external-system mirroring.
            "sync_mapping.upserted": ActionSpec(
                SyncMappingUpsertedPayload,
                self._check_sync_mapping_upserted,
                self._write_sync_mapping_upserted,
            ),
            "sync_mapping.deleted": ActionSpec(
                SyncMappingDeletedPayload,
                self._check_sync_mapping_deleted,
                self._write_sync_mapping_deleted,
            ),
            # Phase 8 Wave 3: sync.* audit events (CLI sync surface). Every
            # one is an audit-only no-op; the JSONL row is the entire audit
            # record. State mutation flows through the `sync_mapping.upserted`
            # event above, kept separate so replay can rebuild the mappings
            # table without `sync.*` semantics.
            #
            # Phase 9 T3/T5: ``SyncAuditPayload`` is now a discriminated
            # union (TypeAlias), NOT a BaseModel subclass — calling
            # ``SyncAuditPayload.model_validate(...)`` from the dispatcher
            # raises ``AttributeError`` because ``types.UnionType`` has no
            # such classmethod. We dispatch each ``sync.*`` action against its
            # concrete subclass via ``ACTION_TO_PAYLOAD`` from ``payloads.py``
            # so every entry resolves to a real ``BaseModel`` class with a
            # working ``.model_validate``. This also tightens validation: each
            # subclass declares only the fields its action actually carries
            # (``extra='forbid'``), so malformed payloads fail fast at dispatch.
            **{
                action: ActionSpec(
                    model_cls, self._check_audit_only, self._write_audit_only
                )
                for action, model_cls in ACTION_TO_PAYLOAD.items()
            },
        }
        self._action_dispatch_cache = table
        return table

    # ------------------------------------------------------------------
    # Audit-only phases — shared by state.initialized, file_changed,
    # progress.noted, and every sync.* action. The JSONL row is the entire
    # audit record; there is no SQLite mutation. The check always proceeds and
    # the write is a no-op.
    # ------------------------------------------------------------------

    def _check_audit_only(
        self,
        conn: sqlite3.Connection,
        payload: BaseModel,
        event: EventDraft,
    ) -> None:
        """No-op check for audit-only actions — always proceeds.

        Payload validation (the model + ``extra='forbid'``) already ran in
        An audit-only action has no state precondition that
        could reject it, so this phase never raises.
        """
        _ = (conn, payload, event)

    @staticmethod
    def _check_progress_noted(
        conn: sqlite3.Connection,
        payload: ProgressNotedPayload,
        event: EventDraft,
    ) -> None:
        """Require exact owner continuity when a task currently has a claim."""
        if event.target_kind != "task" or event.target_id != payload.task_id:
            raise EventRejected("progress.noted: event target mismatch.")
        if event.actor != payload.actor:
            raise EventRejected("progress.noted: event actor mismatch.")
        row = conn.execute(
            "SELECT claimed_by FROM claims WHERE task_id = ? AND status = 'active' "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (payload.task_id,),
        ).fetchone()
        # Preserve the historical audit-note contract for unclaimed tasks. Once
        # a claim exists, however, only its exact persisted owner may report
        # lifecycle progress.
        if row is not None and row[0] != payload.actor:
            raise EventRejected(
                "progress.noted: only the exact active claim owner may record progress."
            )

    def _check_live_profiles(
        self, conn: sqlite3.Connection, action: str, payload: Any,
        prepared: dict[str, tuple[Task | None, int | None]],
    ) -> None:
        """Inspect the exact execution checkout at final live append, never replay."""
        for task_id, (original, revision) in prepared.items():
            task = self.get_task(task_id)
            if (
                (original is None or original.verification.profile is None)
                and (task is None or task.verification.profile is None)
            ):
                continue
            current_prd = conn.execute(
                "SELECT revision FROM prds WHERE id = ?", (task.prd_id if task else None,),
            ).fetchone()
            if task != original or current_prd is None or current_prd[0] != revision:
                raise EventRejected("verification profile refused: binding_mismatch")
            refusal = "verification profile refused: identity_unavailable"
            if self._project_root is None:
                raise EventRejected(refusal)
            if action in {"claim.created", "bundle.claimed"}:
                origin = payload
            else:
                claim_id = payload.claim_id if action == "evidence.submitted" else None
                if action == "task.applied":
                    evidence = conn.execute(
                        "SELECT claim_id FROM evidence WHERE id = ? AND task_id = ?",
                        (payload.review_attempt_id, task_id),
                    ).fetchone()
                    if evidence is not None:
                        claim_id = evidence[0]
                origin = self.get_claim(claim_id) if claim_id is not None else None
                if origin is None or origin.task_id != task_id:
                    raise EventRejected(refusal)
                if action == "evidence.submitted" and (
                    origin.status != ClaimStatus.active
                    or origin.released_at is not None
                    or origin.claimed_by != payload.submitted_by
                    or origin.lease_expires_at <= self._clock.now()
                ):
                    raise EventRejected(refusal)
            metadata = origin.git_metadata
            root_set = getattr(origin, "root_set", None)
            context = getattr(origin, "attestation_context", None)
            if (
                action == "claim.created" and context is not None
                and context.task_revision != task_snapshot_revision(task)
            ):
                raise EventRejected("verification profile refused: binding_mismatch")
            if root_set is not None:
                from anvil.roots.registry import _LIVE_APPEND_AUTH, root_set_claim_authorized

                if action == "claim.created":
                    authorization = _LIVE_APPEND_AUTH.get()
                    if (
                        not isinstance(authorization, tuple)
                        or not root_set_claim_authorized(root_set, authorization[1])
                    ):
                        raise EventRejected(refusal)
                primary = next(fact for fact in root_set.root_facts
                               if fact.root_id == root_set.primary_root_id)
                target = Path(primary.claim_worktree)
                baseline = primary.baseline_sha
                canonical = Path(primary.canonical_root)
                if primary.verification_commands != tuple(task.verification.commands):
                    raise EventRejected(refusal)
                if metadata is not None and (
                    Path(metadata.target_path) != target or metadata.claim_start_sha != baseline
                ):
                    raise EventRejected(refusal)
            elif metadata is not None:
                target = Path(metadata.target_path)
                canonical = Path(metadata.canonical_root)
                baseline = metadata.claim_start_sha
            else:
                raise EventRejected(refusal)
            from anvil.claims.progress_attestation import (
                ProgressAttestationError,
                inspect_local_repository,
            )
            from anvil.verification_profiles import ProfileError, require_profile_current

            try:
                project = self.get_project()
                if project is None or not target.is_absolute() or not canonical.is_absolute():
                    raise EventRejected(refusal)
                selected = inspect_local_repository(self._project_root, project_id=project.id)
                actual = inspect_local_repository(target, project_id=project.id)
                canonical_resolved = canonical.resolve(strict=True)
                if canonical_resolved == selected.common_dir:
                    # A repository initialized with --separate-git-dir records
                    # its separate Git directory as canonical_root, which is
                    # not itself a worktree.
                    recorded_common_dir = canonical_resolved
                else:
                    recorded_common_dir = inspect_local_repository(
                        canonical, project_id=project.id
                    ).common_dir
                if (
                    actual.root != target.resolve(strict=True)
                    or actual.common_dir != selected.common_dir
                    or recorded_common_dir != selected.common_dir
                    or (action in {"claim.created", "bundle.claimed"}
                        and actual.head_oid != baseline)
                    or (context is not None and actual.repository_id != context.repository_id)
                ):
                    raise EventRejected(refusal)
                require_profile_current(task.verification, target)
            except ProfileError as exc:
                raise EventRejected(f"verification profile refused: {exc.code}") from None
            except (ProgressAttestationError, OSError, RuntimeError, ValueError):
                raise EventRejected(refusal) from None

    def _check_timing_noted(
        self,
        conn: sqlite3.Connection,
        payload: ProgressNotedPayload,
        event: EventDraft,
    ) -> None:
        """Bind observations at the final live append boundary, never replay."""
        receipt = payload.timing
        assert receipt is not None
        attribution = receipt.attribution
        refusal = "progress.noted: timing ownership, binding or lifetime mismatch."
        row = conn.execute(
            "SELECT task_id, claimed_by, status, bundle_claim_id, generation, "
            "attestation_context, created_at, lease_expires_at, released_at "
            "FROM claims WHERE id = ?", (attribution.claim_id,),
        ).fetchone()
        project = conn.execute("SELECT id FROM projects LIMIT 1").fetchone()
        if (
            event.target_kind != "task" or event.target_id != payload.task_id
            or event.actor != payload.actor or payload.actor != attribution.claimed_by
            or payload.task_id != attribution.task_id or project is None
            or attribution.project_id != project[0] or row is None
            or row[0] != attribution.task_id or row[1] != attribution.claimed_by
            or row[2] != "active" or row[3] is not None
            or row[4] != attribution.generation or row[5] is None or row[8] is not None
        ):
            raise EventRejected(refusal)
        try:
            context = ClaimAttestationContext.model_validate(json.loads(row[5]))
            parse = datetime.datetime.fromisoformat
            created, expires = parse(row[6]), parse(row[7])
            noted = parse(payload.noted_at)
            start = parse(receipt.started_at)
            end = parse(receipt.ended_at) if receipt.ended_at is not None else None
            now = self._clock.now()
            if (
                any(getattr(context, field) != getattr(attribution, field) for field in (
                    "repository_id", "claim_start_sha", "prd_id", "prd_revision", "task_revision",
                ))
                or noted != event.timestamp or not created <= noted <= now < expires
                or not created <= start <= noted
                or (end is not None and not created <= end <= noted)
            ):
                raise EventRejected(refusal)
        except (TypeError, ValueError, json.JSONDecodeError):
            raise EventRejected(refusal) from None
        task = conn.execute("SELECT prd_id FROM tasks WHERE id = ?", (row[0],)).fetchone()
        prd = conn.execute("SELECT revision FROM prds WHERE id = ?", (context.prd_id,)).fetchone()
        if (
            task is None or task[0] != context.prd_id
            or prd is None or prd[0] != context.prd_revision
        ):
            raise EventRejected(refusal)

    @staticmethod
    def _progress_attestation_proof_is_valid(
        payload: ProgressAttestedPayload,
        *,
        require_configured_trust: bool = False,
    ) -> bool:
        """Recompute durable evidence identity and issuer cryptography.

        The live verifier owns Git/filesystem checks and configured trust-list
        membership. This pure check makes both append and replay independently
        reject altered semantic identities, projection fields, or signatures.
        """
        core = payload.evidence_core.model_dump(mode="json")
        signed_payload = payload.signed_payload.model_dump(mode="json")
        try:
            digest = domain_separated_sha256(
                _PROGRESS_SEMANTIC_DOMAIN,
                core,
                max_bytes=_PROGRESS_ATTESTATION_MAX_BYTES,
                max_nodes=canonical_node_budget_for_bytes(
                    _PROGRESS_ATTESTATION_MAX_BYTES
                ),
                max_string_bytes=_PROGRESS_ATTESTATION_MAX_BYTES,
            )
            signed_bytes = canonical_json_bytes(
                signed_payload,
                max_bytes=_PROGRESS_ATTESTATION_MAX_BYTES,
                max_nodes=canonical_node_budget_for_bytes(
                    _PROGRESS_ATTESTATION_MAX_BYTES
                ),
                max_string_bytes=_PROGRESS_ATTESTATION_MAX_BYTES,
            )
        except (CanonicalJsonRefusal, ValueError):
            return False
        if digest != payload.semantic_digest:
            return False

        flattened_match = (
            core["claim_id"] == payload.claim_id
            and core["task_id"] == payload.task_id
            and core["claimed_by"] == payload.claimed_by
            and core["generation"] == payload.generation
            and core["repository_id"] == payload.repository_id
            and core["claim_start_sha"] == payload.claim_start_sha
            and core["prd_id"] == payload.prd_id
            and core["prd_revision"] == payload.prd_revision
            and core["task_revision"] == payload.task_revision
            and core["kind"] == payload.kind
        )
        if not flattened_match:
            return False
        if payload.kind == "commit":
            if (
                payload.commit_sha != core["commit_sha"]
                or payload.changed_paths != [core["path"]]
                or payload.path is not None
                or payload.file_sha256 is not None
            ):
                return False
        elif (
            core["commit_sha"] != payload.claim_start_sha
            or payload.commit_sha is not None
            or payload.changed_paths
            or payload.path != core["path"]
            or payload.file_sha256 != core["file_sha256"]
        ):
            return False

        issuer = payload.issuer
        if payload.trust_mode == "claim_owner_self_attested":
            return issuer is None and payload.issuer_id is None
        if issuer is None or payload.issuer_id is None:
            return False
        try:
            genuine_id = signing.fingerprint(issuer.public_key)
        except ValueError:
            return False
        cryptographically_valid = (
            issuer.algorithm == "ed25519"
            and issuer.signer_id == payload.issuer_id == genuine_id
            and signing.verify(issuer.public_key, signed_bytes, issuer.signature)
        )
        if not cryptographically_valid or not require_configured_trust:
            return cryptographically_valid
        configured_path = os.environ.get("ANVIL_TRUST_LIST")
        trust_path = (
            Path(configured_path).expanduser()
            if configured_path
            else Path.home() / ".anvil" / "trust.txt"
        )
        return signing.is_trusted(
            issuer.public_key, signing.load_trust_list(trust_path)
        )

    @staticmethod
    def _progress_attestation_matches_claim(
        conn: sqlite3.Connection,
        payload: ProgressAttestedPayload,
        event: EventDraft | Event,
    ) -> bool:
        """Return whether persisted state exactly authorizes this attestation.

        This deliberately performs no Git or filesystem work.  The ingestion
        service proves external material before append; this projection guard
        binds that proof to authoritative lifecycle state and is replay-safe.
        """
        if (
            not SqliteBackend._progress_attestation_proof_is_valid(
                payload, require_configured_trust=True
            )
            or event.target_kind != "claim"
            or event.target_id != payload.claim_id
            or event.actor != payload.claimed_by
        ):
            return False
        row = conn.execute(
            "SELECT task_id, claimed_by, status, bundle_claim_id, generation, "
            "attestation_context, created_at, lease_expires_at, released_at "
            "FROM claims WHERE id = ?",
            (payload.claim_id,),
        ).fetchone()
        if (
            row is None
            or row[0] != payload.task_id
            or row[1] != payload.claimed_by
            or row[2] != "active"
            or row[3] is not None
            or int(row[4]) != payload.generation
            or row[5] is None
            or row[8] is not None
        ):
            return False
        try:
            context = ClaimAttestationContext.model_validate(json.loads(row[5]))
            created_at = datetime.datetime.fromisoformat(row[6].replace("Z", "+00:00"))
            attested_at = datetime.datetime.fromisoformat(
                payload.attested_at.replace("Z", "+00:00")
            )
            recorded_at = datetime.datetime.fromisoformat(
                payload.recorded_at.replace("Z", "+00:00")
            )
            lease_expires_at = datetime.datetime.fromisoformat(
                row[7].replace("Z", "+00:00")
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            return False
        if (
            context.repository_id != payload.repository_id
            or context.claim_start_sha != payload.claim_start_sha
            or context.prd_id != payload.prd_id
            or context.prd_revision != payload.prd_revision
            or context.task_revision != payload.task_revision
            or created_at > attested_at
            or attested_at > recorded_at
            or recorded_at != event.timestamp
            or recorded_at >= lease_expires_at
        ):
            return False
        current_prd = conn.execute(
            "SELECT revision FROM prds WHERE id = ?", (context.prd_id,)
        ).fetchone()
        if current_prd is None or int(current_prd[0]) != context.prd_revision:
            return False
        expected = {entry.path for entry in context.expected_paths}
        baseline = {entry.path: entry.baseline_sha256 for entry in context.expected_paths}
        core = payload.evidence_core
        project = conn.execute("SELECT id FROM projects LIMIT 1").fetchone()
        if (
            project is None
            or core.project_id != project[0]
            or core.path not in expected
            or core.prior_sha256 != baseline.get(core.path)
        ):
            return False
        if payload.kind == "commit":
            return payload.changed_paths == [core.path]
        return payload.path == core.path

    def _check_progress_attested(
        self,
        conn: sqlite3.Connection,
        payload: ProgressAttestedPayload,
        event: EventDraft,
    ) -> None:
        """Validate one non-stackable attestation against a fresh DB snapshot."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not self._progress_attestation_proof_is_valid(
                payload, require_configured_trust=True
            ):
                raise EventRejected(
                    "progress.attested: evidence digest, signature, or configured "
                    "issuer trust is invalid."
                )
            if not self._progress_attestation_matches_claim(conn, payload, event):
                raise EventRejected(
                    "progress.attested: exact active claim ownership or binding mismatch."
                )
            if conn.execute(
                "SELECT 1 FROM claim_progress_attestations "
                "WHERE semantic_digest = ?",
                (payload.semantic_digest,),
            ).fetchone() is not None:
                raise EventRejected(
                    "progress.attested: semantic digest was already recorded."
                )
            if conn.execute(
                "SELECT 1 FROM claim_progress_attestations "
                "WHERE claim_id = ? AND generation = ? AND collision_detected = 1",
                (payload.claim_id, payload.generation),
            ).fetchone() is not None:
                raise EventRejected(
                    "progress.attested: claim generation is quarantined."
                )
            if conn.execute(
                "SELECT 1 FROM claim_progress_attestations "
                "WHERE claim_id = ? AND generation = ? "
                "AND consumed_by_event_id IS NULL "
                "AND invalidated_by_event_id IS NULL AND collision_detected = 0",
                (payload.claim_id, payload.generation),
            ).fetchone() is not None:
                raise EventRejected(
                    "progress.attested: claim generation already has pending progress."
                )
        finally:
            conn.execute("COMMIT")

    def _write_progress_attested(
        self,
        conn: sqlite3.Connection,
        payload: ProgressAttestedPayload,
        event: Event,
    ) -> None:
        """Project an attestation once; quarantine divergent replay envelopes."""
        if not self._progress_attestation_proof_is_valid(
            payload, require_configured_trust=True
        ):
            raise EventRejected(
                "progress.attested: replay evidence digest, signature, or "
                "configured issuer trust is invalid."
            )
        existing = conn.execute(
            "SELECT accepted_event_id FROM claim_progress_attestations "
            "WHERE semantic_digest = ?",
            (payload.semantic_digest,),
        ).fetchone()
        if existing is not None:
            if existing[0] != event.id:
                conn.execute(
                    "UPDATE claim_progress_attestations "
                    "SET collision_detected = 1, "
                    "invalidated_by_event_id = COALESCE(invalidated_by_event_id, ?) "
                    "WHERE semantic_digest = ?",
                    (event.id, payload.semantic_digest),
                )
            return

        same_event = conn.execute(
            "SELECT semantic_digest FROM claim_progress_attestations "
            "WHERE accepted_event_id = ?",
            (event.id,),
        ).fetchone()
        if same_event is not None:
            conn.execute(
                "UPDATE claim_progress_attestations "
                "SET collision_detected = 1, "
                "invalidated_by_event_id = COALESCE(invalidated_by_event_id, ?) "
                "WHERE semantic_digest = ?",
                (event.id, same_event[0]),
            )
            return
        if not self._progress_attestation_matches_claim(conn, payload, event):
            return

        if conn.execute(
            "SELECT 1 FROM claim_progress_attestations "
            "WHERE claim_id = ? AND generation = ? AND collision_detected = 1",
            (payload.claim_id, payload.generation),
        ).fetchone() is not None:
            return

        pending = conn.execute(
            "SELECT semantic_digest FROM claim_progress_attestations "
            "WHERE claim_id = ? AND generation = ? "
            "AND consumed_by_event_id IS NULL "
            "AND invalidated_by_event_id IS NULL AND collision_detected = 0",
            (payload.claim_id, payload.generation),
        ).fetchone()
        if pending is not None:
            # Merged/replayed branches attempted to stack two independently
            # valid facts. Quarantine the generation rather than choose one.
            conn.execute(
                "UPDATE claim_progress_attestations "
                "SET collision_detected = 1, invalidated_by_event_id = ? "
                "WHERE semantic_digest = ?",
                (event.id, pending[0]),
            )
            return

        conn.execute(
            """INSERT INTO claim_progress_attestations
               (semantic_digest, accepted_event_id, envelope_id, claim_id, task_id,
                claimed_by, generation, repository_id, claim_start_sha, prd_id,
                prd_revision, task_revision, kind, commit_sha, changed_paths,
                path, file_sha256, attested_at, recorded_at, trust_mode, issuer_id,
                consumed_by_event_id, consumed_at, invalidated_by_event_id,
                collision_detected)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                       NULL, NULL, NULL, 0)""",
            (
                payload.semantic_digest,
                event.id,
                payload.envelope_id,
                payload.claim_id,
                payload.task_id,
                payload.claimed_by,
                payload.generation,
                payload.repository_id,
                payload.claim_start_sha,
                payload.prd_id,
                payload.prd_revision,
                payload.task_revision,
                payload.kind,
                payload.commit_sha,
                json.dumps(payload.changed_paths, separators=(",", ":")),
                payload.path,
                payload.file_sha256,
                payload.attested_at,
                payload.recorded_at,
                payload.trust_mode,
                payload.issuer_id,
            ),
        )

    def _write_audit_only(
        self,
        conn: sqlite3.Connection,
        payload: BaseModel,
        event: Event,
    ) -> None:
        """No-op write for audit-only actions — the event row is the record.

        Covers ``state.initialized``, ``file_changed``, ``progress.noted`` and
        every ``sync.*`` action. The events-table INSERT + JSONL line (written
        by the caller) are the entire audit trail; no domain table is touched.
        """
        _ = (conn, payload, event)

    def _check_project_created(
        self,
        conn: sqlite3.Connection,
        payload: ProjectCreatedPayload,
        event: EventDraft,
    ) -> None:
        """No validation gate — project.created is an idempotent upsert."""
        _ = (conn, payload, event)

    def _write_project_created(
        self,
        conn: sqlite3.Connection,
        payload: ProjectCreatedPayload,
        event: Event,
    ) -> None:
        """Insert or replace the project row from the event payload."""
        _ = event
        project = Project.model_validate(payload.model_dump(mode="json"))
        data = project.model_dump(mode="json")
        conn.execute(
            """
            INSERT OR REPLACE INTO projects
                (id, name, description, created_at, updated_at)
            VALUES
                (:id, :name, :description, :created_at, :updated_at)
            """,
            data,
        )

    # ------------------------------------------------------------------
    # Phase 3 handlers
    # ------------------------------------------------------------------

    def _check_prd_parsed(
        self,
        conn: sqlite3.Connection,
        payload: PrdParsedPayload,
        event: EventDraft,
    ) -> None:
        """Validate every Requirement payload before any write.

        Was a validation guard inside the old handler (``raise
        TransactionAborted`` on an invalid Requirement); now rejects up front.
        """
        _ = event
        if payload.status != "draft":
            raise EventRejected(
                "prd.parsed: first parse status must be draft; "
                "review and approval require lineage-bound lifecycle events"
            )
        if payload.expected_absent is True:
            existing = conn.execute(
                "SELECT 1 FROM prds WHERE id = ?", (payload.prd_id,)
            ).fetchone()
            if existing is not None:
                raise EventRejected(
                    "prd.parsed: PRD was created after the first parse was "
                    f"prepared (prd_id {_redacted_identifier(payload.prd_id)}); "
                    "re-parse against "
                    "current state"
                )
        self._validate_prd_material_binding(
            payload,
            current=payload.expected_absent is True,
        )
        requirements = self._validate_requirement_payloads(
            payload.requirements,
            action="prd.parsed",
        )
        self._validate_prd_assumptions(
            payload.assumptions,
            {requirement.id for requirement in requirements},
            action="prd.parsed",
        )

    @staticmethod
    def _validate_requirement_payloads(
        raw_requirements: Iterable[Any],
        *,
        action: str,
    ) -> list[Requirement]:
        """Validate requirement payloads once and retain canonical models."""
        requirements: list[Requirement] = []
        for req_data in raw_requirements:
            try:
                requirements.append(Requirement.model_validate(req_data))
            except Exception as exc:
                raise EventRejected(
                    f"{action}: invalid Requirement in payload: {exc}"
                ) from exc
        return requirements

    @staticmethod
    def _validate_prd_assumptions(
        assumptions: list[PRDAssumption],
        requirement_ids: set[str],
        *,
        action: str,
    ) -> None:
        """Validate typed assumptions without changing legacy event semantics."""
        seen: set[str] = set()
        for assumption in assumptions:
            if assumption.id in seen:
                raise EventRejected(
                    f"{action}: duplicate assumption id {assumption.id!r}"
                )
            seen.add(assumption.id)
            unknown = sorted(set(assumption.requirement_ids) - requirement_ids)
            if unknown:
                raise EventRejected(
                    f"{action}: assumption {assumption.id!r} references unknown "
                    f"requirement(s): {', '.join(unknown)}"
                )

    def _write_prd_parsed(
        self,
        conn: sqlite3.Connection,
        payload: PrdParsedPayload,
        event: Event,
    ) -> None:
        """Create a current PRD, or replay a legacy destructive refresh.

        Payload fields (all required):
            project_id (str)  — FK into projects table
            status (str)      — PRDStatus value (default 'draft' if absent)
            summary (str)
            goals (list[str])
            non_goals (list[str])
            requirements (list[dict]) — each is a Requirement payload
            acceptance_criteria (list[str])
            risks (list[str])
            open_questions (list[str])

        The ``requirements`` list in the PRD payload contains full Requirement
        dicts.  The top-level ``prds.requirements`` column stores only the list
        of requirement IDs (FK-style); the actual Requirement rows live in the
        ``requirements`` table.

        Legacy payloads omit ``expected_absent`` and retain their historical
        destructive semantics: old Requirement rows are deleted and replaced
        with the new set inside a SAVEPOINT. Current payloads are guarded
        create-if-absent facts, so the same body populates a previously absent
        partition exactly once.

        Each Requirement was already validated by ``_check_prd_parsed``; the
        ``model_validate`` calls here are an infallible rebuild.
        """
        material_sha256 = self._resolved_prd_material_sha256(
            payload,
            current=payload.expected_absent is True,
        )
        # New first-parse events are create-if-absent facts. Live appends are
        # rejected by _check_prd_parsed when the producer's absence snapshot is
        # stale. Replay intentionally skips checks, so make the write itself
        # first-writer-wins as well: a union-merged competing first parse must
        # not destructively replace a PRD (or an approval) that HLC order has
        # already projected. Legacy events omit expected_absent and retain the
        # historical destructive-refresh behaviour byte-for-byte.
        if payload.expected_absent is True:
            existing = conn.execute(
                "SELECT 1 FROM prds WHERE id = ?", (payload.prd_id,)
            ).fetchone()
            if existing is not None:
                return
        project_id: str = payload.project_id
        summary: str = payload.summary
        # A parse establishes content, never lifecycle authority. Historical
        # payloads could spell reviewed/approved here, but schema-v21 migration
        # deliberately demotes projections without exact review lineage. Apply
        # the same rule during empty replay so recovery cannot manufacture an
        # approval that no prd.reviewed/prd.approved event established.
        status = "draft"
        goals = payload.goals
        non_goals = payload.non_goals
        requirements_raw: list[Any] = payload.requirements
        acceptance_criteria = payload.acceptance_criteria
        risks = payload.risks
        open_questions = payload.open_questions
        assumptions = [
            assumption.model_dump(mode="json")
            for assumption in payload.assumptions
        ]

        # The payload-level prd_id is the authoritative partition this parse
        # writes into (DEFAULT_PRD_ID='default' for a pre-v7 replay or a
        # single-PRD project). Requirement rows are stamped with it so a
        # per-PRD re-parse clears and rewrites only its own partition.
        prd_id: str = payload.prd_id

        source_values = self._prd_source_projection_values(payload)

        requirement_objects: list[Requirement] = [
            Requirement.model_validate(req_data) for req_data in requirements_raw
        ]
        requirement_ids = [r.id for r in requirement_objects]

        # Upsert the PRD row keyed on ``id`` = ``prd_id`` (BUG 001). Under the v7
        # single-column PK (``id TEXT PRIMARY KEY DEFAULT 'default'``) a bare
        # INSERT OR REPLACE that omitted id/is_default/created_at/updated_at
        # would collide on the migrated ``id='default'`` row and, being a
        # DELETE+INSERT, reset is_default 1→0 and wipe created_at/updated_at —
        # destroying the v7 migration's COALESCE backfill and the
        # ux_prds_default invariant on the first re-parse. Use an explicit UPSERT
        # that writes ONLY the v6 content columns on conflict, preserving
        # is_default / created_at / the identity columns of the existing row.
        #
        # For a pre-v7 replay the payload defaults (prd_id='default',
        # is_default=True, title='', target_version/target_tag=None) reproduce
        # the prior literal INSERT byte-for-byte, so the golden is unchanged.
        #
        # ``now`` comes from the event timestamp (the backend's injected clock
        # source — see the many ``event.timestamp.isoformat()`` write handlers)
        # so replay is deterministic; we never call datetime.now() directly.
        now = event.timestamp.isoformat()
        conn.execute(
            """
            INSERT INTO prds
                (id, project_id, title, status, summary, goals, non_goals,
                 requirements, acceptance_criteria, risks, open_questions,
                 assumptions,
                 last_reviewed_at, last_reviewed_by,
                 target_version, target_tag,
                 is_default, revision,
                 source_bytes, source_sha256, source_size_bytes,
                 source_encoding, source_revision, provenance_state,
                 content_available, material_sha256, content_event_id,
                 lifecycle_revision, lifecycle_source_sha256,
                 lifecycle_material_sha256, lifecycle_content_event_id,
                 review_event_id, created_at, updated_at)
            VALUES
                (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, 1,
                 ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, NULL, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                project_id = excluded.project_id,
                title = excluded.title,
                status = excluded.status,
                summary = excluded.summary,
                goals = excluded.goals,
                non_goals = excluded.non_goals,
                requirements = excluded.requirements,
                acceptance_criteria = excluded.acceptance_criteria,
                risks = excluded.risks,
                open_questions = excluded.open_questions,
                assumptions = excluded.assumptions,
                last_reviewed_at = excluded.last_reviewed_at,
                last_reviewed_by = excluded.last_reviewed_by,
                target_version = excluded.target_version,
                target_tag = excluded.target_tag,
                source_bytes = excluded.source_bytes,
                source_sha256 = excluded.source_sha256,
                source_size_bytes = excluded.source_size_bytes,
                source_encoding = excluded.source_encoding,
                source_revision = excluded.source_revision,
                provenance_state = excluded.provenance_state,
                content_available = excluded.content_available,
                material_sha256 = excluded.material_sha256,
                content_event_id = excluded.content_event_id,
                lifecycle_revision = excluded.lifecycle_revision,
                lifecycle_source_sha256 = excluded.lifecycle_source_sha256,
                lifecycle_material_sha256 = excluded.lifecycle_material_sha256,
                lifecycle_content_event_id = excluded.lifecycle_content_event_id,
                review_event_id = excluded.review_event_id,
                updated_at = excluded.updated_at
            """,
            (
                prd_id,
                project_id,
                payload.title,
                status,
                summary,
                json.dumps(goals),
                json.dumps(non_goals),
                json.dumps(requirement_ids),
                json.dumps(acceptance_criteria),
                json.dumps(risks),
                json.dumps(open_questions),
                json.dumps(assumptions),
                payload.target_version,
                payload.target_tag,
                1 if payload.is_default else 0,
                *source_values,
                material_sha256,
                event.id,
                now,
                now,
            ),
        )

        # Destructive re-parse of requirements, SCOPED to this PRD's partition —
        # use SAVEPOINT so failure is atomic within the outer transaction. The
        # scoped DELETE (WHERE prd_id = ?) clears only this PRD's requirements so
        # a per-PRD re-parse never wipes another partition; the default PRD
        # clears exactly 'default'. (Pre-v7 replay: prd_id='default', so the
        # WHERE matches every row the prior unscoped DELETE removed.)
        conn.execute("SAVEPOINT prd_requirements_replace")
        try:
            conn.execute(
                "DELETE FROM requirements WHERE prd_id = ?", (prd_id,)
            )
            for req in requirement_objects:
                conn.execute(
                    """
                    INSERT INTO requirements
                        (id, prd_id, prd_section, text, source_paragraph, derived)
                    VALUES
                        (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        req.id,
                        prd_id,
                        req.prd_section,
                        req.text,
                        req.source_paragraph,
                        1 if req.derived else 0,
                    ),
                )
        except Exception:
            conn.execute("ROLLBACK TO prd_requirements_replace")
            conn.execute("RELEASE prd_requirements_replace")
            raise
        conn.execute("RELEASE prd_requirements_replace")

    @staticmethod
    def _resolved_prd_material_sha256(
        payload: PrdParsedPayload | PrdRevisedPayload,
        *,
        current: bool,
    ) -> str | None:
        """Return validated or replay-derived exact PRD material identity.

        Current v21 producers must supply the digest. Historical v18-v20
        content events can carry complete exact-source provenance without the
        later material field; derive it deterministically during replay so an
        empty rebuild matches the v20→v21 migration.
        """
        if payload.material_sha256 is None:
            if current:
                raise ValueError("current PRD content event requires a material digest")
            if payload.provenance_state != "available":
                return None
        if payload.source_text is None or payload.source_sha256 is None:
            raise ValueError("material digest requires available exact PRD source")
        from types import SimpleNamespace

        from anvil.planning.prd_persistence import material_content_sha256

        source_bytes = payload.source_text.encode("utf-8", errors="strict")
        actual = material_content_sha256(
            SimpleNamespace(
                source_bytes=source_bytes,
                markdown=payload.source_text,
                source_sha256=payload.source_sha256,
                source_size_bytes=len(source_bytes),
                source_encoding="utf-8",
            ),
            payload.title,
        )
        if payload.material_sha256 is not None and actual != payload.material_sha256:
            raise ValueError("PRD material digest does not match exact source bytes")
        return actual

    @staticmethod
    def _validate_prd_material_binding(
        payload: PrdParsedPayload | PrdRevisedPayload,
        *,
        current: bool,
    ) -> None:
        """Recompute exact material identity in both live and replay checks."""
        SqliteBackend._resolved_prd_material_sha256(payload, current=current)

    @staticmethod
    def _prd_source_projection_values(
        payload: PrdParsedPayload | PrdRevisedPayload,
    ) -> tuple[bytes | None, str | None, int | None, str | None, int | None, str, int]:
        """Return the complete validated source tuple for one PRD row."""
        if payload.provenance_state == "legacy_unbound":
            return (None, None, None, None, None, "legacy_unbound", 0)
        # Payload validation has already proved this is present, strict UTF-8,
        # within the fixed bound, and digest/size/revision consistent.
        assert payload.source_text is not None
        return (
            payload.source_text.encode("utf-8", errors="strict"),
            payload.source_sha256,
            payload.source_size_bytes,
            payload.source_encoding,
            payload.source_revision,
            "available",
            1,
        )

    def _check_prd_revised(
        self,
        conn: sqlite3.Connection,
        payload: PrdRevisedPayload,
        event: EventDraft,
    ) -> None:
        """Validate a prd.revised before any write.

        Gates, all up front (no partial state):

        1. ``revision`` must be exactly ``current + 1`` — the per-PRD revision
           counter is a strict monotonic +1 sequence, so a stale or skipped
           revision (e.g. two agents revising the same PRD off the same base)
           is rejected rather than silently mis-stamping lineage. The target
           PRD must exist; revising an unknown ``prd_id`` is rejected.
        2. When ``expected_status`` is present, it must match both the status
           carried by the event and the current row. This lifecycle CAS catches
           review/approval drift that cannot be detected by revision alone.
           ``None`` is accepted for replay compatibility with historical events.
        3. Every requirement dict in the added / superseded / unchanged diff
           lists must be a valid Requirement (mirrors ``_check_prd_parsed``).
        4. The diff must match the on-disk live set so the write applies
           cleanly and the status-demotion rule keys off a REAL change:
           - every ``requirements_superseded`` / ``requirements_unchanged`` id
             must currently be live (``revision_superseded IS NULL``) in this
             PRD's partition — superseding/carrying an id that is missing or
             already retired is rejected (it would otherwise UPDATE 0 rows yet
             still demote status / claim to carry an edit forward);
           - every ``requirements_added`` id must NOT already exist in this
             partition (live OR superseded). The requirements PK is the single
             ``id`` column, so a re-added id would otherwise collide — destroying
             the existing lineage row (INSERT OR REPLACE) or raising mid-write
             (plain INSERT). Rejecting up front keeps lineage append-only.
        """
        _ = event
        self._validate_prd_material_binding(
            payload,
            current=payload.lineage_version == 1,
        )
        row = conn.execute(
            "SELECT revision, status, source_sha256, material_sha256, "
            "content_event_id, lifecycle_revision, lifecycle_source_sha256, "
            "lifecycle_material_sha256, lifecycle_content_event_id "
            "FROM prds WHERE id = ?",
            (payload.prd_id,),
        ).fetchone()
        if row is None:
            raise EventRejected(
                f"prd.revised: unknown prd_id {payload.prd_id!r} — cannot revise "
                "a PRD that does not exist"
            )
        current = int(row[0])
        if payload.revision != current + 1:
            raise EventRejected(
                f"prd.revised: revision {payload.revision} is not current+1 "
                f"(current revision is {current}, expected {current + 1})"
            )
        current_status = str(row[1])
        if row[4] is not None:
            content = conn.execute(
                "SELECT payload_json FROM events WHERE id = ?", (row[4],)
            ).fetchone()
            previous_bindings = (
                json.loads(content[0]).get("profile_bindings") if content is not None else None
            )
            if previous_bindings is not None:
                if payload.profile_bindings is None:
                    raise EventRejected("prd.revised: frozen profile bindings must be explicit.")
                for binding in payload.profile_bindings.values():
                    if any(
                        previous["reference"] == binding.reference.model_dump(mode="json")
                        and previous != binding.model_dump(mode="json")
                        for previous in previous_bindings.values()
                    ):
                        raise EventRejected(
                            "prd.revised: unchanged profile reference cannot rebind."
                        )
        if (
            payload.expected_status is not None
            and payload.status != payload.expected_status
        ):
            raise EventRejected(
                "prd.revised: payload status must match expected_status for "
                f"lifecycle CAS (status {payload.status!r}, expected_status "
                f"{payload.expected_status!r})"
            )
        if (
            payload.expected_status is not None
            and payload.expected_status != current_status
        ):
            raise EventRejected(
                "prd.revised: lifecycle status changed after the revision was "
                f"prepared (observed {payload.expected_status!r}, current "
                f"{current_status!r}); re-parse against current state"
            )
        if payload.lineage_version == 1:
            parent = (
                payload.parent_revision,
                payload.parent_source_sha256,
                payload.parent_material_sha256,
                payload.parent_content_event_id,
            )
            current_parent = (int(row[0]), row[2], row[3], row[4])
            if parent != current_parent:
                raise EventRejected(
                    "prd.revised: causal parent changed after the revision was prepared"
                )
            expected_lifecycle = (
                payload.expected_lifecycle_revision,
                payload.expected_lifecycle_source_sha256,
                payload.expected_lifecycle_material_sha256,
                payload.expected_lifecycle_content_event_id,
            )
            current_lifecycle = (row[5], row[6], row[7], row[8])
            if expected_lifecycle != current_lifecycle:
                raise EventRejected(
                    "prd.revised: lifecycle binding changed after the revision was prepared"
                )
        requirements_added = self._validate_requirement_payloads(
            payload.requirements_added,
            action="prd.revised",
        )
        requirements_superseded = self._validate_requirement_payloads(
            payload.requirements_superseded,
            action="prd.revised",
        )
        requirements_unchanged = self._validate_requirement_payloads(
            payload.requirements_unchanged,
            action="prd.revised",
        )
        revised_requirement_ids = {
            requirement.id
            for requirement in (*requirements_added, *requirements_unchanged)
        }
        self._validate_prd_assumptions(
            payload.assumptions,
            revised_requirement_ids,
            action="prd.revised",
        )

        # Snapshot this PRD's partition: which ids exist at all, and which are
        # currently live. The diff is validated against these so the write path
        # is a pure, total application (no 0-row UPDATEs, no PK collisions).
        all_ids = {
            r[0]
            for r in conn.execute(
                "SELECT id FROM requirements WHERE prd_id = ?", (payload.prd_id,)
            ).fetchall()
        }
        live_ids = {
            r[0]
            for r in conn.execute(
                "SELECT id FROM requirements "
                "WHERE prd_id = ? AND revision_superseded IS NULL",
                (payload.prd_id,),
            ).fetchall()
        }
        for requirement in requirements_superseded:
            rid = requirement.id
            if rid not in live_ids:
                raise EventRejected(
                    f"prd.revised: cannot supersede requirement {rid!r} — it is "
                    "not currently live in this PRD (missing or already "
                    "superseded)"
                )
        for requirement in requirements_unchanged:
            rid = requirement.id
            if rid not in live_ids:
                raise EventRejected(
                    f"prd.revised: requirements_unchanged names {rid!r}, which is "
                    "not currently live in this PRD — cannot carry it forward"
                )
        for requirement in requirements_added:
            rid = requirement.id
            if rid in all_ids:
                raise EventRejected(
                    f"prd.revised: cannot add requirement {rid!r} — that id "
                    "already exists in this PRD (re-adding a retired id would "
                    "destroy its lineage row); use a fresh id"
                )

    def _write_prd_revised(
        self,
        conn: sqlite3.Connection,
        payload: PrdRevisedPayload,
        event: Event,
    ) -> None:
        """Apply a non-destructive, amend-aware PRD revision.

        Unlike ``prd.parsed`` (which DELETEs and re-inserts every requirement),
        ``prd.revised`` NEVER deletes a requirement row — the requirements table
        is the append-only lineage of the PRD:

        - UPDATE the prds scalar columns from the payload and bump ``revision``
          to the new revision number.
        - For each requirement in ``requirements_superseded``: stamp
          ``revision_superseded = <new revision>`` on the existing row. The row
          stays in the table (it drops out of the live set — see
          ``list_requirements`` — but its lineage survives replay).
        - For each requirement in ``requirements_added``: INSERT a new row with
          ``revision_introduced = <new revision>`` and ``revision_superseded``
          NULL (live). ``_check_prd_revised`` has already rejected any added id
          that collides with an existing row, so a plain INSERT is safe and
          NEVER overwrites a lineage row (a re-added id would destroy the
          retired row's history — see the handler's append-only contract).
        - For each requirement in ``requirements_unchanged``: UPDATE the live
          carried-forward row's editable fields in place (text / prd_section /
          source_paragraph / derived). The id, prd_id and lineage stamps are
          untouched. This lets a revision edit a requirement it is carrying
          forward; without it the field is dead and the edit is silently lost.
        - Status-demotion rule: a revision that supersedes/removes any
          requirement or changes a recorded assumption demotes an approved PRD
          back to ``draft``. Assumption changes alter the reviewed product
          contract even when the requirement diff is otherwise empty.

        The whole body runs inside a SAVEPOINT so a failure mid-revision leaves
        no partial state within the outer transaction.
        """
        material_sha256 = self._resolved_prd_material_sha256(
            payload,
            current=payload.lineage_version == 1,
        )
        prd_id: str = payload.prd_id
        new_revision: int = payload.revision
        source_values = self._prd_source_projection_values(payload)

        superseded_objects = [
            Requirement.model_validate(r) for r in payload.requirements_superseded
        ]
        added_objects = [
            Requirement.model_validate(r) for r in payload.requirements_added
        ]
        unchanged_objects = [
            Requirement.model_validate(r) for r in payload.requirements_unchanged
        ]

        current_assumptions_row = conn.execute(
            "SELECT assumptions, status, source_sha256, material_sha256, "
            "content_event_id, lifecycle_revision, lifecycle_source_sha256, "
            "lifecycle_material_sha256, lifecycle_content_event_id, review_event_id "
            "FROM prds WHERE id = ?",
            (prd_id,),
        ).fetchone()
        current_assumptions = (
            json.loads(current_assumptions_row[0])
            if current_assumptions_row is not None
            else []
        )
        revised_assumptions = [
            assumption.model_dump(mode="json") for assumption in payload.assumptions
        ]

        # Superseding/removing a requirement or changing an assumption is a
        # material product-contract change, so an approved PRD drops to draft.
        #
        # For a CURRENT revision event, a non-material edit is monotonic across
        # git union replay: review/approval events may sort before or after the
        # revision even when the two branches observed the same parent. Taking
        # the furthest lifecycle state already projected prevents a title-only
        # revision prepared from draft/reviewed from regressing an approval.
        # Legacy events (expected_status=None) keep their old payload-authority
        # semantics exactly, including historical demotions.
        if payload.lineage_version == 1:
            material_change = material_sha256 != current_assumptions_row[3]
        else:
            material_change = bool(
                superseded_objects or revised_assumptions != current_assumptions
            )
        status = payload.status
        lifecycle_values: tuple[Any, Any, Any, Any] = (None, None, None, None)
        review_event_id: str | None = None
        if material_change:
            status = "draft"
        elif payload.lineage_version is None and status in {"reviewed", "approved"}:
            # Schema-v21 lifecycle authority is exact content lineage. A
            # historical revision without that lineage cannot re-author a
            # lifecycle state that migration deliberately demotes. Apply the
            # same conservative rule during live compatibility calls and
            # replay so in-place upgrade and rebuild remain identical.
            status = "draft"
        elif payload.lineage_version == 1 and current_assumptions_row is not None:
            current_status = str(current_assumptions_row[1])
            parent_binding = (
                int(payload.parent_revision or 0),
                payload.parent_source_sha256,
                payload.parent_material_sha256,
                payload.parent_content_event_id,
            )
            current_lifecycle = (
                current_assumptions_row[5],
                current_assumptions_row[6],
                current_assumptions_row[7],
                current_assumptions_row[8],
            )
            if current_status in {"reviewed", "approved"} and (
                current_lifecycle == parent_binding
            ):
                status = current_status
                lifecycle_values = (
                    payload.revision,
                    payload.source_sha256,
                    material_sha256,
                    event.id,
                )
                review_event_id = current_assumptions_row[9]
            else:
                status = "draft"
        elif payload.expected_status is not None and current_assumptions_row is not None:
            current_status = str(current_assumptions_row[1])
            lifecycle_rank = {"draft": 0, "reviewed": 1, "approved": 2}
            if lifecycle_rank.get(current_status, -1) > lifecycle_rank.get(status, -1):
                status = current_status

        now = event.timestamp.isoformat()

        conn.execute("SAVEPOINT prd_revised")
        try:
            # UPDATE the scalar PRD columns and bump the revision counter. We do
            # NOT touch id / is_default / created_at — a revision targets an
            # EXISTING row and must preserve its identity and the
            # ux_prds_default invariant (see PrdRevisedPayload.is_default).
            conn.execute(
                """
                UPDATE prds
                   SET project_id = ?,
                       title = ?,
                       status = ?,
                       summary = ?,
                       goals = ?,
                       non_goals = ?,
                       acceptance_criteria = ?,
                       risks = ?,
                       open_questions = ?,
                       assumptions = ?,
                       target_version = ?,
                       target_tag = ?,
                       revision = ?,
                       source_bytes = ?,
                       source_sha256 = ?,
                       source_size_bytes = ?,
                       source_encoding = ?,
                       source_revision = ?,
                       provenance_state = ?,
                       content_available = ?,
                       material_sha256 = ?,
                       content_event_id = ?,
                       lifecycle_revision = ?,
                       lifecycle_source_sha256 = ?,
                       lifecycle_material_sha256 = ?,
                       lifecycle_content_event_id = ?,
                       review_event_id = ?,
                       updated_at = ?
                 WHERE id = ?
                """,
                (
                    payload.project_id,
                    payload.title,
                    status,
                    payload.summary,
                    json.dumps(payload.goals),
                    json.dumps(payload.non_goals),
                    json.dumps(payload.acceptance_criteria),
                    json.dumps(payload.risks),
                    json.dumps(payload.open_questions),
                    json.dumps(revised_assumptions),
                    payload.target_version,
                    payload.target_tag,
                    new_revision,
                    *source_values,
                    material_sha256,
                    event.id,
                    *lifecycle_values,
                    review_event_id,
                    now,
                    prd_id,
                ),
            )

            # Supersede retired requirements in place — NEVER DELETE. Stamp the
            # revision that retired them; scoped to this PRD's partition and to
            # rows still live so a re-stamp is idempotent.
            for req in superseded_objects:
                conn.execute(
                    """
                    UPDATE requirements
                       SET revision_superseded = ?
                     WHERE id = ? AND prd_id = ?
                       AND revision_superseded IS NULL
                    """,
                    (new_revision, req.id, prd_id),
                )

            # Apply any edits carried in requirements_unchanged onto the live
            # rows in place. _check_prd_revised guarantees each id is currently
            # live, so this UPDATE always targets exactly one row; the lineage
            # stamps and id/prd_id are untouched. Without this the field is dead
            # and an edit on a carried-forward requirement is silently dropped.
            for req in unchanged_objects:
                conn.execute(
                    """
                    UPDATE requirements
                       SET prd_section = ?,
                           text = ?,
                           source_paragraph = ?,
                           derived = ?
                     WHERE id = ? AND prd_id = ?
                       AND revision_superseded IS NULL
                    """,
                    (
                        req.prd_section,
                        req.text,
                        req.source_paragraph,
                        1 if req.derived else 0,
                        req.id,
                        prd_id,
                    ),
                )

            # Insert the requirements new in this revision, stamped with the
            # revision they were introduced at and live (revision_superseded
            # NULL). Plain INSERT — _check_prd_revised has rejected any added id
            # that collides with an existing (live or superseded) row, so this
            # never overwrites a lineage row.
            for req in added_objects:
                conn.execute(
                    """
                    INSERT INTO requirements
                        (id, prd_id, prd_section, text, source_paragraph,
                         derived, revision_introduced, revision_superseded)
                    VALUES
                        (?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        req.id,
                        prd_id,
                        req.prd_section,
                        req.text,
                        req.source_paragraph,
                        1 if req.derived else 0,
                        new_revision,
                    ),
                )

            # Refresh the prds.requirements FK list to the live set in stable id
            # order so it mirrors the requirements actually current after this
            # revision (added + carried-forward, minus superseded).
            live_ids = [
                r[0]
                for r in conn.execute(
                    "SELECT id FROM requirements "
                    "WHERE prd_id = ? AND revision_superseded IS NULL "
                    "ORDER BY id ASC",
                    (prd_id,),
                ).fetchall()
            ]
            conn.execute(
                "UPDATE prds SET requirements = ? WHERE id = ?",
                (json.dumps(live_ids), prd_id),
            )
        except Exception:
            conn.execute("ROLLBACK TO prd_revised")
            conn.execute("RELEASE prd_revised")
            raise
        conn.execute("RELEASE prd_revised")

    def _check_prd_reviewed(
        self,
        conn: sqlite3.Connection,
        payload: PrdReviewedPayload,
        event: EventDraft,
    ) -> None:
        """Bind current review events to the observed PRD content revision."""
        _ = event
        if payload.expected_revision is None and payload.expected_status is None:
            return
        row = conn.execute(
            "SELECT revision, status, source_sha256, material_sha256, "
            "content_event_id FROM prds WHERE id = ?",
            (payload.prd_id,),
        ).fetchone()
        if payload.expected_revision is not None and (
            row is None or int(row[0]) != payload.expected_revision
        ):
            current = "absent" if row is None else str(row[0])
            raise EventRejected(
                "prd.reviewed: PRD content changed after review was prepared "
                f"(observed revision {payload.expected_revision}, current {current})"
            )
        if (
            payload.expected_status is not None
            and (row is None or str(row[1]) != payload.expected_status)
        ):
            current_status = "absent" if row is None else str(row[1])
            raise EventRejected(
                "prd.reviewed: PRD lifecycle changed after review was prepared "
                f"(observed status {payload.expected_status!r}, "
                f"current {current_status!r})"
            )
        if payload.binding_version == 1 and (
            row is None
            or (row[2], row[3], row[4])
            != (
                payload.source_sha256,
                payload.material_sha256,
                payload.content_event_id,
            )
        ):
            raise EventRejected(
                "prd.reviewed: exact PRD content binding changed after review was prepared"
            )

    def _write_prd_reviewed(
        self,
        conn: sqlite3.Connection,
        payload: PrdReviewedPayload,
        event: Event,
    ) -> None:
        """Mark PRD as reviewed.

        Payload fields:
            project_id (str) — required (scopes the UPDATE so multi-PRD
                              setups in future phases don't co-mutate)
            reviewer (str)   — required
            notes (str | None) — optional

        We deliberately do NOT insert into the reviews table here. The
        prds.status column transitioning draft → reviewed is its own audit
        record. The reviews table is reserved for outcome-bearing review
        decisions (approve, reject, needs_changes). Recording prd.reviewed
        as decision='approve' would make it indistinguishable from a real
        approval and cause false positives for any downstream code (e.g.,
        the Phase 4 claims manager) that queries
        `reviews WHERE decision='approve'` to determine approval state.
        """
        project_id: str = payload.project_id
        prd_id: str = payload.prd_id
        reviewer: str = payload.reviewer
        timestamp: str = event.timestamp.isoformat()

        if payload.binding_version is None:
            conn.execute(
                "UPDATE prds SET status = 'draft', last_reviewed_at = NULL, "
                "last_reviewed_by = NULL, lifecycle_revision = NULL, "
                "lifecycle_source_sha256 = NULL, "
                "lifecycle_material_sha256 = NULL, "
                "lifecycle_content_event_id = NULL, review_event_id = NULL "
                "WHERE project_id = ? AND id = ?",
                (project_id, prd_id),
            )
            return

        # Scope to project_id AND id so a multi-PRD project mutates only the
        # named PRD. Pre-v7 replay: prd_id='default' matches the single migrated
        # row, so the result is byte-identical to the old project_id-only UPDATE.
        status_clause = (
            "" if payload.expected_status is None else " AND status = ?"
        )
        lifecycle_values = (
            (
                payload.expected_revision,
                payload.source_sha256,
                payload.material_sha256,
                payload.content_event_id,
                event.id,
            )
            if payload.binding_version == 1
            else (None, None, None, None, None)
        )
        parameters: tuple[Any, ...] = (
            timestamp,
            reviewer,
            *lifecycle_values,
            timestamp,
            project_id,
            prd_id,
        )
        if payload.expected_status is not None:
            parameters += (payload.expected_status,)
        conn.execute(
            """
            UPDATE prds
               SET status = 'reviewed',
                   last_reviewed_at = ?,
                   last_reviewed_by = ?,
                   lifecycle_revision = ?,
                   lifecycle_source_sha256 = ?,
                   lifecycle_material_sha256 = ?,
                   lifecycle_content_event_id = ?,
                   review_event_id = ?,
                   updated_at = ?
             WHERE project_id = ? AND id = ?
            """ + status_clause,
            parameters,
        )

    def _check_prd_approved(
        self,
        conn: sqlite3.Connection,
        payload: PrdApprovedPayload,
        event: EventDraft,
    ) -> None:
        """Bind current approval events to the observed PRD content revision."""
        _ = event
        if payload.expected_revision is None and payload.expected_status is None:
            return
        row = conn.execute(
            "SELECT revision, status, source_sha256, material_sha256, "
            "content_event_id, lifecycle_revision, lifecycle_source_sha256, "
            "lifecycle_material_sha256, lifecycle_content_event_id, review_event_id "
            "FROM prds WHERE id = ?",
            (payload.prd_id,),
        ).fetchone()
        if payload.expected_revision is not None and (
            row is None or int(row[0]) != payload.expected_revision
        ):
            current = "absent" if row is None else str(row[0])
            raise EventRejected(
                "prd.approved: PRD content changed after approval was prepared "
                f"(observed revision {payload.expected_revision}, current {current})"
            )
        if (
            payload.expected_status is not None
            and (row is None or str(row[1]) != payload.expected_status)
        ):
            current_status = "absent" if row is None else str(row[1])
            raise EventRejected(
                "prd.approved: PRD lifecycle changed after approval was prepared "
                f"(observed status {payload.expected_status!r}, "
                f"current {current_status!r})"
            )
        if payload.binding_version == 1 and (
            row is None
            or (
                row[2], row[3], row[4], row[5], row[6], row[7], row[8], row[9]
            )
            != (
                payload.source_sha256,
                payload.material_sha256,
                payload.content_event_id,
                payload.expected_revision,
                payload.source_sha256,
                payload.material_sha256,
                payload.content_event_id,
                payload.review_event_id,
            )
        ):
            raise EventRejected(
                "prd.approved: reviewed content binding no longer matches current PRD"
            )

    def _write_prd_approved(
        self,
        conn: sqlite3.Connection,
        payload: PrdApprovedPayload,
        event: Event,
    ) -> None:
        """Mark PRD as approved and insert an approval Review row.

        Payload fields:
            project_id (str) — required (scopes the UPDATE)
            approver (str)   — required

        The Review row ID is derived deterministically from the event_id so
        that replay produces byte-for-byte identical rows. This is the
        canonical 'approved' marker — queries should use the PRD's status
        column OR look for reviews WHERE target_id=<project_id> AND
        decision='approve' AND target_kind='prd'.
        """
        project_id: str = payload.project_id
        prd_id: str = payload.prd_id
        approver: str = payload.approver
        event_id: str = event.id
        timestamp: str = event.timestamp.isoformat()

        if payload.binding_version is None:
            conn.execute(
                "UPDATE prds SET status = 'draft', last_reviewed_at = NULL, "
                "last_reviewed_by = NULL, lifecycle_revision = NULL, "
                "lifecycle_source_sha256 = NULL, "
                "lifecycle_material_sha256 = NULL, "
                "lifecycle_content_event_id = NULL, review_event_id = NULL "
                "WHERE project_id = ? AND id = ?",
                (project_id, prd_id),
            )
            return

        # Replay intentionally bypasses validation. Current events therefore
        # enforce their lifecycle CAS in the projector too; a stale union-merged
        # approval becomes an audit-only event and cannot create an approval row.
        if payload.expected_status is not None:
            current = conn.execute(
                "SELECT status, revision, source_sha256, material_sha256, "
                "content_event_id, review_event_id FROM prds "
                "WHERE project_id = ? AND id = ?",
                (project_id, prd_id),
            ).fetchone()
            if current is None or str(current[0]) != payload.expected_status:
                return
            if payload.binding_version == 1 and (
                int(current[1]), current[2], current[3], current[4], current[5]
            ) != (
                payload.expected_revision,
                payload.source_sha256,
                payload.material_sha256,
                payload.content_event_id,
                payload.review_event_id,
            ):
                return

        # Scope to project_id AND id (see _write_prd_reviewed). Pre-v7 replay:
        # prd_id='default' matches the single migrated row → byte-identical.
        conn.execute(
            """
            UPDATE prds
               SET status = 'approved',
                   last_reviewed_at = ?,
                   last_reviewed_by = ?,
                   updated_at = ?
             WHERE project_id = ? AND id = ?
            """,
            (timestamp, approver, timestamp, project_id, prd_id),
        )

        review_id = f"RV-{event_id}"
        conn.execute(
            """
            INSERT OR REPLACE INTO reviews
                (id, target_kind, target_id, reviewed_by, decision, notes, created_at)
            VALUES
                (?, 'prd', ?, ?, 'approve', NULL, ?)
            """,
            (review_id, project_id, approver, timestamp),
        )

    @staticmethod
    def _planning_batch_nested_event(
        event: EventDraft | Event,
        *,
        index: int,
        action: str,
        target_kind: str,
        target_id: str,
        payload_json: dict[str, Any],
    ) -> Event:
        """Materialize one deterministic internal event for projection handlers."""
        digest = hashlib.sha256(
            b"anvil.planning-batch-nested.v1\0"
            + canonical_json_bytes({
                "index": index,
                "action": action,
                "target_kind": target_kind,
                "target_id": target_id,
                "payload_json": payload_json,
            })
        ).hexdigest()[:12]
        return Event(
            id=f"E-{digest}",
            timestamp=event.timestamp,
            actor=event.actor,
            action=action,
            target_kind=target_kind,
            target_id=target_id,
            payload_json=payload_json,
        )

    def _apply_planning_batch_operations(
        self,
        conn: sqlite3.Connection,
        payload: PlanningBatchAppliedPayload,
        event: EventDraft | Event,
        *,
        check: bool,
        replay: bool = False,
        index_offset: int = 0,
    ) -> None:
        """Validate and project one ordered planning batch on the current view."""
        if event.target_kind != "prd" or event.target_id != payload.prd_id:
            raise EventRejected(
                "planning batch refused: code=event_identity_mismatch"
            )
        has_content_operation = any(
            operation.action in {"prd.parsed", "prd.revised"}
            for operation in payload.operations
        )
        if not has_content_operation:
            row = conn.execute(
                "SELECT revision, source_sha256 FROM prds WHERE id = ?",
                (payload.prd_id,),
            ).fetchone()
            actual_revision = int(row["revision"]) if row is not None else None
            actual_source_sha256 = (
                row["source_sha256"] if row is not None else None
            )
            if actual_revision != payload.expected_prd_revision:
                error_type = TransactionAborted if replay else EventRejected
                raise error_type(
                    "planning batch refused: code=stale_prd_revision"
                )
            if actual_source_sha256 != payload.expected_prd_source_sha256:
                error_type = TransactionAborted if replay else EventRejected
                raise error_type(
                    "planning batch refused: code=stale_prd_source"
                )
        dispatch = self._get_action_dispatch()
        for relative_index, operation in enumerate(payload.operations):
            index = index_offset + relative_index
            spec = dispatch.get(operation.action)
            if spec is None or operation.action == "planning.batch_applied":
                raise EventRejected(
                    f"planning batch refused: code=unsupported_action index={index}"
                )
            try:
                typed_payload = spec.payload_model.model_validate(operation.payload_json)
                canonical_payload = typed_payload.model_dump(
                    mode="json", exclude_unset=True, by_alias=True
                )
                typed_payload = spec.payload_model.model_validate(canonical_payload)
                draft = EventDraft(
                    timestamp=event.timestamp,
                    actor=event.actor,
                    action=operation.action,
                    target_kind=operation.target_kind,
                    target_id=operation.target_id,
                    payload_json=canonical_payload,
                )
                if check:
                    spec.check(conn, typed_payload, draft)
                nested = self._planning_batch_nested_event(
                    event,
                    index=index,
                    action=operation.action,
                    target_kind=operation.target_kind,
                    target_id=operation.target_id,
                    payload_json=canonical_payload,
                )
                spec.write(conn, typed_payload, nested)
            except IdempotentNoOp:
                continue
            except (EventRejected, TransactionAborted) as exc:
                error_type = TransactionAborted if replay else EventRejected
                raise error_type(
                    f"planning batch refused: code=operation_rejected "
                    f"index={index} action={operation.action}"
                ) from exc
            except Exception as exc:
                error_type = TransactionAborted if replay else EventRejected
                raise error_type(
                    f"planning batch refused: code=invalid_operation "
                    f"index={index} action={operation.action}"
                ) from exc

    def _check_planning_batch_applied(
        self,
        conn: sqlite3.Connection,
        payload: PlanningBatchAppliedPayload,
        event: EventDraft,
    ) -> None:
        """Simulate the complete batch and roll it back before log append."""
        savepoint = "planning_batch_preflight"
        conn.execute(f"SAVEPOINT {savepoint}")
        try:
            self._apply_planning_batch_operations(
                conn,
                payload,
                event,
                check=True,
            )
        finally:
            conn.execute(f"ROLLBACK TO {savepoint}")
            conn.execute(f"RELEASE {savepoint}")

    def _write_planning_batch_applied(
        self,
        conn: sqlite3.Connection,
        payload: PlanningBatchAppliedPayload,
        event: Event,
    ) -> None:
        """Apply every nested mutation inside the outer event transaction."""
        self._apply_planning_batch_operations(
            conn,
            payload,
            event,
            check=True,
            replay=self._replaying,
        )

    def _check_feature_created(
        self,
        conn: sqlite3.Connection,
        payload: FeatureCreatedPayload,
        event: EventDraft,
    ) -> None:
        """Validate the Feature payload before any write.

        Was a validation guard inside the old handler (``raise
        TransactionAborted`` on an invalid Feature); now rejects up front.
        """
        _ = (conn, event)
        try:
            Feature.model_validate(payload.model_dump(mode="json"))
        except Exception as exc:
            raise EventRejected(
                f"feature.created: invalid Feature payload: {exc}"
            ) from exc

    def _write_feature_created(
        self,
        conn: sqlite3.Connection,
        payload: FeatureCreatedPayload,
        event: Event,
    ) -> None:
        """Insert a Feature row from the event payload.

        Payload fields: all Feature model fields (id, title, description,
        status, requirements, tasks).

        The payload was already validated by ``_check_feature_created``; the
        ``model_validate`` here is an infallible rebuild.
        """
        _ = event
        feature = Feature.model_validate(payload.model_dump(mode="json"))
        data = feature.model_dump(mode="json")
        # prd_id is Field(exclude=True) on the model, so it is NOT in
        # model_dump(); read it as the in-memory attribute and write the column
        # explicitly. Pre-v7 replay carries the DEFAULT_PRD_ID='default' default.
        prd_id = feature.prd_id
        # Use INSERT ... ON CONFLICT DO UPDATE (UPSERT) instead of INSERT OR
        # REPLACE to avoid violating the ON DELETE RESTRICT FK from tasks.
        # INSERT OR REPLACE is equivalent to DELETE + INSERT which trips the FK
        # when tasks already reference this feature.
        conn.execute(
            """
            INSERT INTO features
                (id, prd_id, title, description, status, requirements, tasks)
            VALUES
                (:id, :prd_id, :title, :description, :status, :requirements, :tasks)
            ON CONFLICT(id) DO UPDATE SET
                prd_id       = excluded.prd_id,
                title        = excluded.title,
                description  = excluded.description,
                status       = excluded.status,
                requirements = excluded.requirements,
                tasks        = excluded.tasks
            """,
            {
                "id": data["id"],
                "prd_id": prd_id,
                "title": data["title"],
                "description": data["description"],
                "status": data["status"],
                "requirements": json.dumps(data["requirements"]),
                "tasks": json.dumps(data["tasks"]),
            },
        )

    def _check_conflict_group_upserted(
        self,
        conn: sqlite3.Connection,
        payload: ConflictGroupUpsertedPayload,
        event: EventDraft,
    ) -> None:
        """Validate the ConflictGroup payload before any write (CL-4)."""
        _ = (conn, event)
        try:
            ConflictGroup.model_validate(payload.model_dump(mode="json"))
        except Exception as exc:
            raise EventRejected(
                f"conflict_group.upserted: invalid ConflictGroup payload: {exc}"
            ) from exc

    def _write_conflict_group_upserted(
        self,
        conn: sqlite3.Connection,
        payload: ConflictGroupUpsertedPayload,
        event: Event,
    ) -> None:
        """Insert/replace a ConflictGroup row from the event payload (CL-4).

        Payload fields map directly to the ConflictGroup model (id, name,
        task_ids, reason). Idempotent UPSERT keyed on ``id`` so re-planning the
        same task graph rewrites the group in place rather than erroring.
        """
        _ = event
        group = ConflictGroup.model_validate(payload.model_dump(mode="json"))
        data = group.model_dump(mode="json")
        conn.execute(
            """
            INSERT INTO conflict_groups (id, name, task_ids, reason)
            VALUES (:id, :name, :task_ids, :reason)
            ON CONFLICT(id) DO UPDATE SET
                name     = excluded.name,
                task_ids = excluded.task_ids,
                reason   = excluded.reason
            """,
            {
                "id": data["id"],
                "name": data["name"],
                "task_ids": json.dumps(data["task_ids"]),
                "reason": data["reason"],
            },
        )

    @staticmethod
    def _event_schema_version(
        conn: sqlite3.Connection, event_id: str | None
    ) -> int | None:
        if event_id is None:
            return None
        row = conn.execute(
            "SELECT payload_json FROM events WHERE id = ?", (event_id,)
        ).fetchone()
        if row is None:
            return None
        try:
            value = json.loads(row[0]).get("schema_version")
            return int(value) if value is not None else None
        except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
            return None

    @staticmethod
    def _bundle_generation_is_legacy(
        conn: sqlite3.Connection, creation_event_id: str
    ) -> bool:
        version = SqliteBackend._event_schema_version(conn, creation_event_id)
        return version is None or version < 13

    @staticmethod
    def _bundle_disposition_is_legacy(
        conn: sqlite3.Connection, bundle_id: str, creation_event_id: str
    ) -> bool:
        row = conn.execute(
            "SELECT review_disposition_event_id FROM execution_bundles "
            "WHERE id = ? AND creation_event_id = ?",
            (bundle_id, creation_event_id),
        ).fetchone()
        if row is None or row[0] is None:
            return False
        return SqliteBackend._event_schema_version(conn, row[0]) is None

    @staticmethod
    def _persisted_actor_ids(conn: sqlite3.Connection) -> set[str]:
        """Return exact work-owner identities already present in state.

        Claims are append-only history, while a planned bundle establishes its
        coordinator before the coordinator claim exists.  Both therefore count
        as an existing identity for legacy exact-match and NFC-collision rules.
        """
        rows = conn.execute(
            "SELECT claimed_by FROM claims UNION SELECT coordinator FROM execution_bundles"
        ).fetchall()
        return {str(row[0]) for row in rows}

    @classmethod
    def _validate_new_actor_locked(
        cls,
        conn: sqlite3.Connection,
        actor: str,
        *,
        action: str,
        actor_input: str | None = None,
    ) -> None:
        """Validate a prospective identity under the current write snapshot."""
        persisted_ids = cls._persisted_actor_ids(conn)
        raw_actor = actor if actor_input is None else actor_input
        try:
            canonical = canonicalize_new_actor(raw_actor)
        except ValueError as exc:
            raise EventRejected(f"{action}: invalid actor identity: {exc}") from exc
        if canonical != actor:
            raise EventRejected(
                f"{action}: persisted actor must equal the NFC-normalized input."
            )
        for persisted in persisted_ids:
            try:
                collision = unicodedata.normalize("NFC", persisted) == canonical
            except UnicodeError:
                collision = False
            if collision and not (
                persisted == canonical and raw_actor == canonical
            ):
                raise EventRejected(
                    f"{action}: actor identity collides with an existing owner "
                    "after NFC normalization."
                )

    def _check_bundle_created(
        self,
        conn: sqlite3.Connection,
        payload: BundleCreatedPayload,
        event: EventDraft,
    ) -> None:
        """Validate complete bundle membership against a fresh WAL snapshot."""
        if event.target_kind != "bundle" or event.target_id != payload.id:
            raise EventRejected(
                "bundle.created: event target must be bundle "
                f"'{payload.id}', got {event.target_kind} '{event.target_id}'."
            )
        if payload.schema_version != SCHEMA_VERSION:
            raise EventRejected(
                f"bundle.created: schema_version must be {SCHEMA_VERSION}."
            )
        event_time = event.timestamp.astimezone(datetime.UTC)
        if payload.created_at != event_time or payload.updated_at != event_time:
            raise EventRejected(
                "bundle.created: creation and update times must match the event time."
            )
        try:
            bundle_data = payload.model_dump(mode="json")
            bundle_data.pop("schema_version", None)
            bundle_data.pop("coordinator_input", None)
            # The log authority assigns the real creation_event_id only after
            # this pre-log check succeeds. A placeholder completes the state
            # model for relational validation without trusting caller input.
            bundle_data["creation_event_id"] = "E000000"
            bundle = ExecutionBundle.model_validate(bundle_data)
        except Exception as exc:
            raise EventRejected(f"bundle.created: invalid bundle payload: {exc}") from exc
        if bundle.status is not BundleStatus.planned:
            raise EventRejected("bundle.created: initial status must be 'planned'.")

        # Mirror claim.created's fresh-snapshot discipline. A competing claim or
        # bundle append may have committed after an earlier read on this WAL
        # connection; BEGIN IMMEDIATE refreshes the snapshot under the append
        # flock before any canonical log line is written.
        conn.execute("BEGIN IMMEDIATE")
        try:
            self._validate_new_actor_locked(
                conn,
                bundle.coordinator,
                action="bundle.created",
                actor_input=payload.coordinator_input,
            )
            self._validate_bundle_created_locked(conn, bundle)
        finally:
            conn.execute("COMMIT")

    @staticmethod
    def _validate_bundle_created_locked(
        conn: sqlite3.Connection, bundle: ExecutionBundle
    ) -> None:
        if conn.execute(
            "SELECT 1 FROM execution_bundles WHERE id = ?", (bundle.id,)
        ).fetchone():
            raise EventRejected(f"bundle.created: bundle '{bundle.id}' already exists.")

        if conn.execute(
            "SELECT 1 FROM prds WHERE id = ?", (bundle.prd_id,)
        ).fetchone() is None:
            raise EventRejected(
                f"bundle.created: owning PRD '{bundle.prd_id}' not found."
            )

        placeholders = ",".join("?" for _ in bundle.task_ids)
        task_rows = conn.execute(
            f"SELECT id, prd_id, status FROM tasks WHERE id IN ({placeholders})",
            tuple(bundle.task_ids),
        ).fetchall()
        tasks_by_id = {row[0]: row[1] for row in task_rows}
        missing = [task_id for task_id in bundle.task_ids if task_id not in tasks_by_id]
        if missing:
            raise EventRejected(f"bundle.created: member tasks not found: {missing}.")
        if any(row[2] == "closed" for row in task_rows):
            raise EventRejected("bundle.created: closed tasks cannot enter a bundle.")
        cross_prd = [
            task_id
            for task_id in bundle.task_ids
            if tasks_by_id[task_id] != bundle.prd_id
        ]
        if cross_prd:
            raise EventRejected(
                f"bundle.created: member tasks belong to another PRD: {cross_prd}."
            )

        terminal = tuple(status.value for status in TERMINAL_BUNDLE_STATUSES)
        terminal_placeholders = ",".join("?" for _ in terminal)
        membership_rows = conn.execute(
            f"""SELECT m.task_id, b.id
                  FROM execution_bundle_members m
                  JOIN execution_bundles b ON b.id = m.bundle_id
                 WHERE m.task_id IN ({placeholders})
                   AND b.status NOT IN ({terminal_placeholders})
                   AND b.status != 'replan_required'
                 ORDER BY m.task_id, b.id""",
            tuple(bundle.task_ids) + terminal,
        ).fetchall()
        if membership_rows:
            conflicts = [(row[0], row[1]) for row in membership_rows]
            raise EventRejected(
                f"bundle.created: member tasks already belong to active bundles: {conflicts}."
            )

        claim_rows = conn.execute(
            f"SELECT task_id, id, claimed_by FROM claims "
            f"WHERE status = 'active' AND task_id IN ({placeholders}) "
            "ORDER BY task_id, id",
            tuple(bundle.task_ids),
        ).fetchall()
        if claim_rows:
            claims = [(row[0], row[1], row[2]) for row in claim_rows]
            raise EventRejected(
                f"bundle.created: member tasks have incompatible active claims: {claims}."
            )

    @staticmethod
    def _write_bundle_created(
        conn: sqlite3.Connection,
        payload: BundleCreatedPayload,
        event: Event,
    ) -> None:
        """Persist the complete creation fact and ordered membership."""
        if event.target_kind != "bundle" or event.target_id != payload.id:
            return
        event_time = event.timestamp.astimezone(datetime.UTC)
        if payload.created_at != event_time or payload.updated_at != event_time:
            return
        bundle_data = payload.model_dump(mode="json")
        bundle_data.pop("schema_version", None)
        bundle_data.pop("coordinator_input", None)
        bundle_data["creation_event_id"] = event.id
        bundle = ExecutionBundle.model_validate(bundle_data)
        # Git-backed histories may contain two independently valid creations
        # for the same stable id. Replay is write-only, so converge by keeping
        # the first HLC-ordered creation as one atomic fact. Never combine the
        # first row with later membership, which would synthesize a bundle that
        # appeared in neither branch.
        if conn.execute(
            "SELECT 1 FROM execution_bundles WHERE id = ?", (bundle.id,)
        ).fetchone():
            return
        placeholders = ",".join("?" for _ in bundle.task_ids)
        if conn.execute(
            f"SELECT 1 FROM tasks WHERE id IN ({placeholders}) AND status = 'closed' LIMIT 1",
            tuple(bundle.task_ids),
        ).fetchone():
            # A closure and bundle creation may each be valid on divergent
            # branches. The first ordered fact owns the task; never synthesize
            # a live bundle containing a task already closed by that history.
            return
        terminal = tuple(status.value for status in TERMINAL_BUNDLE_STATUSES)
        terminal_placeholders = ",".join("?" for _ in terminal)
        existing_membership = conn.execute(
            f"""SELECT 1
                  FROM execution_bundle_members m
                  JOIN execution_bundles b ON b.id = m.bundle_id
                 WHERE m.task_id IN ({placeholders})
                   AND b.status NOT IN ({terminal_placeholders})
                   AND b.status != 'replan_required'
                 LIMIT 1""",
            tuple(bundle.task_ids) + terminal,
        ).fetchone()
        if existing_membership is not None:
            # Two git branches can independently create different bundle IDs
            # around the same task. The ordered replay winner owns the complete
            # membership fact; skip the loser atomically rather than projecting
            # two active bundles that live append would have refused.
            return
        if conn.execute(
            f"SELECT 1 FROM claims WHERE status = 'active' "
            f"AND task_id IN ({placeholders}) LIMIT 1",
            tuple(bundle.task_ids),
        ).fetchone():
            # Claim/bundle exclusion is symmetric under replay: whichever fact
            # wins event ordering owns the task, matching both live checks.
            return
        data = bundle.model_dump(mode="json")
        conn.execute(
            """INSERT INTO execution_bundles
                   (id, creation_event_id, prd_id, coordinator, status, branch, worktree_path,
                    review_policy, throughput_budget, delegated_agents,
                    checkpoint, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                bundle.id,
                bundle.creation_event_id,
                bundle.prd_id,
                bundle.coordinator,
                bundle.status.value,
                bundle.branch,
                bundle.worktree_path,
                json.dumps(data["review_policy"], sort_keys=True),
                json.dumps(data["throughput_budget"], sort_keys=True),
                json.dumps(data["delegated_agents"], sort_keys=True),
                json.dumps(data["checkpoint"], sort_keys=True)
                if data["checkpoint"] is not None
                else None,
                bundle.created_at.isoformat(),
                bundle.updated_at.isoformat(),
            ),
        )
        for position, task_id in enumerate(bundle.task_ids):
            conn.execute(
                "INSERT INTO execution_bundle_members "
                "(bundle_id, task_id, position) VALUES (?, ?, ?)",
                (bundle.id, task_id, position),
            )

    def _check_bundle_status_changed(
        self,
        conn: sqlite3.Connection,
        payload: BundleStatusChangedPayload,
        event: EventDraft,
    ) -> None:
        """Reject stale or illegal bundle lifecycle transitions before logging."""
        if event.target_kind != "bundle" or event.target_id != payload.bundle_id:
            raise EventRejected(
                "bundle.status_changed: event target must be bundle "
                f"'{payload.bundle_id}', got {event.target_kind} '{event.target_id}'."
            )
        if payload.changed_at != event.timestamp.astimezone(datetime.UTC):
            raise EventRejected(
                "bundle.status_changed: changed_at must match event time."
            )
        try:
            from_status = BundleStatus(payload.from_status)
            to_status = BundleStatus(payload.to_status)
        except ValueError as exc:
            raise EventRejected(f"bundle.status_changed: invalid status: {exc}") from exc
        if payload.release_claim and to_status not in TERMINAL_BUNDLE_STATUSES:
            raise EventRejected(
                "bundle.status_changed: claim release requires a terminal status."
            )
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT status, creation_event_id, updated_at "
                "FROM execution_bundles WHERE id = ?",
                (payload.bundle_id,),
            ).fetchone()
            if row is None:
                raise EventRejected(
                    f"bundle.status_changed: bundle '{payload.bundle_id}' not found."
                )
            actual = BundleStatus(row[0])
            if row[1] != payload.creation_event_id:
                raise EventRejected(
                    f"bundle.status_changed: creation event does not match "
                    f"bundle '{payload.bundle_id}'."
                )
            current_updated_at = datetime.datetime.fromisoformat(row[2])
            if payload.changed_at < current_updated_at:
                raise EventRejected(
                    f"bundle.status_changed: changed_at for '{payload.bundle_id}' "
                    "must not precede its current updated_at."
                )
            if actual is to_status:
                raise IdempotentNoOp(
                    f"bundle '{payload.bundle_id}' is already '{to_status.value}'"
                )
            if actual is not from_status:
                raise EventRejected(
                    f"bundle.status_changed: stale transition for '{payload.bundle_id}': "
                    f"expected '{from_status.value}', found '{actual.value}'."
                )
            if to_status not in _BUNDLE_TRANSITIONS[actual]:
                raise EventRejected(
                    f"bundle.status_changed: illegal transition "
                    f"'{actual.value}' -> '{to_status.value}'."
                )
            active_bundle_claim = conn.execute(
                "SELECT id, member_claim_ids, lease_expires_at FROM bundle_claims "
                "WHERE bundle_id = ? AND status = 'active'",
                (payload.bundle_id,),
            ).fetchone()
            if (
                to_status in TERMINAL_BUNDLE_STATUSES
                and active_bundle_claim is not None
                and not payload.release_claim
            ):
                raise EventRejected(
                    "bundle.status_changed: terminal transition must release the "
                    "active coordinator claim."
                )
            if to_status is BundleStatus.planned:
                coordinator = conn.execute(
                    "SELECT coordinator FROM execution_bundles WHERE id = ?",
                    (payload.bundle_id,),
                ).fetchone()[0]
                if event.actor != coordinator:
                    raise EventRejected(
                        "bundle.status_changed: only the coordinator may reopen a plan."
                    )
                overlap = conn.execute(
                    f"""SELECT b.id, m.task_id
                         FROM execution_bundle_members source
                         JOIN execution_bundle_members m
                           ON m.task_id = source.task_id
                          AND m.bundle_id != source.bundle_id
                         JOIN execution_bundles b ON b.id = m.bundle_id
                        WHERE source.bundle_id = ?
                          AND b.status NOT IN ({_TERMINAL_BUNDLE_STATUS_PLACEHOLDERS})
                        ORDER BY b.id, m.task_id
                        LIMIT 1""",
                    (payload.bundle_id, *_TERMINAL_BUNDLE_STATUS_VALUES),
                ).fetchone()
                if overlap is not None:
                    raise EventRejected(
                        "bundle.status_changed: cannot reopen while replacement "
                        f"bundle '{overlap[0]}' owns member '{overlap[1]}'."
                    )
            if to_status is BundleStatus.active:
                coordinator = conn.execute(
                    "SELECT coordinator FROM execution_bundles WHERE id = ?",
                    (payload.bundle_id,),
                ).fetchone()[0]
                if event.actor != coordinator:
                    raise EventRejected(
                        "bundle.status_changed: only the coordinator may resume a bundle."
                    )
                if active_bundle_claim is None or datetime.datetime.fromisoformat(
                    active_bundle_claim[2]
                ) < event.timestamp.astimezone(datetime.UTC):
                    raise EventRejected(
                        "bundle.status_changed: active coordinator claim required."
                    )
            if active_bundle_claim is not None and (
                payload.bundle_claim_id != active_bundle_claim[0]
            ):
                raise EventRejected(
                    "bundle.status_changed: coordinator claim lineage does not match."
                )
            if to_status is BundleStatus.implemented_unreviewed:
                if active_bundle_claim is None:
                    raise EventRejected(
                        "bundle.status_changed: active coordinator claim not found."
                    )
                if datetime.datetime.fromisoformat(
                    active_bundle_claim[2]
                ) < event.timestamp.astimezone(datetime.UTC):
                    raise EventRejected(
                        "bundle.status_changed: coordinator lease has expired."
                    )
                coordinator = conn.execute(
                    "SELECT coordinator FROM execution_bundles WHERE id = ?",
                    (payload.bundle_id,),
                ).fetchone()[0]
                if event.actor != coordinator:
                    raise EventRejected(
                        "bundle.status_changed: only the coordinator may mark "
                        "a bundle implemented."
                    )
                incomplete = conn.execute(
                    """SELECT m.task_id
                         FROM execution_bundle_members m
                         JOIN tasks t ON t.id = m.task_id
                        WHERE m.bundle_id = ?
                          AND (
                            t.status NOT IN ('needs_review', 'accepted', 'done')
                            OR NOT EXISTS (
                                SELECT 1 FROM evidence e
                                 WHERE e.task_id = m.task_id
                                   AND e.category IN ('completion', 'promotion_quality')
                            )
                          )
                        ORDER BY m.position""",
                    (payload.bundle_id,),
                ).fetchall()
                if incomplete:
                    raise EventRejected(
                        "bundle.status_changed: member completion evidence is "
                        f"incomplete: {[row[0] for row in incomplete]}."
                    )
                member_claim_ids = json.loads(active_bundle_claim[1])
                wrong_lineage: list[str] = []
                for task_id, expected_claim_id in member_claim_ids.items():
                    evidence_row = conn.execute(
                        "SELECT claim_id FROM evidence WHERE task_id = ? "
                        "ORDER BY submitted_at DESC, id DESC LIMIT 1",
                        (task_id,),
                    ).fetchone()
                    if evidence_row is None or evidence_row[0] != expected_claim_id:
                        wrong_lineage.append(task_id)
                if wrong_lineage:
                    raise EventRejected(
                        "bundle.status_changed: evidence is not bound to current "
                        f"member claims: {wrong_lineage}."
                    )
            if to_status is BundleStatus.reviewed_unintegrated:
                coordinator = conn.execute(
                    "SELECT coordinator FROM execution_bundles WHERE id = ?",
                    (payload.bundle_id,),
                ).fetchone()[0]
                if event.actor != coordinator:
                    raise EventRejected(
                        "bundle.status_changed: only the coordinator may apply "
                        "the bundle review gate."
                    )
                if active_bundle_claim is None or datetime.datetime.fromisoformat(
                    active_bundle_claim[2]
                ) < event.timestamp.astimezone(datetime.UTC):
                    raise EventRejected(
                        "bundle.status_changed: active coordinator claim required."
                    )
                if not self._bundle_review_round_passes(
                    conn, payload.bundle_id, payload.creation_event_id
                ):
                    raise EventRejected(
                        "bundle.status_changed: adversarial review quorum is incomplete."
                    )
            if to_status is BundleStatus.replan_required:
                coordinator = conn.execute(
                    "SELECT coordinator FROM execution_bundles WHERE id = ?",
                    (payload.bundle_id,),
                ).fetchone()[0]
                if event.actor != coordinator:
                    raise EventRejected(
                        "bundle.status_changed: only the coordinator may require replan."
                    )
                if from_status is BundleStatus.implemented_unreviewed:
                    if active_bundle_claim is None or datetime.datetime.fromisoformat(
                        active_bundle_claim[2]
                    ) < event.timestamp.astimezone(datetime.UTC):
                        raise EventRejected(
                            "bundle.status_changed: active coordinator claim required."
                        )
                    if not self._bundle_review_requires_replan(
                        conn, payload.bundle_id, payload.creation_event_id
                    ):
                        raise EventRejected(
                            "bundle.status_changed: review replan budget is not exhausted."
                        )
            if to_status in {
                BundleStatus.integrated,
                BundleStatus.merged,
                BundleStatus.completed,
            }:
                coordinator = conn.execute(
                    "SELECT coordinator FROM execution_bundles WHERE id = ?",
                    (payload.bundle_id,),
                ).fetchone()[0]
                if event.actor != coordinator:
                    raise EventRejected(
                        "bundle.status_changed: only the coordinator may reconcile delivery."
                    )
        finally:
            conn.execute("COMMIT")

    @staticmethod
    def _bundle_review_round_passes(
        conn: sqlite3.Connection, bundle_id: str, creation_event_id: str
    ) -> bool:
        bundle_row = conn.execute(
            "SELECT coordinator, review_policy, review_disposition_event_id "
            "FROM execution_bundles "
            "WHERE id = ? AND creation_event_id = ?",
            (bundle_id, creation_event_id),
        ).fetchone()
        if bundle_row is None or bundle_row[2] is None:
            return False
        try:
            policy = BundleReviewPolicy.model_validate(json.loads(bundle_row[1]))
        except (TypeError, ValueError):
            return False
        round_row = conn.execute(
            "SELECT MAX(review_round) FROM bundle_review_verdicts "
            "WHERE bundle_id = ? AND creation_event_id = ? "
            "AND disposition_event_id = ?",
            (bundle_id, creation_event_id, bundle_row[2]),
        ).fetchone()
        if round_row is None or round_row[0] is None:
            return False
        rows = conn.execute(
            "SELECT angle, reviewed_by, decision FROM bundle_review_verdicts "
            "WHERE bundle_id = ? AND creation_event_id = ? "
            "AND disposition_event_id = ? AND review_round = ?",
            (bundle_id, creation_event_id, bundle_row[2], round_row[0]),
        ).fetchall()
        if any(row[2] != ReviewDecision.approve.value for row in rows):
            return False
        reviewers = {row[1] for row in rows}
        angles = {row[0] for row in rows}
        required_angles = set(policy.required_angles) or {
            "correctness",
            "security",
            "integration",
        }
        if bundle_row[0] in reviewers:
            return False
        return (
            len(rows) <= max(3, policy.max_reviews)
            and len(reviewers) >= max(3, len(required_angles))
            and len(angles) >= max(3, len(required_angles))
            and required_angles.issubset(angles)
        )

    @staticmethod
    def _legacy_bundle_review_round_passes(
        conn: sqlite3.Connection, bundle_id: str, creation_event_id: str
    ) -> bool:
        """Evaluate a v12 unbound review round under the v12 gate contract."""
        if not SqliteBackend._bundle_generation_is_legacy(
            conn, creation_event_id
        ) or not SqliteBackend._bundle_disposition_is_legacy(
            conn, bundle_id, creation_event_id
        ):
            return False
        bundle_row = conn.execute(
            "SELECT coordinator, review_policy FROM execution_bundles "
            "WHERE id = ? AND creation_event_id = ?",
            (bundle_id, creation_event_id),
        ).fetchone()
        if bundle_row is None:
            return False
        try:
            policy = BundleReviewPolicy.model_validate(json.loads(bundle_row[1]))
        except (TypeError, ValueError):
            return False
        round_row = conn.execute(
            "SELECT MAX(review_round) FROM bundle_review_verdicts "
            "WHERE bundle_id = ? AND creation_event_id = ? "
            "AND disposition_event_id = 'legacy-unbound'",
            (bundle_id, creation_event_id),
        ).fetchone()
        if round_row is None or round_row[0] is None:
            return False
        rows = conn.execute(
            "SELECT angle, reviewed_by, decision FROM bundle_review_verdicts "
            "WHERE bundle_id = ? AND creation_event_id = ? "
            "AND disposition_event_id = 'legacy-unbound' AND review_round = ?",
            (bundle_id, creation_event_id, round_row[0]),
        ).fetchall()
        if any(row[2] != ReviewDecision.approve.value for row in rows):
            return False
        reviewers = {row[1] for row in rows}
        angles = {row[0] for row in rows}
        required_angles = set(policy.required_angles) or {
            "correctness",
            "security",
            "integration",
        }
        if bundle_row[0] in reviewers:
            return False
        return (
            len(rows) <= max(3, policy.max_reviews)
            and len(reviewers) >= max(3, len(required_angles))
            and len(angles) >= max(3, len(required_angles))
            and required_angles.issubset(angles)
        )

    @staticmethod
    def _legacy_bundle_review_requires_replan(
        conn: sqlite3.Connection, bundle_id: str, creation_event_id: str
    ) -> bool:
        if not SqliteBackend._bundle_generation_is_legacy(
            conn, creation_event_id
        ) or not SqliteBackend._bundle_disposition_is_legacy(
            conn, bundle_id, creation_event_id
        ):
            return False
        row = conn.execute(
            "SELECT coordinator, review_policy FROM execution_bundles "
            "WHERE id = ? AND creation_event_id = ?",
            (bundle_id, creation_event_id),
        ).fetchone()
        if row is None:
            return False
        try:
            policy = BundleReviewPolicy.model_validate(json.loads(row[1]))
        except (TypeError, ValueError):
            return False
        round_row = conn.execute(
            "SELECT MAX(review_round) FROM bundle_review_verdicts "
            "WHERE bundle_id = ? AND creation_event_id = ? "
            "AND disposition_event_id = 'legacy-unbound'",
            (bundle_id, creation_event_id),
        ).fetchone()
        if round_row is None or round_row[0] is None:
            return False
        review_round = int(round_row[0])
        return (
            review_round - 1 >= policy.max_rereviews
            and SqliteBackend._bundle_review_round_complete_with_blocker(
                conn,
                bundle_id,
                creation_event_id,
                "legacy-unbound",
                review_round,
                policy,
                row[0],
            )
        )

    @staticmethod
    def _bundle_review_round_complete_with_blocker(
        conn: sqlite3.Connection,
        bundle_id: str,
        creation_event_id: str,
        disposition_event_id: str,
        review_round: int,
        policy: BundleReviewPolicy,
        coordinator: str,
    ) -> bool:
        rows = conn.execute(
            "SELECT angle, reviewed_by, decision FROM bundle_review_verdicts "
            "WHERE bundle_id = ? AND creation_event_id = ? "
            "AND disposition_event_id = ? AND review_round = ?",
            (bundle_id, creation_event_id, disposition_event_id, review_round),
        ).fetchall()
        reviewers = {row[1] for row in rows}
        angles = {row[0] for row in rows}
        required_angles = set(policy.required_angles) or {
            "correctness",
            "security",
            "integration",
        }
        required = max(3, len(required_angles))
        return (
            coordinator not in reviewers
            and len(rows) <= max(3, policy.max_reviews)
            and len(reviewers) >= required
            and len(angles) >= required
            and required_angles.issubset(angles)
            and any(row[2] != ReviewDecision.approve.value for row in rows)
        )

    @staticmethod
    def _bundle_review_requires_replan(
        conn: sqlite3.Connection, bundle_id: str, creation_event_id: str
    ) -> bool:
        row = conn.execute(
            "SELECT coordinator, review_policy, review_disposition_event_id "
            "FROM execution_bundles "
            "WHERE id = ? AND creation_event_id = ?",
            (bundle_id, creation_event_id),
        ).fetchone()
        if row is None or row[2] is None:
            return False
        try:
            policy = BundleReviewPolicy.model_validate(json.loads(row[1]))
        except (TypeError, ValueError):
            return False
        round_row = conn.execute(
            "SELECT MAX(review_round) FROM bundle_review_verdicts "
            "WHERE bundle_id = ? AND creation_event_id = ? "
            "AND disposition_event_id = ?",
            (bundle_id, creation_event_id, row[2]),
        ).fetchone()
        if round_row is None or round_row[0] is None:
            return False
        review_round = int(round_row[0])
        return (
            review_round - 1 >= policy.max_rereviews
            and SqliteBackend._bundle_review_round_complete_with_blocker(
                conn,
                bundle_id,
                creation_event_id,
                row[2],
                review_round,
                policy,
                row[0],
            )
        )

    @staticmethod
    def _write_bundle_status_changed(
        conn: sqlite3.Connection,
        payload: BundleStatusChangedPayload,
        event: Event,
    ) -> None:
        if event.target_kind != "bundle" or event.target_id != payload.bundle_id:
            return
        if payload.changed_at != event.timestamp.astimezone(datetime.UTC):
            return
        if payload.to_status not in _BUNDLE_TRANSITIONS.get(
            payload.from_status, frozenset()
        ):
            return
        if payload.release_claim and payload.to_status not in TERMINAL_BUNDLE_STATUSES:
            return
        if payload.to_status is BundleStatus.planned:
            coordinator = conn.execute(
                "SELECT coordinator FROM execution_bundles WHERE id = ? "
                "AND creation_event_id = ?",
                (payload.bundle_id, payload.creation_event_id),
            ).fetchone()
            if coordinator is None or event.actor != coordinator[0]:
                return
            if conn.execute(
                f"""SELECT 1
                     FROM execution_bundle_members source
                     JOIN execution_bundle_members other
                       ON other.task_id = source.task_id
                      AND other.bundle_id != source.bundle_id
                     JOIN execution_bundles b ON b.id = other.bundle_id
                    WHERE source.bundle_id = ?
                      AND b.status NOT IN ({_TERMINAL_BUNDLE_STATUS_PLACEHOLDERS})
                    LIMIT 1""",
                (payload.bundle_id, *_TERMINAL_BUNDLE_STATUS_VALUES),
            ).fetchone():
                return
        if payload.to_status in {
            BundleStatus.reviewed_unintegrated,
            BundleStatus.replan_required,
            BundleStatus.integrated,
            BundleStatus.merged,
            BundleStatus.completed,
        }:
            coordinator = conn.execute(
                "SELECT coordinator FROM execution_bundles WHERE id = ? "
                "AND creation_event_id = ?",
                (payload.bundle_id, payload.creation_event_id),
            ).fetchone()
            if coordinator is None or event.actor != coordinator[0]:
                return
            if (
                payload.to_status is BundleStatus.reviewed_unintegrated
                and not SqliteBackend._bundle_review_round_passes(
                    conn, payload.bundle_id, payload.creation_event_id
                )
                and not SqliteBackend._legacy_bundle_review_round_passes(
                    conn, payload.bundle_id, payload.creation_event_id
                )
            ):
                return
            if (
                payload.to_status is BundleStatus.replan_required
                and payload.from_status is BundleStatus.implemented_unreviewed
                and not SqliteBackend._bundle_review_requires_replan(
                    conn, payload.bundle_id, payload.creation_event_id
                )
                and not SqliteBackend._legacy_bundle_review_requires_replan(
                    conn, payload.bundle_id, payload.creation_event_id
                )
            ):
                return
        active_claim = conn.execute(
            "SELECT id, lease_expires_at, member_claim_ids FROM bundle_claims "
            "WHERE bundle_id = ? AND status = 'active'",
            (payload.bundle_id,),
        ).fetchone()
        if payload.to_status is BundleStatus.active:
            coordinator = conn.execute(
                "SELECT coordinator FROM execution_bundles WHERE id = ? "
                "AND creation_event_id = ?",
                (payload.bundle_id, payload.creation_event_id),
            ).fetchone()
            if (
                coordinator is None
                or event.actor != coordinator[0]
                or active_claim is None
                or datetime.datetime.fromisoformat(active_claim[1])
                < event.timestamp.astimezone(datetime.UTC)
            ):
                return
        if payload.to_status in {
            BundleStatus.reviewed_unintegrated,
            BundleStatus.replan_required,
        } and payload.from_status is BundleStatus.implemented_unreviewed:
            if active_claim is None or datetime.datetime.fromisoformat(
                active_claim[1]
            ) < event.timestamp.astimezone(datetime.UTC):
                return
        if payload.to_status is BundleStatus.implemented_unreviewed:
            coordinator = conn.execute(
                "SELECT coordinator FROM execution_bundles WHERE id = ? "
                "AND creation_event_id = ?",
                (payload.bundle_id, payload.creation_event_id),
            ).fetchone()
            if (
                coordinator is None
                or event.actor != coordinator[0]
                or active_claim is None
                or datetime.datetime.fromisoformat(active_claim[1])
                < event.timestamp.astimezone(datetime.UTC)
            ):
                return
            incomplete = conn.execute(
                """SELECT m.task_id
                     FROM execution_bundle_members m
                     JOIN tasks t ON t.id = m.task_id
                    WHERE m.bundle_id = ?
                      AND (
                        t.status NOT IN ('needs_review', 'accepted', 'done')
                        OR NOT EXISTS (
                            SELECT 1 FROM evidence e
                             WHERE e.task_id = m.task_id
                               AND e.category IN ('completion', 'promotion_quality')
                        )
                      )""",
                (payload.bundle_id,),
            ).fetchall()
            if incomplete:
                return
            for task_id, expected_claim_id in json.loads(active_claim[2]).items():
                evidence_row = conn.execute(
                    "SELECT claim_id FROM evidence WHERE task_id = ? "
                    "ORDER BY submitted_at DESC, id DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if evidence_row is None or evidence_row[0] != expected_claim_id:
                    return
        if active_claim is not None and payload.bundle_claim_id != active_claim[0]:
            return
        disposition_event_id = (
            event.id
            if payload.to_status is BundleStatus.implemented_unreviewed
            else None
        )
        last_result_at = (
            payload.changed_at.isoformat()
            if payload.to_status
            in {
                BundleStatus.reviewed_unintegrated,
                BundleStatus.integrated,
                BundleStatus.merged,
                BundleStatus.completed,
            }
            else None
        )
        cursor = conn.execute(
            "UPDATE execution_bundles SET status = ?, updated_at = ?, "
            "review_disposition_event_id = COALESCE(?, review_disposition_event_id), "
            "last_result_at = COALESCE(?, last_result_at) "
            "WHERE id = ? AND creation_event_id = ? AND status = ? "
            "AND updated_at <= ?",
            (
                payload.to_status,
                payload.changed_at.isoformat(),
                disposition_event_id,
                last_result_at,
                payload.bundle_id,
                payload.creation_event_id,
                payload.from_status,
                payload.changed_at.isoformat(),
            ),
        )
        if cursor.rowcount != 1:
            return
        if payload.release_claim and active_claim is not None:
            SqliteBackend._write_bundle_claim_terminal(
                conn,
                bundle_claim_id=active_claim[0],
                bundle_id=payload.bundle_id,
                terminal_status="released",
                timestamp=payload.changed_at.isoformat(),
                reason=f"bundle reached {payload.to_status.value}",
            )

    @staticmethod
    def _check_bundle_agent_observed(
        conn: sqlite3.Connection,
        payload: BundleAgentObservedPayload,
        event: EventDraft,
    ) -> None:
        """Validate observation ownership only; handle state never gates lifecycle."""
        if event.target_kind != "bundle" or event.target_id != payload.bundle_id:
            raise EventRejected(
                "bundle.agent_observed: event target must be bundle "
                f"'{payload.bundle_id}', got {event.target_kind} '{event.target_id}'."
            )
        if not payload.metadata_only:
            raise EventRejected(
                "bundle.agent_observed: metadata_only=true is required for live append."
            )
        if payload.observation.observed_at != event.timestamp.astimezone(datetime.UTC):
            raise EventRejected(
                "bundle.agent_observed: observed_at must match event time."
            )
        row = conn.execute(
            "SELECT creation_event_id, coordinator FROM execution_bundles WHERE id = ?",
            (payload.bundle_id,),
        ).fetchone()
        if row is None:
            raise EventRejected(
                f"bundle.agent_observed: bundle '{payload.bundle_id}' not found."
            )
        if row[0] != payload.creation_event_id:
            raise EventRejected(
                f"bundle.agent_observed: creation event does not match "
                f"bundle '{payload.bundle_id}'."
            )
        if row[1] != event.actor:
            raise EventRejected(
                "bundle.agent_observed: only the coordinator may record observations."
            )
        member_rows = conn.execute(
            "SELECT task_id FROM execution_bundle_members WHERE bundle_id = ?",
            (payload.bundle_id,),
        ).fetchall()
        members = {row[0] for row in member_rows}
        outside = [task_id for task_id in payload.observation.task_ids if task_id not in members]
        if outside:
            raise EventRejected(
                f"bundle.agent_observed: observation references non-member tasks: {outside}."
            )

    @staticmethod
    def _write_bundle_agent_observed(
        conn: sqlite3.Connection,
        payload: BundleAgentObservedPayload,
        event: Event,
    ) -> None:
        if event.target_kind != "bundle" or event.target_id != payload.bundle_id:
            return
        row = conn.execute(
            "SELECT delegated_agents, coordinator, updated_at FROM execution_bundles "
            "WHERE id = ? AND creation_event_id = ?",
            (payload.bundle_id, payload.creation_event_id),
        ).fetchone()
        if row is None:
            return
        legacy_generation = SqliteBackend._bundle_generation_is_legacy(
            conn, payload.creation_event_id
        )
        if not payload.metadata_only and not legacy_generation:
            return
        if payload.metadata_only and (
            row[1] != event.actor
            or payload.observation.observed_at
            != event.timestamp.astimezone(datetime.UTC)
        ):
            return
        members = {
            member[0]
            for member in conn.execute(
                "SELECT task_id FROM execution_bundle_members WHERE bundle_id = ?",
                (payload.bundle_id,),
            ).fetchall()
        }
        if any(task_id not in members for task_id in payload.observation.task_ids):
            return
        observations = json.loads(row[0] or "[]") if row is not None else []
        new_observation = payload.observation.model_dump(mode="json")
        previous = next(
            (
                item
                for item in observations
                if item.get("id") == payload.observation.id
            ),
            None,
        )
        if previous is not None:
            previous_observed_at = datetime.datetime.fromisoformat(
                previous["observed_at"]
            )
            if previous_observed_at >= payload.observation.observed_at:
                return
        observations = [
            item for item in observations if item.get("id") != payload.observation.id
        ]
        observations.append(new_observation)
        observations.sort(key=lambda item: item["id"])
        projected_updated_at = datetime.datetime.fromisoformat(row[2])
        if not payload.metadata_only:
            projected_updated_at = max(projected_updated_at, event.timestamp)
        conn.execute(
            "UPDATE execution_bundles SET delegated_agents = ?, updated_at = ? "
            "WHERE id = ? AND creation_event_id = ?",
            (
                json.dumps(observations, sort_keys=True),
                projected_updated_at.isoformat(),
                payload.bundle_id,
                payload.creation_event_id,
            ),
        )

    @staticmethod
    def _check_bundle_review_recorded(
        conn: sqlite3.Connection,
        payload: BundleReviewRecordedPayload,
        event: EventDraft,
    ) -> None:
        if event.target_kind != "bundle" or event.target_id != payload.bundle_id:
            raise EventRejected("bundle.review_recorded: event target mismatch.")
        if event.actor != payload.reviewed_by:
            raise EventRejected("bundle.review_recorded: event actor mismatch.")
        if payload.created_at != event.timestamp.astimezone(datetime.UTC):
            raise EventRejected("bundle.review_recorded: created_at must match event time.")
        if payload.disposition_event_id is None:
            raise EventRejected(
                "bundle.review_recorded: disposition_event_id is required for live append."
            )
        row = conn.execute(
            "SELECT creation_event_id, coordinator, status, review_policy, "
            "review_disposition_event_id, updated_at "
            "FROM execution_bundles WHERE id = ?",
            (payload.bundle_id,),
        ).fetchone()
        if row is None or row[0] != payload.creation_event_id:
            raise EventRejected("bundle.review_recorded: bundle generation not found.")
        if row[4] != payload.disposition_event_id:
            raise EventRejected("bundle.review_recorded: stale review disposition.")
        if row[2] != BundleStatus.implemented_unreviewed.value:
            raise EventRejected(
                "bundle.review_recorded: bundle must be implemented_unreviewed."
            )
        event_time = event.timestamp.astimezone(datetime.UTC)
        if datetime.datetime.fromisoformat(row[5]) > event_time:
            raise EventRejected("bundle.review_recorded: review predates bundle state.")
        policy = BundleReviewPolicy.model_validate(json.loads(row[3]))
        if payload.reviewed_by == row[1]:
            raise EventRejected("bundle.review_recorded: coordinator cannot self-review.")
        active_claim = conn.execute(
            "SELECT lease_expires_at, created_at, last_heartbeat_at "
            "FROM bundle_claims WHERE bundle_id = ? AND status = 'active'",
            (payload.bundle_id,),
        ).fetchone()
        if (
            active_claim is None
            or datetime.datetime.fromisoformat(active_claim[0]) < event_time
            or max(
                datetime.datetime.fromisoformat(active_claim[1]),
                datetime.datetime.fromisoformat(active_claim[2]),
            )
            > event_time
        ):
            raise EventRejected(
                "bundle.review_recorded: active coordinator claim required."
            )
        if payload.review_round > policy.max_rereviews + 1:
            raise EventRejected("bundle.review_recorded: re-review budget exhausted.")
        if payload.decision is not ReviewDecision.approve and not (
            payload.notes and payload.notes.strip()
        ):
            raise EventRejected("bundle.review_recorded: blocking verdict needs notes.")
        existing_id = conn.execute(
            "SELECT 1 FROM bundle_review_verdicts WHERE id = ?", (payload.id,)
        ).fetchone()
        if existing_id is not None:
            raise EventRejected(f"bundle.review_recorded: id '{payload.id}' already exists.")
        duplicate_reviewer = conn.execute(
            "SELECT 1 FROM bundle_review_verdicts WHERE bundle_id = ? "
            "AND creation_event_id = ? AND disposition_event_id = ? "
            "AND review_round = ? AND reviewed_by = ?",
            (
                payload.bundle_id,
                payload.creation_event_id,
                payload.disposition_event_id,
                payload.review_round,
                payload.reviewed_by,
            ),
        ).fetchone()
        if duplicate_reviewer is not None:
            raise EventRejected(
                "bundle.review_recorded: reviewer already submitted this round."
            )
        round_count = conn.execute(
            "SELECT COUNT(*) FROM bundle_review_verdicts WHERE bundle_id = ? "
            "AND creation_event_id = ? AND disposition_event_id = ? "
            "AND review_round = ?",
            (
                payload.bundle_id,
                payload.creation_event_id,
                payload.disposition_event_id,
                payload.review_round,
            ),
        ).fetchone()[0]
        if round_count >= max(3, policy.max_reviews):
            raise EventRejected("bundle.review_recorded: review cap reached.")
        max_round = conn.execute(
            "SELECT COALESCE(MAX(review_round), 0) FROM bundle_review_verdicts "
            "WHERE bundle_id = ? AND creation_event_id = ? "
            "AND disposition_event_id = ?",
            (
                payload.bundle_id,
                payload.creation_event_id,
                payload.disposition_event_id,
            ),
        ).fetchone()[0]
        if payload.review_round > max_round + 1:
            raise EventRejected("bundle.review_recorded: review rounds must be contiguous.")
        if payload.review_round == max_round + 1 and max_round > 0 and not (
            SqliteBackend._bundle_review_round_complete_with_blocker(
                conn,
                payload.bundle_id,
                payload.creation_event_id,
                payload.disposition_event_id,
                max_round,
                policy,
                row[1],
            )
        ):
            raise EventRejected(
                "bundle.review_recorded: prior round is not a complete blocking quorum."
            )

    @staticmethod
    def _check_bundle_checkpoint_recorded(
        conn: sqlite3.Connection,
        payload: BundleCheckpointRecordedPayload,
        event: EventDraft,
    ) -> None:
        if event.target_kind != "bundle" or event.target_id != payload.bundle_id:
            raise EventRejected("bundle.checkpoint_recorded: event target mismatch.")
        if event.actor != payload.checkpoint.recorded_by:
            raise EventRejected("bundle.checkpoint_recorded: event actor mismatch.")
        if payload.checkpoint.recorded_at != event.timestamp.astimezone(datetime.UTC):
            raise EventRejected(
                "bundle.checkpoint_recorded: recorded_at must match event time."
            )
        row = conn.execute(
            "SELECT creation_event_id, status, checkpoint, coordinator, updated_at "
            "FROM execution_bundles "
            "WHERE id = ?",
            (payload.bundle_id,),
        ).fetchone()
        if row is None or row[0] != payload.creation_event_id:
            raise EventRejected("bundle.checkpoint_recorded: bundle generation not found.")
        if row[1] in _CHECKPOINT_FORBIDDEN_BUNDLE_STATUS_VALUES:
            raise EventRejected("bundle.checkpoint_recorded: bundle is unavailable.")
        if row[3] != payload.checkpoint.recorded_by:
            raise EventRejected(
                "bundle.checkpoint_recorded: only the coordinator may checkpoint."
            )
        if datetime.datetime.fromisoformat(row[4]) > event.timestamp.astimezone(
            datetime.UTC
        ):
            raise EventRejected(
                "bundle.checkpoint_recorded: checkpoint predates bundle state."
            )
        if row[2]:
            existing = json.loads(row[2])
            if (
                existing.get("commit_sha") == payload.checkpoint.commit_sha
                and existing.get("pr_url") == payload.checkpoint.pr_url
            ):
                raise IdempotentNoOp("bundle checkpoint is already recorded")

    @staticmethod
    def _write_bundle_checkpoint_recorded(
        conn: sqlite3.Connection,
        payload: BundleCheckpointRecordedPayload,
        event: Event,
    ) -> None:
        row = conn.execute(
            "SELECT creation_event_id, status, updated_at, checkpoint, coordinator "
            "FROM execution_bundles "
            "WHERE id = ?",
            (payload.bundle_id,),
        ).fetchone()
        event_time = event.timestamp.astimezone(datetime.UTC)
        if (
            event.target_kind != "bundle"
            or event.target_id != payload.bundle_id
            or event.actor != payload.checkpoint.recorded_by
            or payload.checkpoint.recorded_at != event_time
            or row is None
            or row[0] != payload.creation_event_id
            or row[1] in _CHECKPOINT_FORBIDDEN_BUNDLE_STATUS_VALUES
            or row[4] != payload.checkpoint.recorded_by
            or datetime.datetime.fromisoformat(row[2]) > event_time
        ):
            return
        if row[3]:
            existing = json.loads(row[3])
            if (
                existing.get("commit_sha") == payload.checkpoint.commit_sha
                and existing.get("pr_url") == payload.checkpoint.pr_url
            ):
                return
        conn.execute(
            "UPDATE execution_bundles SET checkpoint = ?, updated_at = ? "
            "WHERE id = ? AND creation_event_id = ?",
            (
                json.dumps(payload.checkpoint.model_dump(mode="json"), sort_keys=True),
                event_time.isoformat(),
                payload.bundle_id,
                payload.creation_event_id,
            ),
        )

    @staticmethod
    def _check_bundle_superseded(
        conn: sqlite3.Connection,
        payload: BundleSupersededPayload,
        event: EventDraft,
    ) -> None:
        if event.target_kind != "bundle" or event.target_id != payload.bundle_id:
            raise EventRejected("bundle.superseded: event target mismatch.")
        if event.actor != payload.superseded_by_actor:
            raise EventRejected("bundle.superseded: event actor mismatch.")
        if payload.superseded_at != event.timestamp.astimezone(datetime.UTC):
            raise EventRejected("bundle.superseded: superseded_at must match event time.")
        if payload.bundle_id == payload.replacement_bundle_id:
            raise EventRejected("bundle.superseded: replacement must be another bundle.")
        source = conn.execute(
            "SELECT creation_event_id, prd_id, status, coordinator, updated_at "
            "FROM execution_bundles WHERE id = ?",
            (payload.bundle_id,),
        ).fetchone()
        replacement = conn.execute(
            "SELECT prd_id, status, superseded_by, created_at, updated_at "
            "FROM execution_bundles WHERE id = ?",
            (payload.replacement_bundle_id,),
        ).fetchone()
        if source is None or source[0] != payload.creation_event_id:
            raise EventRejected("bundle.superseded: source generation not found.")
        if source[3] != payload.superseded_by_actor:
            raise EventRejected("bundle.superseded: only the coordinator may supersede.")
        if source[2] in {status.value for status in TERMINAL_BUNDLE_STATUSES}:
            raise EventRejected("bundle.superseded: source is terminal.")
        if datetime.datetime.fromisoformat(source[4]) > event.timestamp.astimezone(
            datetime.UTC
        ):
            raise EventRejected("bundle.superseded: supersession predates source state.")
        if replacement is None or replacement[0] != source[1]:
            raise EventRejected("bundle.superseded: replacement must exist in the same PRD.")
        if replacement[1] in {status.value for status in TERMINAL_BUNDLE_STATUSES}:
            raise EventRejected("bundle.superseded: replacement is terminal.")
        if max(
            datetime.datetime.fromisoformat(replacement[3]),
            datetime.datetime.fromisoformat(replacement[4]),
        ) > event.timestamp.astimezone(datetime.UTC):
            raise EventRejected("bundle.superseded: supersession predates replacement state.")

    @staticmethod
    def _check_bundle_withdrawn(
        conn: sqlite3.Connection,
        payload: BundleWithdrawnPayload,
        event: EventDraft,
    ) -> None:
        """Allow only a coordinator to withdraw a pristine planned generation."""
        if event.target_kind != "bundle" or event.target_id != payload.bundle_id:
            raise EventRejected("bundle.withdrawn: event target mismatch.")
        if event.actor != payload.withdrawn_by_actor:
            raise EventRejected("bundle.withdrawn: event actor mismatch.")
        if payload.withdrawn_at != event.timestamp.astimezone(datetime.UTC):
            raise EventRejected("bundle.withdrawn: withdrawn_at must match event time.")
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT creation_event_id, coordinator, status, checkpoint, updated_at "
                "FROM execution_bundles WHERE id = ?",
                (payload.bundle_id,),
            ).fetchone()
            if row is None or row[0] != payload.creation_event_id:
                raise EventRejected("bundle.withdrawn: bundle generation not found.")
            if row[1] != payload.withdrawn_by_actor:
                raise EventRejected("bundle.withdrawn: only the coordinator may withdraw.")
            if row[2] != BundleStatus.planned.value:
                raise EventRejected("bundle.withdrawn: bundle must be planned.")
            if row[3] is not None:
                raise EventRejected("bundle.withdrawn: bundle has a delivery checkpoint.")
            if datetime.datetime.fromisoformat(row[4]) > event.timestamp.astimezone(
                datetime.UTC
            ):
                raise EventRejected("bundle.withdrawn: withdrawal predates bundle state.")
            if conn.execute(
                "SELECT 1 FROM bundle_claims WHERE bundle_id = ? LIMIT 1",
                (payload.bundle_id,),
            ).fetchone():
                raise EventRejected("bundle.withdrawn: bundle has claim history.")
            if conn.execute(
                """SELECT 1 FROM execution_bundle_members m
                     JOIN evidence e ON e.task_id = m.task_id
                    WHERE m.bundle_id = ? LIMIT 1""",
                (payload.bundle_id,),
            ).fetchone():
                raise EventRejected("bundle.withdrawn: member tasks have evidence history.")
            if conn.execute(
                """SELECT 1 FROM execution_bundle_members m
                     JOIN claims c ON c.task_id = m.task_id
                    WHERE m.bundle_id = ? LIMIT 1""",
                (payload.bundle_id,),
            ).fetchone():
                raise EventRejected("bundle.withdrawn: member tasks have claim history.")
            if conn.execute(
                "SELECT 1 FROM bundle_review_verdicts WHERE bundle_id = ? LIMIT 1",
                (payload.bundle_id,),
            ).fetchone():
                raise EventRejected("bundle.withdrawn: bundle has review history.")
        finally:
            conn.execute("COMMIT")

    @staticmethod
    def _write_bundle_withdrawn(
        conn: sqlite3.Connection,
        payload: BundleWithdrawnPayload,
        event: Event,
    ) -> None:
        """Project a valid withdrawal without changing membership or task state."""
        event_time = event.timestamp.astimezone(datetime.UTC)
        if (
            event.target_kind != "bundle"
            or event.target_id != payload.bundle_id
            or event.actor != payload.withdrawn_by_actor
            or payload.withdrawn_at != event_time
        ):
            return
        row = conn.execute(
            "SELECT creation_event_id, coordinator, status, checkpoint, updated_at "
            "FROM execution_bundles WHERE id = ?",
            (payload.bundle_id,),
        ).fetchone()
        if (
            row is None
            or row[0] != payload.creation_event_id
            or row[1] != payload.withdrawn_by_actor
            or row[2] != BundleStatus.planned.value
            or row[3] is not None
            or datetime.datetime.fromisoformat(row[4]) > event_time
            or conn.execute(
                "SELECT 1 FROM bundle_claims WHERE bundle_id = ? LIMIT 1",
                (payload.bundle_id,),
            ).fetchone()
            or conn.execute(
                """SELECT 1 FROM execution_bundle_members m
                     JOIN evidence e ON e.task_id = m.task_id
                    WHERE m.bundle_id = ? LIMIT 1""",
                (payload.bundle_id,),
            ).fetchone()
            or conn.execute(
                """SELECT 1 FROM execution_bundle_members m
                     JOIN claims c ON c.task_id = m.task_id
                    WHERE m.bundle_id = ? LIMIT 1""",
                (payload.bundle_id,),
            ).fetchone()
            or conn.execute(
                "SELECT 1 FROM bundle_review_verdicts WHERE bundle_id = ? LIMIT 1",
                (payload.bundle_id,),
            ).fetchone()
        ):
            return
        conn.execute(
            "UPDATE execution_bundles SET status = ?, updated_at = ? "
            "WHERE id = ? AND creation_event_id = ? AND status = ?",
            (
                BundleStatus.withdrawn.value,
                event_time.isoformat(),
                payload.bundle_id,
                payload.creation_event_id,
                BundleStatus.planned.value,
            ),
        )

    @staticmethod
    def _write_bundle_superseded(
        conn: sqlite3.Connection,
        payload: BundleSupersededPayload,
        event: Event,
    ) -> None:
        source = conn.execute(
            "SELECT creation_event_id, prd_id, status, coordinator, updated_at "
            "FROM execution_bundles "
            "WHERE id = ?",
            (payload.bundle_id,),
        ).fetchone()
        replacement = conn.execute(
            "SELECT prd_id, status, created_at, updated_at "
            "FROM execution_bundles WHERE id = ?",
            (payload.replacement_bundle_id,),
        ).fetchone()
        event_time = event.timestamp.astimezone(datetime.UTC)
        if (
            event.target_kind != "bundle"
            or event.target_id != payload.bundle_id
            or event.actor != payload.superseded_by_actor
            or payload.superseded_at != event_time
            or payload.bundle_id == payload.replacement_bundle_id
            or source is None
            or source[0] != payload.creation_event_id
            or source[3] != payload.superseded_by_actor
            or source[2] in {status.value for status in TERMINAL_BUNDLE_STATUSES}
            or datetime.datetime.fromisoformat(source[4]) > event_time
            or replacement is None
            or replacement[0] != source[1]
            or replacement[1] in {
                status.value for status in TERMINAL_BUNDLE_STATUSES
            }
            or max(
                datetime.datetime.fromisoformat(replacement[2]),
                datetime.datetime.fromisoformat(replacement[3]),
            )
            > event_time
        ):
            return
        active_claim = conn.execute(
            "SELECT id FROM bundle_claims WHERE bundle_id = ? AND status = 'active'",
            (payload.bundle_id,),
        ).fetchone()
        if active_claim is not None:
            SqliteBackend._write_bundle_claim_terminal(
                conn,
                bundle_claim_id=active_claim[0],
                bundle_id=payload.bundle_id,
                terminal_status="released",
                timestamp=event_time.isoformat(),
                reason=f"superseded by {payload.replacement_bundle_id}",
            )
        # Reopen only when the latest evidence belongs to the source
        # generation. A replacement may already have submitted newer evidence
        # before the redirect is recorded; never rewind that replacement state.
        conn.execute(
            """UPDATE tasks SET status = 'ready', updated_at = ?
                 WHERE status = 'needs_review'
                   AND id IN (
                       SELECT source.task_id
                         FROM execution_bundle_members source
                         JOIN execution_bundle_members replacement
                           ON replacement.task_id = source.task_id
                        WHERE source.bundle_id = ?
                          AND replacement.bundle_id = ?
                   )
                   AND (
                       SELECT c.bundle_claim_id
                         FROM evidence e
                         JOIN claims c ON c.id = e.claim_id
                        WHERE e.task_id = tasks.id
                        ORDER BY e.submitted_at DESC, e.id DESC
                        LIMIT 1
                   ) IN (
                       SELECT id FROM bundle_claims WHERE bundle_id = ?
                   )""",
            (
                event_time.isoformat(),
                payload.bundle_id,
                payload.replacement_bundle_id,
                payload.bundle_id,
            ),
        )
        conn.execute(
            "UPDATE execution_bundles SET status = 'superseded', superseded_by = ?, "
            "updated_at = ? WHERE id = ? AND creation_event_id = ?",
            (
                payload.replacement_bundle_id,
                event_time.isoformat(),
                payload.bundle_id,
                payload.creation_event_id,
            ),
        )

    @staticmethod
    def _check_bundle_plan_acknowledged(
        conn: sqlite3.Connection,
        payload: BundlePlanAcknowledgedPayload,
        event: EventDraft,
    ) -> None:
        if event.target_kind != "prd" or event.target_id != payload.prd_id:
            raise EventRejected("bundle.plan_acknowledged: event target mismatch.")
        if event.actor != payload.acknowledged_by:
            raise EventRejected("bundle.plan_acknowledged: event actor mismatch.")
        if payload.created_at != event.timestamp.astimezone(datetime.UTC):
            raise EventRejected(
                "bundle.plan_acknowledged: created_at must match event time."
            )
        if conn.execute(
            "SELECT 1 FROM prds WHERE id = ?", (payload.prd_id,)
        ).fetchone() is None:
            raise EventRejected("bundle.plan_acknowledged: PRD not found.")

    @staticmethod
    def _write_legacy_bundle_review_recorded(
        conn: sqlite3.Connection,
        payload: BundleReviewRecordedPayload,
        event: Event,
    ) -> None:
        """Project a canonical v12 verdict under the exact v12 acceptance rules."""
        if not SqliteBackend._bundle_generation_is_legacy(
            conn, payload.creation_event_id
        ):
            return
        row = conn.execute(
            "SELECT creation_event_id, coordinator, status, review_policy "
            "FROM execution_bundles WHERE id = ?",
            (payload.bundle_id,),
        ).fetchone()
        if (
            event.target_kind != "bundle"
            or event.target_id != payload.bundle_id
            or event.actor != payload.reviewed_by
            or payload.created_at != event.timestamp.astimezone(datetime.UTC)
            or row is None
            or row[0] != payload.creation_event_id
            or row[2] != BundleStatus.implemented_unreviewed.value
        ):
            return
        try:
            policy = BundleReviewPolicy.model_validate(json.loads(row[3]))
        except (TypeError, ValueError):
            return
        if (
            payload.reviewed_by == row[1]
            or payload.review_round > policy.max_rereviews + 1
            or (
                payload.decision is not ReviewDecision.approve
                and not (payload.notes and payload.notes.strip())
            )
        ):
            return
        active_claim = conn.execute(
            "SELECT lease_expires_at FROM bundle_claims WHERE bundle_id = ? "
            "AND status = 'active'",
            (payload.bundle_id,),
        ).fetchone()
        if active_claim is None or datetime.datetime.fromisoformat(
            active_claim[0]
        ) < event.timestamp.astimezone(datetime.UTC):
            return
        max_round = conn.execute(
            "SELECT COALESCE(MAX(review_round), 0) FROM bundle_review_verdicts "
            "WHERE bundle_id = ? AND creation_event_id = ? "
            "AND disposition_event_id = 'legacy-unbound'",
            (payload.bundle_id, payload.creation_event_id),
        ).fetchone()[0]
        if payload.review_round > max_round + 1:
            return
        if payload.review_round == max_round + 1 and max_round > 0 and not (
            SqliteBackend._bundle_review_round_complete_with_blocker(
                conn,
                payload.bundle_id,
                payload.creation_event_id,
                "legacy-unbound",
                max_round,
                policy,
                row[1],
            )
        ):
            return
        duplicate = conn.execute(
            "SELECT 1 FROM bundle_review_verdicts WHERE id = ? OR "
            "(bundle_id = ? AND creation_event_id = ? "
            "AND disposition_event_id = 'legacy-unbound' "
            "AND review_round = ? AND reviewed_by = ?)",
            (
                payload.id,
                payload.bundle_id,
                payload.creation_event_id,
                payload.review_round,
                payload.reviewed_by,
            ),
        ).fetchone()
        if duplicate is not None:
            return
        round_count = conn.execute(
            "SELECT COUNT(*) FROM bundle_review_verdicts WHERE bundle_id = ? "
            "AND creation_event_id = ? AND disposition_event_id = 'legacy-unbound' "
            "AND review_round = ?",
            (
                payload.bundle_id,
                payload.creation_event_id,
                payload.review_round,
            ),
        ).fetchone()[0]
        if round_count >= max(3, policy.max_reviews):
            return
        conn.execute(
            "INSERT INTO bundle_review_verdicts "
            "(id, bundle_id, creation_event_id, disposition_event_id, "
            "review_round, angle, reviewed_by, decision, notes, created_at) "
            "VALUES (?, ?, ?, 'legacy-unbound', ?, ?, ?, ?, ?, ?)",
            (
                payload.id,
                payload.bundle_id,
                payload.creation_event_id,
                payload.review_round,
                payload.angle.strip().lower(),
                payload.reviewed_by,
                payload.decision.value,
                payload.notes,
                payload.created_at.isoformat(),
            ),
        )

    @staticmethod
    def _write_bundle_review_recorded(
        conn: sqlite3.Connection,
        payload: BundleReviewRecordedPayload,
        event: Event,
    ) -> None:
        if payload.disposition_event_id is None:
            SqliteBackend._write_legacy_bundle_review_recorded(conn, payload, event)
            return
        row = conn.execute(
            "SELECT creation_event_id, coordinator, status, review_policy, "
            "review_disposition_event_id, updated_at "
            "FROM execution_bundles WHERE id = ?",
            (payload.bundle_id,),
        ).fetchone()
        disposition_event_id = payload.disposition_event_id or "legacy-unbound"
        event_time = event.timestamp.astimezone(datetime.UTC)
        if (
            event.target_kind != "bundle"
            or event.target_id != payload.bundle_id
            or event.actor != payload.reviewed_by
            or payload.created_at != event_time
            or row is None
            or row[0] != payload.creation_event_id
            or (
                payload.disposition_event_id is not None
                and row[4] != payload.disposition_event_id
            )
            or row[2] != BundleStatus.implemented_unreviewed.value
            or datetime.datetime.fromisoformat(row[5]) > event_time
        ):
            return
        try:
            policy = BundleReviewPolicy.model_validate(json.loads(row[3]))
        except (TypeError, ValueError):
            return
        if (
            payload.reviewed_by == row[1]
            or payload.review_round > policy.max_rereviews + 1
            or (
                payload.decision is not ReviewDecision.approve
                and not (payload.notes and payload.notes.strip())
            )
        ):
            return
        active_claim = conn.execute(
            "SELECT lease_expires_at, created_at, last_heartbeat_at "
            "FROM bundle_claims WHERE bundle_id = ? AND status = 'active'",
            (payload.bundle_id,),
        ).fetchone()
        if (
            active_claim is None
            or datetime.datetime.fromisoformat(active_claim[0]) < event_time
            or max(
                datetime.datetime.fromisoformat(active_claim[1]),
                datetime.datetime.fromisoformat(active_claim[2]),
            )
            > event_time
        ):
            return
        max_round = conn.execute(
            "SELECT COALESCE(MAX(review_round), 0) FROM bundle_review_verdicts "
            "WHERE bundle_id = ? AND creation_event_id = ? "
            "AND disposition_event_id = ?",
            (
                payload.bundle_id,
                payload.creation_event_id,
                disposition_event_id,
            ),
        ).fetchone()[0]
        if payload.review_round > max_round + 1:
            return
        if payload.review_round == max_round + 1 and max_round > 0 and not (
            SqliteBackend._bundle_review_round_complete_with_blocker(
                conn,
                payload.bundle_id,
                payload.creation_event_id,
                disposition_event_id,
                max_round,
                policy,
                row[1],
            )
        ):
            return
        duplicate = conn.execute(
            "SELECT 1 FROM bundle_review_verdicts WHERE id = ? OR "
            "(bundle_id = ? AND creation_event_id = ? AND disposition_event_id = ? "
            "AND review_round = ? "
            "AND reviewed_by = ?)",
            (
                payload.id,
                payload.bundle_id,
                payload.creation_event_id,
                disposition_event_id,
                payload.review_round,
                payload.reviewed_by,
            ),
        ).fetchone()
        if duplicate is not None:
            return
        round_count = conn.execute(
            "SELECT COUNT(*) FROM bundle_review_verdicts WHERE bundle_id = ? "
            "AND creation_event_id = ? AND disposition_event_id = ? "
            "AND review_round = ?",
            (
                payload.bundle_id,
                payload.creation_event_id,
                disposition_event_id,
                payload.review_round,
            ),
        ).fetchone()[0]
        if round_count >= max(3, policy.max_reviews):
            return
        conn.execute(
            "INSERT INTO bundle_review_verdicts "
            "(id, bundle_id, creation_event_id, disposition_event_id, "
            "review_round, angle, reviewed_by, decision, notes, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                payload.id,
                payload.bundle_id,
                payload.creation_event_id,
                disposition_event_id,
                payload.review_round,
                payload.angle.strip().lower(),
                payload.reviewed_by,
                payload.decision.value,
                payload.notes,
                payload.created_at.isoformat(),
            ),
        )

    def _bundle_member_contexts_match(
        self, conn: sqlite3.Connection, payload: BundleClaimedPayload,
    ) -> bool:
        """Validate persisted child bindings identically for append and replay."""
        from anvil.claims.progress_attestation import (
            ProgressAttestationError,
            canonical_progress_path,
        )

        repository_binding: tuple[str, str] | None = None
        for member in payload.member_claims:
            generation = conn.execute(
                "SELECT COALESCE(MAX(generation), 0) + 1 FROM claims WHERE task_id = ?",
                (member.task_id,),
            ).fetchone()[0]
            if member.generation is not None and member.generation != generation:
                return False
            context = member.attestation_context
            if context is None:
                continue  # Historical bundle claims did not capture this context.
            task_row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?",
                (member.task_id,),
            ).fetchone()
            if task_row is None:
                return False
            try:
                task = self._row_to_task(task_row, conn)
                if context.task_revision != task_snapshot_revision(task):
                    return False
                paths = [canonical_progress_path(path) for path in task.likely_files]
            except (CanonicalJsonRefusal, ProgressAttestationError, TypeError, ValueError):
                return False
            prd = conn.execute("SELECT revision FROM prds WHERE id = ?", (task.prd_id,)).fetchone()
            if prd is None or (context.prd_id, context.prd_revision) != (task.prd_id, prd[0]):
                return False
            if [entry.path for entry in context.expected_paths] != paths:
                return False
            binding = (context.repository_id, context.claim_start_sha)
            if repository_binding is not None and binding != repository_binding:
                return False
            repository_binding = binding
            if (
                payload.git_metadata is not None
                and context.claim_start_sha != payload.git_metadata.claim_start_sha
            ):
                return False
        return True

    @staticmethod
    def _active_claims_for_bundle_conflict_check(
        conn: sqlite3.Connection,
        member_ids: list[str],
        expected_files: list[str],
        bundle_groups: set[str],
    ) -> list[sqlite3.Row]:
        query = (
            "SELECT c.id, c.task_id, c.expected_files, t.conflict_groups "
            "FROM claims c JOIN tasks t ON t.id = c.task_id "
            "WHERE c.status = 'active'"
        )
        parameters: tuple[str, ...] = ()
        if not expected_files and not bundle_groups:
            # Empty file/group unions can only conflict on member identity.
            # The existing (task_id, status) index avoids unrelated claims.
            placeholders = ",".join("?" for _ in member_ids)
            query += f" AND c.task_id IN ({placeholders})"
            parameters = tuple(member_ids)
        return conn.execute(query + " ORDER BY c.id", parameters).fetchall()

    def _check_bundle_claimed(
        self,
        conn: sqlite3.Connection,
        payload: BundleClaimedPayload,
        event: EventDraft,
    ) -> None:
        """Validate the complete coordinator reservation on a fresh snapshot."""
        if event.target_kind != "bundle" or event.target_id != payload.bundle_id:
            raise EventRejected(
                f"bundle.claimed: event target must be bundle '{payload.bundle_id}'."
            )
        if event.actor != payload.claimed_by:
            raise EventRejected("bundle.claimed: event actor must be the coordinator.")
        event_time = event.timestamp.astimezone(datetime.UTC)
        if payload.created_at != event_time or payload.last_heartbeat_at != event_time:
            raise EventRejected(
                "bundle.claimed: creation and heartbeat must match the event timestamp."
            )
        if payload.lease_expires_at <= event_time:
            raise EventRejected("bundle.claimed: lease must expire in the future.")
        conn.execute("BEGIN IMMEDIATE")
        try:
            self._validate_new_actor_locked(
                conn, payload.claimed_by, action="bundle.claimed"
            )
            row = conn.execute(
                "SELECT creation_event_id, coordinator, status, throughput_budget, "
                "created_at, updated_at "
                "FROM execution_bundles WHERE id = ?",
                (payload.bundle_id,),
            ).fetchone()
            if row is None:
                raise EventRejected(
                    f"bundle.claimed: bundle '{payload.bundle_id}' not found."
                )
            if row[0] != payload.creation_event_id:
                raise EventRejected("bundle.claimed: creation event does not match.")
            if payload.expected_scope_digest is not None:
                from anvil.bundles.execution import bundle_execution_scope_digest

                if (
                    bundle_execution_scope_digest(self, payload.bundle_id)
                    != payload.expected_scope_digest
                ):
                    raise EventRejected(
                        "bundle_scope_changed: refresh the execution plan before claiming."
                    )
            if row[1] != payload.claimed_by:
                raise EventRejected(
                    f"bundle.claimed: coordinator is '{row[1]}', not "
                    f"'{payload.claimed_by}'."
                )
            if row[2] != BundleStatus.planned.value:
                raise EventRejected(
                    f"bundle.claimed: bundle status is '{row[2]}', expected 'planned'."
                )
            if max(
                datetime.datetime.fromisoformat(row[4]),
                datetime.datetime.fromisoformat(row[5]),
            ) > event_time:
                raise EventRejected("bundle.claimed: claim predates bundle state.")
            if conn.execute(
                "SELECT 1 FROM bundle_claims WHERE bundle_id = ? AND status = 'active'",
                (payload.bundle_id,),
            ).fetchone():
                raise EventRejected("bundle.claimed: bundle already has a claim.")
            if conn.execute(
                "SELECT 1 FROM bundle_claims WHERE id = ?", (payload.id,)
            ).fetchone():
                raise EventRejected(
                    f"bundle.claimed: claim id '{payload.id}' already exists."
                )
            member_claim_ids = [member.id for member in payload.member_claims]
            claim_placeholders = ",".join("?" for _ in member_claim_ids)
            collided_ids = [
                row[0]
                for row in conn.execute(
                    f"SELECT id FROM claims WHERE id IN ({claim_placeholders})",
                    tuple(member_claim_ids),
                ).fetchall()
            ]
            if collided_ids:
                raise EventRejected(
                    f"bundle.claimed: member claim ids already exist: {collided_ids}."
                )

            member_rows = conn.execute(
                "SELECT m.task_id, t.status, t.dependencies, t.likely_files, "
                "t.conflict_groups FROM execution_bundle_members m "
                "JOIN tasks t ON t.id = m.task_id WHERE m.bundle_id = ? "
                "ORDER BY m.position",
                (payload.bundle_id,),
            ).fetchall()
            member_ids = [member[0] for member in member_rows]
            member_set = set(member_ids)
            supplied_ids = [member.task_id for member in payload.member_claims]
            if payload.expected_scope_digest is not None and any(
                dependency in member_set
                for member in member_rows for dependency in json.loads(member[2] or "[]")
            ):
                raise EventRejected(
                    "bundle_internal_dependencies: scoped execution requires independent members."
                )
            for member_id in member_ids:
                self._check_invalidation_claim_actor(conn, member_id, payload.claimed_by)
            if supplied_ids != member_ids:
                raise EventRejected(
                    "bundle.claimed: member claims must match stored member order."
                )
            if not self._bundle_member_contexts_match(conn, payload):
                raise EventRejected("bundle.claimed: member claim context or generation mismatch.")
            not_ready = [row[0] for row in member_rows if row[1] != "ready"]
            if not_ready:
                raise EventRejected(
                    f"bundle.claimed: member tasks are not ready: {not_ready}."
                )
            member_placeholders = ",".join("?" for _ in member_ids)
            for (member_prd_id,) in conn.execute(
                "SELECT DISTINCT COALESCE(prd_id, ?) FROM tasks "
                f"WHERE id IN ({member_placeholders}) ORDER BY 1",
                (DEFAULT_PRD_ID, *member_ids),
            ).fetchall():
                stale_graph = self._prd_task_graph_stale_reason(conn, member_prd_id)
                if stale_graph is not None:
                    raise EventRejected(f"bundle.claimed: {stale_graph}")
            graph = analyze_bundle_graph(
                member_ids,
                {member[0]: json.loads(member[2] or "[]") for member in member_rows},
            )
            if graph.dependency_cycle:
                raise EventRejected(
                    "bundle.claimed: member dependency cycle: "
                    + " -> ".join(graph.dependency_cycle)
                    + "."
                )
            throughput_budget = json.loads(row[3] or "{}")
            max_tasks = int(throughput_budget.get("max_tasks", 12))
            if len(member_ids) > max_tasks:
                raise EventRejected(
                    f"bundle.claimed: {len(member_ids)} members exceed "
                    f"max_tasks {max_tasks}."
                )
            max_serial_stages = int(throughput_budget.get("max_serial_stages", 6))
            if graph.critical_path_depth > max_serial_stages:
                raise EventRejected(
                    f"bundle.claimed: critical path {graph.critical_path_depth} "
                    f"exceeds max_serial_stages {max_serial_stages}."
                )

            members = set(member_ids)
            external_dependencies: list[str] = []
            expected_files: list[str] = []
            bundle_groups: set[str] = set()
            for member in member_rows:
                for dependency in json.loads(member[2] or "[]"):
                    if dependency not in members and dependency not in external_dependencies:
                        external_dependencies.append(dependency)
                for file_path in json.loads(member[3] or "[]"):
                    if file_path not in expected_files:
                        expected_files.append(file_path)
                bundle_groups.update(json.loads(member[4] or "[]"))
            if payload.expected_files != expected_files:
                raise EventRejected(
                    "bundle.claimed: expected_files must equal the ordered member union."
                )
            if external_dependencies:
                placeholders = ",".join("?" for _ in external_dependencies)
                dep_rows = conn.execute(
                    f"SELECT id, status FROM tasks WHERE id IN ({placeholders})",
                    tuple(external_dependencies),
                ).fetchall()
                dep_status = {dep[0]: dep[1] for dep in dep_rows}
                blocked = [
                    dep for dep in external_dependencies if dep_status.get(dep) != "done"
                ]
                if blocked:
                    raise EventRejected(
                        f"bundle.claimed: external dependencies are not done: {blocked}."
                    )

            active_rows = self._active_claims_for_bundle_conflict_check(
                conn, member_ids, expected_files, bundle_groups,
            )
            conflicts: list[str] = []
            expected_set = canonical_claim_file_scope(expected_files)
            for active in active_rows:
                overlap = expected_set and expected_set.intersection(
                    canonical_claim_file_scope(json.loads(active[2] or "[]"))
                )
                group_overlap = sorted(
                    bundle_groups & set(json.loads(active[3] or "[]"))
                )
                if active[1] in members or overlap or group_overlap:
                    conflicts.append(active[0])
            if conflicts:
                raise EventRejected(
                    f"bundle.claimed: conflicts with active claims: {conflicts}."
                )
        except BundlePlanningError as exc:
            raise EventRejected(f"bundle.claimed: invalid claim file scope: {exc}") from exc
        finally:
            conn.execute("COMMIT")

    def _write_bundle_claimed(
        self,
        conn: sqlite3.Connection,
        payload: BundleClaimedPayload,
        event: Event,
    ) -> None:
        if event.target_kind != "bundle" or event.target_id != payload.bundle_id:
            return
        event_time = event.timestamp.astimezone(datetime.UTC)
        if (
            event.actor != payload.claimed_by
            or payload.created_at != event_time
            or payload.last_heartbeat_at != event_time
            or payload.lease_expires_at <= event_time
        ):
            return
        bundle_row = conn.execute(
            "SELECT status, creation_event_id, throughput_budget, coordinator, "
            "created_at, updated_at "
            "FROM execution_bundles WHERE id = ?",
            (payload.bundle_id,),
        ).fetchone()
        if (
            bundle_row is None
            or bundle_row[0] != "planned"
            or bundle_row[1] != payload.creation_event_id
            or bundle_row[3] != payload.claimed_by
            or datetime.datetime.fromisoformat(bundle_row[4]) > event_time
            or datetime.datetime.fromisoformat(bundle_row[5]) > event_time
            or conn.execute(
                "SELECT 1 FROM bundle_claims WHERE bundle_id = ? AND status = 'active'",
                (payload.bundle_id,),
            ).fetchone()
        ):
            return
        if payload.expected_scope_digest is not None:
            from anvil.bundles.execution import bundle_execution_scope_digest

            if (
                bundle_execution_scope_digest(self, payload.bundle_id)
                != payload.expected_scope_digest
            ):
                return
        member_ids = [member.task_id for member in payload.member_claims]
        placeholders = ",".join("?" for _ in member_ids)
        if conn.execute(
            "SELECT 1 FROM bundle_claims WHERE id = ?", (payload.id,)
        ).fetchone():
            return
        child_ids = [member.id for member in payload.member_claims]
        child_placeholders = ",".join("?" for _ in child_ids)
        if conn.execute(
            f"SELECT 1 FROM claims WHERE id IN ({child_placeholders}) LIMIT 1",
            tuple(child_ids),
        ).fetchone():
            return
        replay_members = conn.execute(
            "SELECT m.task_id, t.status, t.dependencies, t.likely_files, "
            "t.conflict_groups FROM execution_bundle_members m "
            "JOIN tasks t ON t.id = m.task_id WHERE m.bundle_id = ? "
            "ORDER BY m.position",
            (payload.bundle_id,),
        ).fetchall()
        if [row[0] for row in replay_members] != member_ids:
            return
        if not self._bundle_member_contexts_match(conn, payload):
            return
        member_set = set(member_ids)
        if payload.expected_scope_digest is not None and any(
            dependency in member_set
            for member in replay_members for dependency in json.loads(member[2] or "[]")
        ):
            return
        graph = analyze_bundle_graph(
            member_ids,
            {row[0]: json.loads(row[2] or "[]") for row in replay_members},
        )
        throughput_budget = json.loads(bundle_row[2] or "{}")
        if (
            len(member_ids) > int(throughput_budget.get("max_tasks", 12))
            or graph.dependency_cycle
            or graph.critical_path_depth
            > int(throughput_budget.get("max_serial_stages", 6))
        ):
            return
        expected_files: list[str] = []
        external_dependencies: list[str] = []
        bundle_groups: set[str] = set()
        member_set = set(member_ids)
        for replay_member in replay_members:
            for dependency in json.loads(replay_member[2] or "[]"):
                if dependency not in member_set and dependency not in external_dependencies:
                    external_dependencies.append(dependency)
            for path in json.loads(replay_member[3] or "[]"):
                if path not in expected_files:
                    expected_files.append(path)
            bundle_groups.update(json.loads(replay_member[4] or "[]"))
        if expected_files != payload.expected_files:
            return
        if external_dependencies:
            dep_placeholders = ",".join("?" for _ in external_dependencies)
            dep_rows = conn.execute(
                f"SELECT id, status FROM tasks WHERE id IN ({dep_placeholders})",
                tuple(external_dependencies),
            ).fetchall()
            dep_status = {row[0]: row[1] for row in dep_rows}
            if any(dep_status.get(dep) != "done" for dep in external_dependencies):
                return
        try:
            expected_set = canonical_claim_file_scope(expected_files)
            for active in self._active_claims_for_bundle_conflict_check(
                conn, member_ids, expected_files, bundle_groups,
            ):
                if (
                    active[1] in member_set
                    or (expected_set and expected_set.intersection(
                        canonical_claim_file_scope(json.loads(active[2] or "[]"))
                    ))
                    or bundle_groups.intersection(json.loads(active[3] or "[]"))
                ):
                    return
        except BundlePlanningError:
            return
        if conn.execute(
            f"SELECT 1 FROM tasks WHERE id IN ({placeholders}) "
            "AND status != 'ready' LIMIT 1",
            tuple(member_ids),
        ).fetchone() or conn.execute(
            f"SELECT 1 FROM claims WHERE task_id IN ({placeholders}) "
            "AND status = 'active' LIMIT 1",
            tuple(member_ids),
        ).fetchone():
            return
        try:
            for member_id in member_ids:
                self._check_invalidation_claim_actor(conn, member_id, payload.claimed_by)
        except EventRejected as exc:
            raise TransactionAborted(str(exc)) from exc
        member_claim_ids = {
            member.task_id: member.id for member in payload.member_claims
        }
        conn.execute(
            """INSERT INTO bundle_claims
               (id, bundle_id, claimed_by, status, branch, worktree_path,
                git_metadata, session_id, expected_files, member_claim_ids, created_at,
                lease_expires_at, last_heartbeat_at, expected_scope_digest,
                released_at, release_reason)
               VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)""",
            (
                payload.id,
                payload.bundle_id,
                payload.claimed_by,
                payload.branch,
                payload.worktree_path,
                (
                    json.dumps(
                        payload.git_metadata.model_dump(mode="json"),
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    if payload.git_metadata is not None
                    else None
                ),
                payload.session_id,
                json.dumps(payload.expected_files),
                json.dumps(member_claim_ids, sort_keys=True),
                payload.created_at.isoformat(),
                payload.lease_expires_at.isoformat(),
                payload.last_heartbeat_at.isoformat(),
                payload.expected_scope_digest,
            ),
        )
        member_rows = conn.execute(
            "SELECT m.task_id, t.likely_files FROM execution_bundle_members m "
            "JOIN tasks t ON t.id = m.task_id WHERE m.bundle_id = ? "
            "ORDER BY m.position",
            (payload.bundle_id,),
        ).fetchall()
        claims_by_task = {member.task_id: member for member in payload.member_claims}
        for task_id, likely_files_json in member_rows:
            member = claims_by_task[task_id]
            claim_id = member.id
            context = member.attestation_context
            conn.execute(
                """INSERT INTO claims
                   (id, task_id, claimed_by, claim_type, status, branch,
                    worktree_path, git_metadata, session_id, bundle_claim_id, expected_files,
                    generation, attestation_context,
                    created_at, lease_expires_at, last_heartbeat_at,
                    released_at, release_reason)
                   VALUES (?, ?, ?, 'task', 'active', ?, ?, ?, ?, ?, ?,
                           (SELECT COALESCE(MAX(generation), 0) + 1
                              FROM claims WHERE task_id = ?),
                           ?, ?, ?, ?, NULL, NULL)""",
                (
                    claim_id,
                    task_id,
                    payload.claimed_by,
                    payload.branch,
                    payload.worktree_path,
                    (
                        json.dumps(
                            payload.git_metadata.model_dump(mode="json"),
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                        if payload.git_metadata is not None
                        else None
                    ),
                    payload.session_id,
                    payload.id,
                    json.dumps([entry.path for entry in context.expected_paths])
                    if context is not None else likely_files_json or "[]",
                    task_id,
                    json.dumps(context.model_dump(mode="json"), sort_keys=True)
                    if context is not None else None,
                    payload.created_at.isoformat(),
                    payload.lease_expires_at.isoformat(),
                    payload.last_heartbeat_at.isoformat(),
                ),
            )
            conn.execute(
                "INSERT INTO claim_replay_lineages "
                "(claim_id, creation_fingerprint) VALUES (?, ?)",
                (claim_id, f"bundle-child:{payload.id}:{task_id}"),
            )
            conn.execute(
                "UPDATE tasks SET status = 'claimed', updated_at = ? "
                "WHERE id = ? AND status = 'ready'",
                (event.timestamp.astimezone(datetime.UTC).isoformat(), task_id),
            )
        conn.execute(
            "UPDATE execution_bundles SET status = 'active', branch = ?, "
            "worktree_path = ?, updated_at = ? WHERE id = ? "
            "AND creation_event_id = ? AND status = 'planned'",
            (
                payload.branch,
                payload.worktree_path,
                event.timestamp.astimezone(datetime.UTC).isoformat(),
                payload.bundle_id,
                payload.creation_event_id,
            ),
        )

    @staticmethod
    def _check_bundle_progress_noted(
        conn: sqlite3.Connection,
        payload: BundleProgressNotedPayload,
        event: EventDraft,
    ) -> None:
        if event.target_kind != "bundle" or event.target_id != payload.bundle_id:
            raise EventRejected("bundle.progress_noted: event target mismatch.")
        if event.actor != payload.actor:
            raise EventRejected("bundle.progress_noted: event actor mismatch.")
        if payload.noted_at != event.timestamp.astimezone(datetime.UTC):
            raise EventRejected("bundle.progress_noted: noted_at must match event time.")
        row = conn.execute(
            "SELECT b.creation_event_id, b.status, c.id, c.claimed_by, c.status, "
            "c.lease_expires_at "
            "FROM execution_bundles b JOIN bundle_claims c ON c.bundle_id = b.id "
            "WHERE b.id = ?",
            (payload.bundle_id,),
        ).fetchone()
        if row is None:
            raise EventRejected("bundle.progress_noted: active claim not found.")
        if (
            row[0] != payload.creation_event_id
            or row[1] != "active"
            or row[2] != payload.bundle_claim_id
            or row[3] != payload.actor
            or row[4] != "active"
        ):
            raise EventRejected("bundle.progress_noted: coordinator claim mismatch.")
        if datetime.datetime.fromisoformat(row[5]) < event.timestamp.astimezone(
            datetime.UTC
        ):
            raise EventRejected("bundle.progress_noted: coordinator lease has expired.")
        members = {
            member[0]
            for member in conn.execute(
                "SELECT task_id FROM execution_bundle_members WHERE bundle_id = ?",
                (payload.bundle_id,),
            ).fetchall()
        }
        outside = [task for task in payload.member_task_ids if task not in members]
        if outside:
            raise EventRejected(
                f"bundle.progress_noted: non-member tasks referenced: {outside}."
            )

    @staticmethod
    def _bundle_claim_lifecycle_row(
        conn: sqlite3.Connection, bundle_claim_id: str, bundle_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT claimed_by, status, lease_expires_at, last_heartbeat_at "
            "FROM bundle_claims WHERE id = ? AND bundle_id = ?",
            (bundle_claim_id, bundle_id),
        ).fetchone()

    def _check_bundle_claim_renewed(
        self,
        conn: sqlite3.Connection,
        payload: BundleClaimRenewedPayload,
        event: EventDraft,
    ) -> None:
        if event.target_kind != "bundle" or event.target_id != payload.bundle_id:
            raise EventRejected("bundle.claim_renewed: event target mismatch.")
        if event.actor != payload.renewed_by:
            raise EventRejected("bundle.claim_renewed: event actor mismatch.")
        row = self._bundle_claim_lifecycle_row(
            conn, payload.bundle_claim_id, payload.bundle_id
        )
        if row is None or row[1] != "active":
            raise EventRejected("bundle.claim_renewed: active claim not found.")
        if row[0] != payload.renewed_by:
            raise EventRejected("bundle.claim_renewed: only the coordinator may renew.")
        event_time = event.timestamp.astimezone(datetime.UTC)
        if payload.last_heartbeat_at != event_time:
            raise EventRejected("bundle.claim_renewed: heartbeat must match event time.")
        if datetime.datetime.fromisoformat(row[2]) < event_time:
            raise EventRejected("bundle.claim_renewed: claim lease has expired.")
        if datetime.datetime.fromisoformat(row[3]) >= event_time:
            raise EventRejected("bundle.claim_renewed: heartbeat must move forward.")
        if payload.lease_expires_at <= datetime.datetime.fromisoformat(row[2]):
            raise EventRejected("bundle.claim_renewed: new expiry must extend the lease.")
        if payload.lease_expires_at <= payload.last_heartbeat_at:
            raise EventRejected("bundle.claim_renewed: expiry must follow heartbeat.")

    @staticmethod
    def _write_bundle_claim_renewed(
        conn: sqlite3.Connection,
        payload: BundleClaimRenewedPayload,
        event: Event,
    ) -> None:
        if event.target_kind != "bundle" or event.target_id != payload.bundle_id:
            return
        row = conn.execute(
            "SELECT claimed_by, lease_expires_at, last_heartbeat_at FROM bundle_claims "
            "WHERE id = ? AND bundle_id = ? AND status = 'active'",
            (payload.bundle_claim_id, payload.bundle_id),
        ).fetchone()
        event_time = event.timestamp.astimezone(datetime.UTC)
        if (
            row is None
            or event.actor != payload.renewed_by
            or row[0] != payload.renewed_by
            or payload.last_heartbeat_at != event_time
            or datetime.datetime.fromisoformat(row[1]) < event_time
            or datetime.datetime.fromisoformat(row[2]) >= event_time
            or payload.lease_expires_at <= event_time
            or payload.lease_expires_at <= datetime.datetime.fromisoformat(row[1])
        ):
            return
        cursor = conn.execute(
            "UPDATE bundle_claims SET lease_expires_at = ?, last_heartbeat_at = ? "
            "WHERE id = ? AND bundle_id = ? AND status = 'active'",
            (
                payload.lease_expires_at.isoformat(),
                payload.last_heartbeat_at.isoformat(),
                payload.bundle_claim_id,
                payload.bundle_id,
            ),
        )
        if cursor.rowcount != 1:
            return
        conn.execute(
            "UPDATE claims SET lease_expires_at = ?, last_heartbeat_at = ? "
            "WHERE bundle_claim_id = ? AND status = 'active'",
            (
                payload.lease_expires_at.isoformat(),
                payload.last_heartbeat_at.isoformat(),
                payload.bundle_claim_id,
            ),
        )

    def _check_bundle_claim_released(
        self,
        conn: sqlite3.Connection,
        payload: BundleClaimReleasedPayload,
        event: EventDraft,
    ) -> None:
        if event.target_kind != "bundle" or event.target_id != payload.bundle_id:
            raise EventRejected("bundle.claim_released: event target mismatch.")
        if event.actor != payload.released_by:
            raise EventRejected("bundle.claim_released: event actor mismatch.")
        row = conn.execute(
            "SELECT c.claimed_by, c.status, c.created_at, c.last_heartbeat_at, "
            "b.updated_at FROM bundle_claims c "
            "JOIN execution_bundles b ON b.id = c.bundle_id "
            "WHERE c.id = ? AND c.bundle_id = ?",
            (payload.bundle_claim_id, payload.bundle_id),
        ).fetchone()
        if row is None:
            raise EventRejected("bundle.claim_released: active claim not found.")
        if not payload.force and row[0] != payload.released_by:
            raise EventRejected("bundle.claim_released: only the coordinator may release.")
        if row[1] != "active":
            raise IdempotentNoOp("bundle coordinator claim is already terminal")
        event_time = event.timestamp.astimezone(datetime.UTC)
        if max(
            datetime.datetime.fromisoformat(row[2]),
            datetime.datetime.fromisoformat(row[3]),
            datetime.datetime.fromisoformat(row[4]),
        ) > event_time:
            raise EventRejected("bundle.claim_released: release predates claim state.")

    @staticmethod
    def _write_bundle_claim_released(
        conn: sqlite3.Connection,
        payload: BundleClaimReleasedPayload,
        event: Event,
    ) -> None:
        row = conn.execute(
            "SELECT c.claimed_by, c.created_at, c.last_heartbeat_at, b.updated_at "
            "FROM bundle_claims c JOIN execution_bundles b ON b.id = c.bundle_id "
            "WHERE c.id = ? AND c.bundle_id = ? AND c.status = 'active'",
            (payload.bundle_claim_id, payload.bundle_id),
        ).fetchone()
        event_time = event.timestamp.astimezone(datetime.UTC)
        if (
            event.target_kind != "bundle"
            or event.target_id != payload.bundle_id
            or event.actor != payload.released_by
            or row is None
            or (not payload.force and row[0] != payload.released_by)
            or max(
                datetime.datetime.fromisoformat(row[1]),
                datetime.datetime.fromisoformat(row[2]),
                datetime.datetime.fromisoformat(row[3]),
            )
            > event_time
        ):
            return
        SqliteBackend._write_bundle_claim_terminal(
            conn,
            bundle_claim_id=payload.bundle_claim_id,
            bundle_id=payload.bundle_id,
            terminal_status="force_released" if payload.force else "released",
            timestamp=event_time.isoformat(),
            reason=payload.release_reason,
        )

    def _check_bundle_claim_stale(
        self,
        conn: sqlite3.Connection,
        payload: BundleClaimStalePayload,
        event: EventDraft,
    ) -> None:
        if event.target_kind != "bundle" or event.target_id != payload.bundle_id:
            raise EventRejected("bundle.claim_stale: event target mismatch.")
        if event.actor != payload.actor:
            raise EventRejected("bundle.claim_stale: event actor mismatch.")
        if payload.detected_at != event.timestamp.astimezone(datetime.UTC):
            raise EventRejected("bundle.claim_stale: detected_at must match event time.")
        row = self._bundle_claim_lifecycle_row(
            conn, payload.bundle_claim_id, payload.bundle_id
        )
        if row is None or row[1] != "active":
            raise EventRejected("bundle.claim_stale: active claim not found.")
        if datetime.datetime.fromisoformat(row[2]) >= payload.detected_at:
            raise EventRejected("bundle.claim_stale: lease has not expired.")

    @staticmethod
    def _write_bundle_claim_stale(
        conn: sqlite3.Connection,
        payload: BundleClaimStalePayload,
        event: Event,
    ) -> None:
        row = conn.execute(
            "SELECT lease_expires_at FROM bundle_claims WHERE id = ? "
            "AND bundle_id = ? AND status = 'active'",
            (payload.bundle_claim_id, payload.bundle_id),
        ).fetchone()
        event_time = event.timestamp.astimezone(datetime.UTC)
        if (
            event.target_kind != "bundle"
            or event.target_id != payload.bundle_id
            or event.actor != payload.actor
            or payload.detected_at != event_time
            or row is None
            or datetime.datetime.fromisoformat(row[0]) >= event_time
        ):
            return
        SqliteBackend._write_bundle_claim_terminal(
            conn,
            bundle_claim_id=payload.bundle_claim_id,
            bundle_id=payload.bundle_id,
            terminal_status="stale",
            timestamp=event_time.isoformat(),
            reason="lease_expired",
        )

    @staticmethod
    def _write_bundle_claim_terminal(
        conn: sqlite3.Connection,
        *,
        bundle_claim_id: str,
        bundle_id: str,
        terminal_status: str,
        timestamp: str,
        reason: str | None,
    ) -> None:
        active_tasks = [
            row[0]
            for row in conn.execute(
                "SELECT task_id FROM claims WHERE bundle_claim_id = ? "
                "AND status = 'active' ORDER BY task_id",
                (bundle_claim_id,),
            ).fetchall()
        ]
        conn.execute(
            "UPDATE bundle_claims SET status = ?, released_at = ?, "
            "release_reason = ? WHERE id = ? AND bundle_id = ? AND status = 'active'",
            (terminal_status, timestamp, reason, bundle_claim_id, bundle_id),
        )
        conn.execute(
            "UPDATE claims SET status = ?, released_at = ?, release_reason = ? "
            "WHERE bundle_claim_id = ? AND status = 'active'",
            (terminal_status, timestamp, reason, bundle_claim_id),
        )
        for task_id in active_tasks:
            conn.execute(
                "UPDATE tasks SET status = 'ready', updated_at = ? WHERE id = ? "
                "AND status IN ('claimed', 'in_progress', 'blocked')",
                (timestamp, task_id),
            )
        conn.execute(
            "UPDATE execution_bundles SET status = 'replan_required', updated_at = ? "
            "WHERE id = ? AND status = 'active'",
            (timestamp, bundle_id),
        )

    @staticmethod
    def _normalize_task_payload_shape(task_dict: dict[str, Any]) -> dict[str, Any]:
        """Coerce a minimal Task payload's None submodels to empty mappings.

        This shape-only normalization is shared by ``task.created`` and
        ``task.expanded``. It deliberately has no ownership-recovery behavior:
        expanded subtasks are new rows, while the missing-PRD compatibility
        path below is restricted to dependency-only upserts of existing tasks.
        """
        task_dict = dict(task_dict)
        if task_dict.get("scores") is None:
            task_dict["scores"] = {}
        if task_dict.get("verification") is None:
            task_dict["verification"] = {}
        if task_dict.get("revision") is None:
            task_dict.pop("revision", None)
        return task_dict

    @staticmethod
    def _task_created_recovery_owner(
        conn: sqlite3.Connection,
        event: EventDraft | Event,
    ) -> str | None:
        """Return the named owner when *event* enters the recovery boundary.

        This intentionally inspects only enough raw shape to identify a
        ``task.created`` event aimed at an existing named feature. It is safe to
        call when ``TaskCreatedPayload`` validation itself failed, which keeps
        malformed dependency/verification/list shapes on the same redacted
        refusal path as failures discovered by ``Task.model_validate``.
        """
        if event.action != "task.created":
            return None
        feature_id = event.payload_json.get("feature_id")
        if not isinstance(feature_id, str):
            return None
        feature_row = conn.execute(
            "SELECT prd_id FROM features WHERE id = ?", (feature_id,)
        ).fetchone()
        if feature_row is None:
            return None
        owner_prd_id = str(feature_row[0])
        payload_prd_id = event.payload_json.get("prd_id", DEFAULT_PRD_ID)
        if owner_prd_id == DEFAULT_PRD_ID or payload_prd_id == owner_prd_id:
            return None
        return owner_prd_id

    @staticmethod
    def _task_created_recovery_refusal(
        event: EventDraft | Event,
        *,
        owner_prd_id: str,
        code: str,
    ) -> EventRejected:
        """Build the sole bounded diagnostic for ownership-recovery refusal.

        The code is selected from fixed internal tokens. Actor, target, owner,
        task/feature identifiers, and the complete payload are represented only
        by stable fingerprints, so neither Pydantic details nor attacker-sized
        values can escape into the exception or its audit JSONL record.
        """
        safe_code = code if code in _OWNERSHIP_RECOVERY_REFUSAL_MESSAGES else "unknown"
        message = _OWNERSHIP_RECOVERY_REFUSAL_MESSAGES.get(
            safe_code, "ownership recovery was refused"
        )
        payload = event.payload_json
        return EventRejected(
            f"{_OWNERSHIP_RECOVERY_REFUSAL_PREFIX} "
            f"code={safe_code} detail={message}; "
            f"actor={_redacted_identifier(event.actor)} "
            f"target={_redacted_identifier(event.target_id)} "
            f"task={_redacted_identifier(payload.get('id'))} "
            f"feature={_redacted_identifier(payload.get('feature_id'))} "
            f"owner_prd={_redacted_identifier(owner_prd_id)} "
            f"payload={_redacted_identifier(payload)}"
        )

    def _normalize_task_payload(
        self,
        conn: sqlite3.Connection,
        task_dict: dict[str, Any],
        event: EventDraft | Event,
    ) -> dict[str, Any]:
        """Normalize task shape and enforce task.created PRD ownership.

        A narrowly bounded compatibility repair also handles the historical
        dependency-upsert bug where ``Task.model_dump()`` omitted ``prd_id``.
        Recovery is allowed only for a full-shape, dependency-only ``task.created``
        upsert of an already-existing named task whose task and feature IDs both
        carry the owning PRD prefix. Explicit ``prd_id`` values are never
        rewritten. The same helper runs in append preflight and replay/write so
        ownership checks cannot diverge across those paths.
        """
        task_dict = self._normalize_task_payload_shape(task_dict)

        feature_id = task_dict.get("feature_id")
        task_id = task_dict.get("id")
        if not isinstance(feature_id, str) or not isinstance(task_id, str):
            return task_dict

        feature_row = conn.execute(
            "SELECT prd_id FROM features WHERE id = ?", (feature_id,)
        ).fetchone()
        if feature_row is None:
            return task_dict

        owner_prd_id = str(feature_row[0])
        payload_prd_id = task_dict.get("prd_id", DEFAULT_PRD_ID)
        if payload_prd_id == owner_prd_id:
            return task_dict

        def reject(code: str) -> None:
            raise self._task_created_recovery_refusal(
                event,
                owner_prd_id=owner_prd_id,
                code=code,
            )

        # Never reinterpret an explicit partition value, including an explicit
        # 'default'. Only the exact historical omission is compatibility-safe.
        if "prd_id" in event.payload_json:
            reject("explicit_prd_mismatch")
        if payload_prd_id != DEFAULT_PRD_ID or owner_prd_id == DEFAULT_PRD_ID:
            reject("payload_prd_mismatch")

        legacy_base_keys = {
            "id",
            "feature_id",
            "title",
            "description",
            "status",
            "priority",
            "task_type",
            "dependencies",
            "conflict_groups",
            "scores",
            "acceptance_criteria",
            "implementation_notes",
            "verification",
            "likely_files",
            "parent_task_id",
            "created_at",
            "updated_at",
        }
        raw_keys = set(event.payload_json)
        if raw_keys not in (legacy_base_keys, legacy_base_keys | {"claims"}):
            reject("schema_mismatch")
        if (
            event.action != "task.created"
            or event.target_kind != "task"
            or event.target_id != task_id
        ):
            reject("event_identity_mismatch")

        prefix = f"{owner_prd_id}:"
        if not (
            task_id.startswith(prefix)
            and task_id != prefix
            and feature_id.startswith(prefix)
            and feature_id != prefix
        ):
            reject("noncanonical_owner_scope")

        existing_row = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if existing_row is None:
            reject("new_task")
        try:
            existing_task = self._row_to_task(existing_row, conn)
        except Exception:
            raise self._task_created_recovery_refusal(
                event,
                owner_prd_id=owner_prd_id,
                code="invalid_task_payload",
            ) from None
        if (
            existing_task.prd_id != owner_prd_id
            or existing_task.feature_id != feature_id
        ):
            reject("stored_identity_mismatch")

        recovered = dict(task_dict)
        recovered["prd_id"] = owner_prd_id
        try:
            incoming_task = Task.model_validate(recovered)
        except Exception:
            raise self._task_created_recovery_refusal(
                event,
                owner_prd_id=owner_prd_id,
                code="invalid_task_payload",
            ) from None

        try:
            existing_data = existing_task.model_dump(mode="json")
            incoming_data = incoming_task.model_dump(mode="json")
        except Exception:
            # Pydantic's serializer has a finite nesting depth and detects
            # circular references. Recovery candidates cross an untrusted
            # compatibility boundary, so neither serializer details nor raw
            # nested values may escape it.
            raise self._task_created_recovery_refusal(
                event,
                owner_prd_id=owner_prd_id,
                code="invalid_task_payload",
            ) from None
        for mutable_key in ("dependencies", "updated_at"):
            existing_data.pop(mutable_key, None)
            incoming_data.pop(mutable_key, None)
        if incoming_data != existing_data:
            reject("not_dependency_only")

        task_dict["prd_id"] = owner_prd_id
        return task_dict

    def _check_task_created(
        self,
        conn: sqlite3.Connection,
        payload: TaskCreatedPayload,
        event: EventDraft,
    ) -> None:
        """Validate the (normalized) Task payload before any write.

        Was a validation guard inside the old handler (``raise
        TransactionAborted`` on an invalid Task); now rejects up front.
        """
        try:
            payload_data = payload.model_dump(mode="json")
        except Exception:
            recovery_owner = self._task_created_recovery_owner(conn, event)
            if recovery_owner is not None:
                raise self._task_created_recovery_refusal(
                    event,
                    owner_prd_id=recovery_owner,
                    code="invalid_task_payload",
                ) from None
            raise
        task_dict = self._normalize_task_payload(conn, payload_data, event)
        recovery_owner = self._task_created_recovery_owner(conn, event)
        if recovery_owner is not None:
            # The normalization above deliberately preserves the exact legacy
            # allowlist diagnostics. An otherwise valid omitted-PRD recovery
            # shape is still replay/catch-up only and must never enter the live
            # log through append().
            raise self._task_created_recovery_refusal(
                event,
                owner_prd_id=recovery_owner,
                code="live_omitted_prd",
            )
        try:
            task = Task.model_validate(task_dict)
        except Exception as exc:
            recovery_owner = self._task_created_recovery_owner(conn, event)
            if recovery_owner is not None:
                raise self._task_created_recovery_refusal(
                    event,
                    owner_prd_id=recovery_owner,
                    code="invalid_task_payload",
                ) from None
            raise EventRejected(
                f"task.created: invalid Task payload: {exc}"
            ) from exc
        if not self._task_upsert_preserves_closure(conn, task):
            raise EventRejected("task.created: closure must match the existing audited disposition")
        existing_row = conn.execute(
            "SELECT revision FROM tasks WHERE id = ?", (task.id,)
        ).fetchone()
        if payload.revision is not None and (
            (existing_row is None and payload.revision > 1)
            or (
                existing_row is not None
                and payload.revision != 1
                and payload.revision != int(existing_row[0])
            )
        ):
            raise EventRejected("task.created: invalid initial or mismatched task revision")

    @staticmethod
    def _dependency_batch_has_cycle(dep_map: dict[str, list[str]]) -> bool:
        """Return whether the complete post-edit dependency graph is cyclic."""
        white, grey, black = 0, 1, 2
        colour = {task_id: white for task_id in dep_map}
        for start in sorted(dep_map):
            if colour[start] != white:
                continue
            colour[start] = grey
            stack: list[tuple[str, Iterator[str]]] = [
                (start, iter(sorted(dep_map[start])))
            ]
            while stack:
                node, edges = stack[-1]
                try:
                    dependency = next(edges)
                except StopIteration:
                    stack.pop()
                    colour[node] = black
                    continue
                if dependency not in colour:
                    continue
                if colour[dependency] == grey:
                    return True
                if colour[dependency] == white:
                    colour[dependency] = grey
                    stack.append(
                        (dependency, iter(sorted(dep_map[dependency])))
                    )
        return False

    @staticmethod
    def _dependency_batch_prd_label(value: Any) -> str:
        if isinstance(value, str):
            encoded = value.encode("utf-8", errors="replace")
            if len(encoded) <= 512 and not any(ord(char) < 32 for char in value):
                return json.dumps(value, ensure_ascii=False)
        return _redacted_identifier(value)

    def _dependency_batch_refusal(
        self,
        event: EventDraft | Event,
        payload: TaskDependenciesBatchEditedPayload,
        *,
        code: str,
        inferred_prd_id: Any = None,
        replay: bool,
    ) -> EventRejected | TransactionAborted:
        """Build a bounded, payload-free live or replay refusal."""
        event_id = getattr(event, "id", "pending")
        reason = (
            "dependency batch refused: "
            f"code={code} event_id={event_id} "
            "action=task.dependencies_batch_edited "
            f"expected_prd={self._dependency_batch_prd_label(payload.prd_id)} "
            f"inferred_prd={self._dependency_batch_prd_label(inferred_prd_id)}"
        )
        # The labels above are individually bounded, but keep the contract
        # explicit if their formatting changes later.
        encoded = reason.encode("utf-8", errors="replace")
        if len(encoded) > _AUDIT_LINE_MAX_UTF8_BYTES:
            reason = encoded[: _AUDIT_LINE_MAX_UTF8_BYTES - 3].decode(
                "utf-8", errors="ignore"
            ) + "..."
        if replay:
            return TransactionAborted(reason)
        return EventRejected(reason)

    def _validate_task_dependencies_batch(
        self,
        conn: sqlite3.Connection,
        payload: TaskDependenciesBatchEditedPayload,
        event: EventDraft | Event,
        *,
        replay: bool,
    ) -> list[tuple[str, list[str]]]:
        """Resolve ownership, stale preconditions, and the final graph."""

        def reject(code: str, inferred: Any = None) -> None:
            raise self._dependency_batch_refusal(
                event,
                payload,
                code=code,
                inferred_prd_id=inferred,
                replay=replay,
            )

        if event.target_kind != "prd" or event.target_id != payload.prd_id:
            reject("event_identity_mismatch", event.target_id)
        if payload.schema_version != 1:
            reject("schema_version")
        if conn.execute(
            "SELECT 1 FROM prds WHERE id = ?", (payload.prd_id,)
        ).fetchone() is None:
            reject("unknown_prd")

        rows = conn.execute(
            "SELECT id, feature_id, prd_id, dependencies FROM tasks"
        ).fetchall()
        task_rows = {str(row[0]): row for row in rows}
        feature_rows = {
            str(row[0]): str(row[1])
            for row in conn.execute("SELECT id, prd_id FROM features").fetchall()
        }
        graph: dict[str, list[str]] = {}
        for row in rows:
            task_id = str(row[0])
            try:
                dependencies = json.loads(row[3])
            except (TypeError, json.JSONDecodeError):
                reject("stored_dependencies_invalid", row[2])
            if not isinstance(dependencies, list) or not all(
                isinstance(item, str) for item in dependencies
            ):
                reject("stored_dependencies_invalid", row[2])
            graph[task_id] = dependencies

        updates: list[tuple[str, list[str]]] = []
        for edit in payload.edits:
            row = task_rows.get(edit.task_id)
            if row is None:
                reject("unknown_task")
            inferred_prd_id = str(row[2])
            if inferred_prd_id != payload.prd_id:
                reject("task_owner_mismatch", inferred_prd_id)
            if str(row[1]) != edit.feature_id:
                reject("task_feature_mismatch", inferred_prd_id)
            feature_prd_id = feature_rows.get(edit.feature_id)
            if feature_prd_id is None:
                reject("unknown_feature")
            if feature_prd_id != payload.prd_id:
                reject("feature_owner_mismatch", feature_prd_id)
            try:
                current_dependencies = json.loads(row[3])
            except (TypeError, json.JSONDecodeError):
                reject("stored_dependencies_invalid", inferred_prd_id)
            if current_dependencies != edit.expected_dependencies:
                reject("stale_precondition", inferred_prd_id)
            if edit.dependencies == edit.expected_dependencies:
                reject("unchanged_edit", inferred_prd_id)
            for dependency in edit.dependencies:
                dependency_row = task_rows.get(dependency)
                if dependency_row is None:
                    reject("unknown_dependency", inferred_prd_id)
            graph[edit.task_id] = list(edit.dependencies)
            updates.append((edit.task_id, list(edit.dependencies)))

        if self._dependency_batch_has_cycle(graph):
            reject("cycle", payload.prd_id)
        return updates

    def _check_task_dependencies_batch_edited(
        self,
        conn: sqlite3.Connection,
        payload: TaskDependenciesBatchEditedPayload,
        event: EventDraft,
    ) -> None:
        self._validate_task_dependencies_batch(
            conn, payload, event, replay=False
        )

    def _write_task_dependencies_batch_edited(
        self,
        conn: sqlite3.Connection,
        payload: TaskDependenciesBatchEditedPayload,
        event: Event,
    ) -> None:
        updates = self._validate_task_dependencies_batch(
            conn, payload, event, replay=True
        )
        updated_at = event.timestamp.isoformat()
        for task_id, dependencies in updates:
            cursor = conn.execute(
                "UPDATE tasks SET dependencies = ?, updated_at = ? "
                "WHERE id = ? AND prd_id = ?",
                (json.dumps(dependencies), updated_at, task_id, payload.prd_id),
            )
            if cursor.rowcount != 1:
                raise self._dependency_batch_refusal(
                    event,
                    payload,
                    code="projection_row_missing",
                    replay=True,
                )

    def _write_task_created(
        self,
        conn: sqlite3.Connection,
        payload: TaskCreatedPayload,
        event: Event,
    ) -> None:
        """Insert a Task row from the event payload.

        Payload fields: all Task model fields.  Scores may be None for all
        dimensions at creation time; they get populated by task.scored later.

        The payload was already validated by ``_check_task_created``; the
        ``model_validate`` here is an infallible rebuild.
        """
        try:
            payload_data = payload.model_dump(mode="json")
        except Exception:
            recovery_owner = self._task_created_recovery_owner(conn, event)
            if recovery_owner is not None:
                refusal = self._task_created_recovery_refusal(
                    event,
                    owner_prd_id=recovery_owner,
                    code="invalid_task_payload",
                )
                raise TransactionAborted(f"_write_task_created: {refusal}") from None
            raise
        task_dict = self._normalize_task_payload(conn, payload_data, event)
        task = Task.model_validate(task_dict)
        if not self._task_upsert_preserves_closure(conn, task):
            # Replay never mints a disposition through a metadata upsert.
            return
        self._insert_task_row(conn, task)

    @staticmethod
    def _build_task_score(payload: TaskScoredPayload) -> Score:
        """Build the Score model from a task.scored payload (pure)."""
        score_data = dict(payload.scores)
        score_data["explanation"] = payload.explanation
        return Score.model_validate(score_data)

    def _check_task_scored(
        self,
        conn: sqlite3.Connection,
        payload: TaskScoredPayload,
        event: EventDraft,
    ) -> None:
        """Validate the scores payload and confirm the task exists.

        Was two validation guards in the old handler (invalid scores payload;
        ``task not found`` after a 0-row UPDATE); both now reject up front.
        """
        _ = event
        try:
            self._build_task_score(payload)
        except Exception as exc:
            raise EventRejected(
                f"task.scored: invalid scores payload: {exc}"
            ) from exc
        row = conn.execute(
            "SELECT 1 FROM tasks WHERE id = ?", (payload.task_id,)
        ).fetchone()
        if row is None:
            raise EventRejected(f"task.scored: task '{payload.task_id}' not found.")

    def _write_task_scored(
        self,
        conn: sqlite3.Connection,
        payload: TaskScoredPayload,
        event: Event,
    ) -> None:
        """Update a task's scores and explanation.

        Payload fields:
            task_id (str) — required
            scores (dict[str, int | None]) — dimension name → score; required
            explanation (str) — required

        The scores dict is merged with any existing Score fields; null-valued
        dimensions remain null (not coerced to 0).  The explanation is stored
        inside the Score model's ``explanation`` field.

        ``_check_task_scored`` already proved the scores validate and the task
        exists, so this UPDATE always hits a row.
        """
        task_id: str = payload.task_id
        timestamp: str = event.timestamp.isoformat()
        # Merge the incoming scores OVER the existing Score, per this method's
        # contract (the code previously overwrote wholesale, contradicting the
        # docstring above). Fields absent from the payload are PRESERVED, not
        # reset to model defaults — critically the risk-confirmation flags the
        # review gate sets: an ordinary re-score carries only the six numeric
        # dimensions, and a wholesale overwrite would silently clear
        # blast_radius_confirmed / review_risk_confirmed and evict a confirmed
        # within-ceiling task from a ceilinged runner's queue with no path back.
        row = conn.execute(
            "SELECT scores FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        existing = json.loads(row[0]) if row and row[0] else {}
        merged = {**existing, **dict(payload.scores)}
        merged["explanation"] = payload.explanation
        score = Score.model_validate(merged)
        scores_json = json.dumps(score.model_dump(mode="json"))

        conn.execute(
            """
            UPDATE tasks
               SET scores = ?,
                   updated_at = ?
             WHERE id = ?
            """,
            (scores_json, timestamp, task_id),
        )

    def _normalize_subtask(
        self, subtask_data: Any, parent_task_id: str
    ) -> dict[str, Any]:
        """Force the parent id and coerce minimal scores/verification (pure)."""
        normalized = self._normalize_task_payload_shape(dict(subtask_data))
        normalized["parent_task_id"] = parent_task_id
        return normalized

    def _check_task_expanded(
        self,
        conn: sqlite3.Connection,
        payload: TaskExpandedPayload,
        event: EventDraft,
    ) -> None:
        """Reject an empty expansion and validate every subtask payload.

        Was two validation guards in the old handler (empty ``subtasks`` list;
        invalid subtask payload); both now reject up front.
        """
        _ = event
        if not payload.subtasks:
            raise EventRejected(
                "task.expanded payload has empty 'subtasks' list; nothing to expand."
            )
        for subtask_data in payload.subtasks:
            normalized = self._normalize_subtask(subtask_data, payload.parent_task_id)
            try:
                subtask = Task.model_validate(normalized)
            except Exception as exc:
                raise EventRejected(
                    f"task.expanded: invalid subtask payload: {exc}"
                ) from exc
            if not self._task_upsert_preserves_closure(conn, subtask):
                raise EventRejected(
                    "task.expanded: closure must match the existing audited disposition"
                )

    def _write_task_expanded(
        self,
        conn: sqlite3.Connection,
        payload: TaskExpandedPayload,
        event: Event,
    ) -> None:
        """Insert subtask rows derived from expanding a parent task.

        Payload fields:
            parent_task_id (str) — required; must exist in tasks table
            subtasks (list[dict]) — list of Task payloads; each will be
                                    inserted with parent_task_id set

        The parent task's status is NOT changed here; the subtask rows
        themselves signal expansion (parent_task_id IS NOT NULL).

        ``_check_task_expanded`` already proved the list is non-empty and every
        subtask validates, so each ``model_validate`` here is an infallible
        rebuild.
        """
        _ = event
        parent_task_id: str = payload.parent_task_id
        subtasks = []
        for subtask_data in payload.subtasks:
            normalized = self._normalize_subtask(subtask_data, parent_task_id)
            subtask = Task.model_validate(normalized)
            if not self._task_upsert_preserves_closure(conn, subtask):
                return  # Preserve atomic expansion when merged history loses a closure.
            subtasks.append(subtask)
        for subtask in subtasks:
            self._insert_task_row(conn, subtask)

    def _check_task_status_changed(
        self,
        conn: sqlite3.Connection,
        payload: TaskStatusChangedPayload,
        event: EventDraft,
    ) -> None:
        """Decide the transition outcome before any write.

        The old handler ran the guarded UPDATE then interpreted a 0-row result:
        task-not-found / concurrency-drift were ``TransactionAborted``;
        already-at-target was a silent ``return``. This check reproduces those
        decisions on read-only state — reject (not found / drift) or signal a
        silent ``IdempotentNoOp`` (already at target).
        """
        _ = event
        task_id: str = payload.task_id
        from_status: str = payload.from_status
        to_status: str = payload.to_status
        if "closed" in (from_status, to_status):
            raise EventRejected("closed dispositions require the guarded task.closed action")

        row = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise EventRejected(f"task.status_changed: task '{task_id}' not found.")
        actual_status = row[0]
        if actual_status == from_status:
            return  # proceed — the guarded UPDATE will match.
        # Idempotent re-application: already at the target status. This lets
        # `plan` (which emits proposed→drafted) be re-run safely after the
        # first run promoted tasks. The old handler returned silently here — no
        # warn log — so this IdempotentNoOp carries no warn metadata.
        if actual_status == to_status:
            raise _idempotent_no_op(
                f"task.status_changed: task '{task_id}' already at '{to_status}'."
            )
        raise EventRejected(
            f"task.status_changed: concurrency guard failed for task '{task_id}'. "
            f"Expected status '{from_status}', got '{actual_status}'. "
            "The task status may have been changed by a concurrent operation."
        )

    def _write_task_status_changed(
        self,
        conn: sqlite3.Connection,
        payload: TaskStatusChangedPayload,
        event: Event,
    ) -> None:
        """Atomically transition a task from one status to another.

        Payload fields:
            task_id (str) — required
            from (str)    — expected current status (concurrency guard)
            to (str)      — target status
            reason (str | None) — optional human-readable reason

        ``_check_task_status_changed`` already proved the task exists and is at
        ``from_status``; the WHERE-status guard remains as a defensive belt but
        always matches here.
        """
        if "closed" in (payload.from_status, payload.to_status):
            return  # Replay cannot forge or reopen an audited closure.
        timestamp: str = event.timestamp.isoformat()
        conn.execute(
            """
            UPDATE tasks
               SET status = ?,
                   updated_at = ?
             WHERE id = ?
               AND status = ?
            """,
            (payload.to_status, timestamp, payload.task_id, payload.from_status),
        )

    def _checked_board_action(
        self, conn: sqlite3.Connection,
        payload: TaskTransitionedPayload | TaskClosedPayload,
        event: EventDraft, action: str,
    ) -> Task:
        """Check identity, custody and exact task version inside the append transaction."""
        from anvil.task_actions import permitted_task_actions

        if event.target_kind != "task" or event.target_id != payload.task_id:
            raise EventRejected("task action target mismatch")
        if canonicalize_new_actor(event.actor) != event.actor:
            raise EventRejected("task action actor must be canonical")
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (payload.task_id,)).fetchone()
        if row is None:
            raise EventRejected("task action target not found")
        task = self._row_to_task(row, conn)
        if task.status != payload.expected_status or task.updated_at != payload.expected_updated_at:
            raise EventRejected("stale_task: task changed since preview; refresh before retrying")
        claims, bundle_owned = self.task_action_context(task.id)
        if action not in permitted_task_actions(
            task, event.actor, claims, bundle_owned, self._clock.now(),
        ):
            raise EventRejected(
                "task_action_refused: stage, readiness or custody does not permit this action"
            )
        return task

    def _check_task_transitioned(
        self, conn: sqlite3.Connection, payload: TaskTransitionedPayload, event: EventDraft,
    ) -> None:
        self._checked_board_action(conn, payload, event, payload.action)
        if payload.action == "block" and not (payload.reason or "").strip():
            raise EventRejected("blocking a task requires a reason")

    def _write_task_transitioned(
        self, conn: sqlite3.Connection, payload: TaskTransitionedPayload, event: Event,
    ) -> None:
        if self._replaying and not self._task_action_replay_allowed(
            conn, payload, event, payload.action,
        ):
            return
        targets = {"ready": "ready", "backlog": "drafted", "start": "in_progress",
                   "block": "blocked", "resume": "in_progress"}
        conn.execute(
            "UPDATE tasks SET status = ?, updated_at = ? "
            "WHERE id = ? AND status = ?",
            (targets[payload.action], event.timestamp.isoformat(), payload.task_id,
             payload.expected_status),
        )

    @staticmethod
    def _task_action_version_matches(
        conn: sqlite3.Connection, payload: TaskTransitionedPayload | TaskClosedPayload,
    ) -> bool:
        row = conn.execute(
            "SELECT status, updated_at FROM tasks WHERE id = ?", (payload.task_id,),
        ).fetchone()
        return bool(
            row is not None and row[0] == payload.expected_status
            and datetime.datetime.fromisoformat(row[1]) == payload.expected_updated_at
        )

    def _task_action_replay_allowed(
        self, conn: sqlite3.Connection,
        payload: TaskTransitionedPayload | TaskClosedPayload, event: Event, action: str,
    ) -> bool:
        """Recheck custody at event time after ordering divergent histories."""
        from anvil.task_actions import permitted_task_actions

        if not self._task_action_version_matches(conn, payload):
            return False
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (payload.task_id,)).fetchone()
        task = self._row_to_task(row, conn)
        claims, bundle_owned = self.task_action_context(task.id)
        return action in permitted_task_actions(
            task, event.actor, claims, bundle_owned, event.timestamp,
        )

    def _check_task_closed(
        self, conn: sqlite3.Connection, payload: TaskClosedPayload, event: EventDraft,
    ) -> None:
        self._checked_board_action(conn, payload, event, "close")
        closure = payload.closure
        if closure.closed_by != event.actor or closure.closed_at != event.timestamp:
            raise EventRejected("closure audit identity mismatch")
        if closure.duplicate_of is not None and (
            closure.duplicate_of == payload.task_id
            or conn.execute(
                "SELECT 1 FROM tasks WHERE id = ?", (closure.duplicate_of,),
            ).fetchone() is None
        ):
            raise EventRejected("duplicate target must name a different existing task")

    def _write_task_closed(
        self, conn: sqlite3.Connection, payload: TaskClosedPayload, event: Event,
    ) -> None:
        if self._replaying and not self._task_action_replay_allowed(conn, payload, event, "close"):
            return
        if payload.closure.duplicate_of is not None and conn.execute(
            "SELECT 1 FROM tasks WHERE id = ?", (payload.closure.duplicate_of,),
        ).fetchone() is None:
            # A prior ordered deletion wins over a divergent duplicate closure.
            return
        conn.execute(
            "UPDATE tasks SET status = 'closed', closure = ?, updated_at = ? "
            "WHERE id = ? AND status = ?",
            (payload.closure.model_dump_json(), event.timestamp.isoformat(), payload.task_id,
             payload.expected_status),
        )

    @staticmethod
    def _build_revised_verification(task: Task, payload: TaskRevisedPayload) -> Verification:
        if payload.verification_commands is None:
            return task.verification
        if (
            task.verification.profile is not None
            or task.verification.profile_binding is not None
        ):
            raise EventRejected(
                "task_revision_refused: cannot revise verification commands bound to a profile"
            )
        existing_cmd_proofs: dict[str, list[ProofRequirement]] = {}
        for proof in task.verification.required_proofs:
            if proof.kind is ProofKind.command and proof.command is not None:
                existing_cmd_proofs.setdefault(proof.command, []).append(proof)
        next_commands = set(payload.verification_commands)
        for cmd, proofs in existing_cmd_proofs.items():
            if cmd not in next_commands and any(proof.claim is not None for proof in proofs):
                raise EventRejected(
                    "task_revision_refused: cannot remove command bound to a task claim"
                )
        non_cmd_proofs = [
            proof
            for proof in task.verification.required_proofs
            if proof.kind is not ProofKind.command
        ]
        cmd_proofs: list[ProofRequirement] = []
        for cmd in payload.verification_commands:
            preserved = existing_cmd_proofs.get(cmd)
            if preserved:
                cmd_proofs.extend(preserved)
            else:
                cmd_proofs.append(
                    ProofRequirement(
                        kind=ProofKind.command,
                        command=cmd,
                        passing_exit_codes=[0],
                        label=f"`{cmd}` exits 0",
                    )
                )
        try:
            return Verification.model_validate(
                {
                    **task.verification.model_dump(mode="json"),
                    "commands": list(payload.verification_commands),
                    "required_proofs": [
                        p.model_dump(mode="json") for p in [*non_cmd_proofs, *cmd_proofs]
                    ],
                }
            )
        except ValidationError as exc:
            raise EventRejected(f"task_revision_refused: invalid verification: {exc}") from exc

    def _validate_task_revised_state(
        self,
        conn: sqlite3.Connection,
        payload: TaskRevisedPayload,
        event: EventDraft | Event,
    ) -> tuple[Task, Verification]:
        if event.target_kind != "task" or event.target_id != payload.task_id:
            raise EventRejected("task revision target mismatch")
        try:
            canonical_actor = canonicalize_new_actor(event.actor)
        except ActorIdentityError as exc:
            raise EventRejected(f"task revision actor is invalid: {exc}") from exc
        if canonical_actor != event.actor:
            raise EventRejected("task revision actor must be canonical")
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (payload.task_id,)).fetchone()
        if row is None:
            raise EventRejected("task revision target not found")
        task = self._row_to_task(row, conn)
        if (
            task.revision != payload.expected_revision
            or task.status != payload.expected_status
            or task.updated_at != payload.expected_updated_at
        ):
            raise EventRejected(
                "stale_task: task changed since last read; refresh before saving revision"
            )
        if task.status in TERMINAL_TASK_STATUSES or task.status in {
            TaskStatus.claimed,
            TaskStatus.in_progress,
            TaskStatus.blocked,
            TaskStatus.needs_review,
        }:
            raise EventRejected(
                "task_revision_refused: cannot revise task while claimed, under review, or terminal"
            )
        if task.status not in {TaskStatus.proposed, TaskStatus.drafted}:
            if payload.acceptance_criteria is not None and not payload.acceptance_criteria:
                raise EventRejected(
                    "task_revision_refused: cannot clear acceptance_criteria after task review"
                )
            if payload.verification_commands is not None and not payload.verification_commands:
                raise EventRejected(
                    "task_revision_refused: cannot clear verification_commands after task review"
                )
        claims, bundle_owned = self.task_action_context(task.id)
        if bundle_owned:
            raise EventRejected(
                "task_revision_refused: task belongs to a non-terminal execution bundle"
            )
        if any(claim.root_set is not None for claim in claims):
            raise EventRejected(
                "task_revision_refused: root-set tasks cannot be revised inline"
            )
        if any(claim.status == ClaimStatus.active for claim in claims):
            raise EventRejected(
                "task_revision_refused: release active claim before revising task specification"
            )
        verification = self._build_revised_verification(task, payload)
        candidate_task = task.model_copy(
            update={
                "title": payload.title if payload.title is not None else task.title,
                "description": (
                    payload.description if payload.description is not None else task.description
                ),
                "priority": payload.priority if payload.priority is not None else task.priority,
                "acceptance_criteria": (
                    payload.acceptance_criteria
                    if payload.acceptance_criteria is not None
                    else task.acceptance_criteria
                ),
                "verification": verification,
                "likely_files": (
                    payload.likely_files if payload.likely_files is not None else task.likely_files
                ),
                "revision": payload.revision,
                "updated_at": event.timestamp,
            }
        )
        try:
            task_snapshot_revision(candidate_task)
        except CanonicalJsonRefusal as exc:
            raise EventRejected(
                f"task_revision_refused: revised task exceeds snapshot limit: {exc}"
            ) from exc
        return task, verification

    def _check_task_revised(
        self, conn: sqlite3.Connection, payload: TaskRevisedPayload, event: EventDraft,
    ) -> None:
        self._validate_task_revised_state(conn, payload, event)

    def _write_task_revised(
        self, conn: sqlite3.Connection, payload: TaskRevisedPayload, event: Event,
    ) -> None:
        if self._replaying:
            try:
                task, verification = self._validate_task_revised_state(conn, payload, event)
            except EventRejected:
                return
        else:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (payload.task_id,)).fetchone()
            if row is None:
                raise TransactionAborted("task disappeared before task.revised write")
            task = self._row_to_task(row, conn)
            if task.updated_at != payload.expected_updated_at:
                raise TransactionAborted(
                    "task.revised: task timestamp changed before commit"
                )
            verification = self._build_revised_verification(task, payload)

        updated_title = payload.title if payload.title is not None else task.title
        updated_description = (
            payload.description if payload.description is not None else task.description
        )
        updated_priority = (
            payload.priority.value if payload.priority is not None else task.priority.value
        )
        updated_criteria = (
            payload.acceptance_criteria
            if payload.acceptance_criteria is not None
            else task.acceptance_criteria
        )
        updated_likely_files = (
            payload.likely_files if payload.likely_files is not None else task.likely_files
        )
        cursor = conn.execute(
            "UPDATE tasks SET title = ?, description = ?, priority = ?, "
            "acceptance_criteria = ?, verification = ?, likely_files = ?, "
            "revision = ?, updated_at = ? "
            "WHERE id = ? AND revision = ? AND status = ?",
            (
                updated_title,
                updated_description,
                updated_priority,
                json.dumps(updated_criteria),
                verification.model_dump_json(),
                json.dumps(updated_likely_files),
                payload.revision,
                event.timestamp.isoformat(),
                payload.task_id,
                payload.expected_revision,
                payload.expected_status.value,
            ),
        )
        if not self._replaying and cursor.rowcount != 1:
            raise TransactionAborted(
                "task.revised: task projection changed before commit"
            )

    # ------------------------------------------------------------------
    # v1.15.0 handlers — orphan cleanup on PRD re-parse
    # ------------------------------------------------------------------

    # Task statuses that may be deleted without an explicit `force=True`.
    # Anything outside this set carries claim/evidence history and would
    # silently lose audit data on delete. The handler refuses those unless
    # the caller (via `anvil plan --prune-force`) explicitly accepts
    # the risk.
    _DELETABLE_TASK_STATUSES: frozenset[str] = frozenset({
        "proposed", "drafted", "ready",
    })

    def _check_task_deleted(
        self,
        conn: sqlite3.Connection,
        payload: TaskDeletedPayload,
        event: EventDraft,
    ) -> None:
        """Refuse deletion of a missing / unsafe / FK-protected task.

        Was three validation guards in the old handler:
        1. Status check — refuses unless safe-deletable or ``force=True``.
        2. Existence check — task must exist.
        3. Audit-FK check — ``claims`` and ``evidence`` are RESTRICT-FK'd on
           ``task_id``; a referenced task cannot be deleted (``force`` does NOT
           bypass this — those tables hold the protected audit history).

        All three now reject up front, before the cleanup write runs.
        """
        _ = event
        task_id = payload.task_id
        if conn.execute(
            "SELECT 1 FROM tasks WHERE json_extract(closure, '$.duplicate_of') = ? LIMIT 1",
            (task_id,),
        ).fetchone() is not None:
            raise EventRejected(
                f"task.deleted: cannot delete task '{task_id}' — it is referenced "
                "by an audited duplicate closure (another task was closed as its "
                "duplicate), and force does not override that. Put the task back "
                "in the PRD source, then re-parse and plan again."
            )

        row = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise EventRejected(
                f"task.deleted: task '{task_id}' not found in state.db"
            )
        current_status: str = row[0]

        if not payload.force and current_status not in self._DELETABLE_TASK_STATUSES:
            raise EventRejected(
                f"task.deleted: refusing to delete task '{task_id}' in status "
                f"'{current_status}' without force=True. "
                f"Safe-delete statuses: {sorted(self._DELETABLE_TASK_STATUSES)}. "
                "Put the task back in the PRD source, or pass "
                "force=True (via `anvil plan --prune-force`) to "
                "delete despite the status. A task with a claim, evidence "
                "or bundle membership on record is not deleted either way."
            )

        claim_count = conn.execute(
            "SELECT COUNT(*) FROM claims WHERE task_id = ?", (task_id,)
        ).fetchone()[0]
        evidence_count = conn.execute(
            "SELECT COUNT(*) FROM evidence WHERE task_id = ?", (task_id,)
        ).fetchone()[0]
        bundle_count = conn.execute(
            "SELECT COUNT(*) FROM execution_bundle_members WHERE task_id = ?",
            (task_id,),
        ).fetchone()[0]
        if claim_count or evidence_count or bundle_count:
            raise EventRejected(
                f"task.deleted: cannot delete task '{task_id}' — it has "
                f"{claim_count} claim row(s) and {evidence_count} evidence "
                f"row(s), plus {bundle_count} bundle membership row(s), that "
                "are FK-protected by schema. The audit history "
                "intentionally outlives the task, and force does not "
                "override that. Put the task back in the PRD source, "
                "then re-parse and plan again."
            )

    def _write_task_deleted(
        self,
        conn: sqlite3.Connection,
        payload: TaskDeletedPayload,
        event: Event,  # noqa: ARG002 — event metadata recorded via JSONL only
    ) -> None:
        """Delete a Task row after ``_check_task_deleted`` cleared it.

        Cleanup walk (the precondition guards live in ``_check_task_deleted``):
        3. ``conflict_groups.task_ids`` — JSON array; rewrite to drop the
           deleted task ID. Cosmetic since the row is going anyway, but
           keeps the groups table self-consistent.
        4. ``tasks`` — the row itself. ``parent_task_id ON DELETE SET
           NULL`` automatically detaches any child subtasks (they
           become orphaned rather than cascade-deleted, by design).

        Audit history preserved: ``events`` rows targeting this task ID
        stay in events.jsonl forever. ``events.target_id = 'T014'`` will
        still resolve to the now-gone task on replay — that is the
        intended audit-trail behaviour and the reason this handler does
        not touch the events table.
        """
        task_id = payload.task_id

        if conn.execute(
            "SELECT 1 FROM tasks WHERE json_extract(closure, '$.duplicate_of') = ? LIMIT 1",
            (task_id,),
        ).fetchone() is not None:
            # Symmetric replay rule: a prior duplicate closure protects its
            # referenced task from a later deletion authored on another branch.
            return

        # 3. Rewrite conflict_groups.task_ids JSON arrays to remove this task.
        # Explicit Row indexing (row["id"]) is safer than positional unpack —
        # the connection's row_factory = sqlite3.Row makes this self-documenting
        # and survives column-order changes. Critic SHOULD FIX from PR #63.
        groups = conn.execute(
            "SELECT id, task_ids FROM conflict_groups"
        ).fetchall()
        for row in groups:
            group_id = row["id"]
            task_ids_json = row["task_ids"]
            try:
                task_ids = json.loads(task_ids_json) if task_ids_json else []
            except (TypeError, ValueError):
                # Malformed JSON in a conflict_group row would otherwise be
                # silently left alone — meaning a subsequent query reading
                # that group could still see the deleted task ID. Log the
                # corruption to stderr so the operator sees it AND rewrite
                # the row to an empty array so downstream queries are
                # consistent with what was actually deleted.
                print(
                    f"warning: conflict_groups row {group_id!r} has malformed "
                    f"task_ids JSON ({task_ids_json!r}); resetting to "
                    "empty array as part of task.deleted cleanup.",
                    file=sys.stderr,
                )
                conn.execute(
                    "UPDATE conflict_groups SET task_ids = ? WHERE id = ?",
                    ("[]", group_id),
                )
                continue
            if task_id in task_ids:
                task_ids = [t for t in task_ids if t != task_id]
                conn.execute(
                    "UPDATE conflict_groups SET task_ids = ? WHERE id = ?",
                    (json.dumps(task_ids), group_id),
                )

        # 4. The task row itself.
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))

    def _check_feature_deleted(
        self,
        conn: sqlite3.Connection,
        payload: FeatureDeletedPayload,
        event: EventDraft,
    ) -> None:
        """Refuse deletion of a missing or still-referenced feature.

        Was two validation guards in the old handler (feature not found;
        referencing tasks still present). The schema has ``tasks.feature_id
        REFERENCES features(id) ON DELETE RESTRICT``, so the DELETE would
        already fail with a generic FK error; pre-checking names the actual
        blocking task IDs. ``force=True`` does NOT bypass this — deleting a
        feature with tasks is data corruption, not an acceptable risk.
        """
        _ = event
        feature_id = payload.feature_id

        row = conn.execute(
            "SELECT id FROM features WHERE id = ?", (feature_id,)
        ).fetchone()
        if row is None:
            raise EventRejected(
                f"feature.deleted: feature '{feature_id}' not found in state.db"
            )

        blocking = conn.execute(
            "SELECT id FROM tasks WHERE feature_id = ? ORDER BY id", (feature_id,)
        ).fetchall()
        if blocking:
            blocking_ids = [r[0] for r in blocking]
            raise EventRejected(
                f"feature.deleted: refusing to delete feature '{feature_id}' "
                f"while tasks still reference it: {blocking_ids}. "
                "Delete those tasks first (the orphan-prune flow in `plan` "
                "does this in the right order — tasks before features)."
            )

    def _write_feature_deleted(
        self,
        conn: sqlite3.Connection,
        payload: FeatureDeletedPayload,
        event: Event,  # noqa: ARG002 — event metadata recorded via JSONL only
    ) -> None:
        """Delete the Feature row after ``_check_feature_deleted`` cleared it."""
        conn.execute("DELETE FROM features WHERE id = ?", (payload.feature_id,))

    # ------------------------------------------------------------------
    # Phase 8 handler — pull-applies-remote (P1-1 fix)
    # ------------------------------------------------------------------

    def _check_task_synced_from_remote(
        self,
        conn: sqlite3.Connection,
        payload: TaskSyncedFromRemotePayload,
        event: EventDraft,
    ) -> None:
        """Confirm the target task exists before the remote overwrite.

        Was the ``task not found`` guard (0-row UPDATE) in the old handler; now
        rejects up front. No from-status concurrency guard — the sync pull path
        already proved local was untouched before emitting this event.
        """
        _ = event
        row = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (payload.task_id,)
        ).fetchone()
        if row is None:
            raise EventRejected(
                f"task.synced_from_remote: task '{payload.task_id}' not found."
            )
        if payload.status == "closed" or row[0] == "closed":
            raise EventRejected("remote synchronization cannot create or overwrite a closure")

    def _write_task_synced_from_remote(
        self,
        conn: sqlite3.Connection,
        payload: TaskSyncedFromRemotePayload,
        event: Event,
    ) -> None:
        """Overwrite a Task's title / description / status from a remote pull.

        Emitted by the sync CLI's pull path on the
        ``remote_moved and not local_moved`` branch — i.e. the remote
        legitimately moved ahead and there is no local divergence to
        protect. The handler rewrites exactly the three fields the
        forbid-extras payload model exposes (so no Task field outside
        the remote's known shape can be silently lost) and bumps
        ``updated_at`` to the event timestamp.

        Does NOT touch the ``sync_mappings`` row — the caller emits a
        separate ``sync_mapping.upserted`` event for that, keeping the
        mutation surfaces orthogonal (a future "rebuild local from
        remote" replay should NOT also bump the mapping's
        last_synced_at; that's a separate decision).

        ``status`` follows the same field-set rules as
        ``task.status_changed`` — the value must be a valid TaskStatus
        string. We do NOT enforce a from-status concurrency guard here:
        the sync pull path already proved local was untouched
        (``local_moved == False``) before emitting this event, so the
        guard would just duplicate work the caller already did.
        """
        task_id: str = payload.task_id
        title: str = payload.title
        description: str = payload.description
        status: str = payload.status
        timestamp: str = event.timestamp.isoformat()

        if status == "closed":
            return  # Remote state cannot author an Anvil closure disposition.

        conn.execute(
            """
            UPDATE tasks
               SET title = ?,
                   description = ?,
                   status = ?,
                   updated_at = ?
             WHERE id = ? AND status != 'closed'
            """,
            (title, description, status, timestamp, task_id),
        )

    # ------------------------------------------------------------------
    # Phase 4 handlers — claim lifecycle
    # ------------------------------------------------------------------

    @staticmethod
    def _claim_creation_fingerprint(payload: ClaimCreatedPayload) -> str:
        """Return a canonical identity for one immutable claim creation fact."""
        return json.dumps(
            payload.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
        )

    @staticmethod
    def _claim_replay_collision(conn: sqlite3.Connection, claim_id: str) -> bool:
        row = conn.execute(
            "SELECT collision_detected FROM claim_replay_lineages "
            "WHERE claim_id = ?",
            (claim_id,),
        ).fetchone()
        return row is not None and bool(row[0])

    @classmethod
    def _reject_claim_replay_collision(
        cls, conn: sqlite3.Connection, claim_id: str, action: str
    ) -> None:
        if cls._claim_replay_collision(conn, claim_id):
            raise EventRejected(
                f"{action}: claim '{claim_id}' has divergent creation lineages; "
                "descendant events are quarantined."
            )

    def _check_invalidation_claim_actor(
        self, conn: sqlite3.Connection, task_id: str, actor: str,
    ) -> None:
        review = conn.execute(
            "SELECT json_extract(payload_json, '$.reviewer') FROM events "
            "WHERE action = 'task.applied' AND target_id = ? "
            "AND json_extract(payload_json, '$.invalidation') IS NOT NULL "
            "AND rowid > COALESCE((SELECT MAX(rowid) FROM events "
            "WHERE action = 'task.applied' AND target_id = ? "
            "AND json_extract(payload_json, '$.decision') = 'accepted'), 0) "
            "ORDER BY rowid DESC LIMIT 1", (task_id, task_id),
        ).fetchone()
        if review is not None and review[0] == actor:
            raise EventRejected(
                "acceptance_invalidation: gap reviewer cannot produce the fresh evidence attempt"
            )

    def _check_claim_created(
        self,
        conn: sqlite3.Connection,
        payload: ClaimCreatedPayload,
        event: EventDraft,
    ) -> None:
        """Decide whether a claim may transition its task ready → claimed.

        The old handler ran the INSERT OR IGNORE + guarded UPDATE, then on a
        0-row UPDATE: ``task not found`` → TransactionAborted; already
        ``'claimed'`` → silent return (replay of a committed claim); any other
        status → concurrency TransactionAborted. This check reproduces the
        reject decisions on read-only state.

        Note: the already-``'claimed'`` case is **not** an ``IdempotentNoOp``
        here — the write must still run so the INSERT OR IGNORE happens. With a
        ready/claimed task the UPDATE simply matches 0 rows, exactly as before,
        and the claim INSERT OR IGNORE is idempotent on its PK. Treating it as a
        no-op would skip the write and change behavior for a fresh claim PK
        against an already-claimed task.

        TOCTOU fix (in-transaction overlap re-check): the pre-claim file-overlap
        check in ``ClaimManager.check_conflicts`` runs OUTSIDE this serialized
        write path, so two concurrent claims on *different* task rows whose
        ``expected_files`` overlap can both pass it and both reach append().
        This check is the source of truth: it re-validates ``expected_files``
        against every OTHER active claim while holding the same flock +
        threading lock that serializes appends. The first claim to enter the
        critical section commits its row; the second sees it here and is
        rejected — unless this claim was made with ``--force`` (threaded through
        ``payload.force``), which overrides the rejection exactly like it
        overrides the pre-check. Replayed events carry ``force`` absent →
        defaults to False, but replay applies via ``_write_*`` only and never
        runs this check, so the default is irrelevant on the replay path.
        """
        self._check_invalidation_claim_actor(conn, payload.task_id, payload.claimed_by)
        if event.target_kind != "claim" or event.target_id != payload.id:
            raise EventRejected(
                "claim.created: event target must be claim "
                f"'{payload.id}', got {event.target_kind} '{event.target_id}'."
            )
        # WAL snapshot freshness (TOCTOU correctness). This check runs in the
        # append() validation phase, and the connection is in autocommit mode.
        # Earlier reads in THIS same claim command (get_task / get_prd /
        # check_conflicts / list_active_claims and the stale-claim reaper) leave
        # the connection pinned to the WAL read snapshot they opened — and a
        # bare autocommit SELECT here can keep reading THAT stale snapshot, which
        # predates a competing claim's COMMIT. Under the flock our append is
        # strictly serialized AFTER any competing claim's COMMIT (verified by
        # monotonic event ids), so the committed row exists on disk; the only
        # thing hiding it is the stale read mark. Acquiring the SQLite write lock
        # with BEGIN IMMEDIATE forces a brand-new snapshot that includes every
        # prior commit (no other writer can be mid-transaction — we hold both the
        # flock and now the write lock), so the concurrency reads below see the
        # winner's claim row. We COMMIT (read-only, releases the lock) before
        # returning so append()'s Phase-5 BEGIN IMMEDIATE can run. A plain
        # rollback() is NOT enough: in autocommit it is a no-op and does not
        # refresh the read mark.
        conn.execute("BEGIN IMMEDIATE")
        try:
            self._validate_new_actor_locked(
                conn,
                payload.claimed_by,
                action="claim.created",
                actor_input=payload.actor_input,
            )
            self._validate_claim_created_locked(conn, payload)
        finally:
            # Release the write lock we took purely to refresh the snapshot.
            # COMMIT not ROLLBACK: we wrote nothing, and COMMIT is the cheaper
            # path to drop the lock without an abort log line.
            conn.execute("COMMIT")

    def prd_task_graph_stale_reason(self, prd_id: str) -> str | None:
        """Why ``prd_id``'s task graph predates its current revision, else None."""
        return self._prd_task_graph_stale_reason(self._require_conn(), prd_id)

    def _prd_task_graph_stale_reason(
        self, conn: sqlite3.Connection, prd_id: str
    ) -> str | None:
        """Detect a task graph planned from superseded PRD material.

        ``prd parse`` records a revision and touches only PRD and requirement
        rows; feature and task rows are rebuilt by planning. A graph is current
        when no *material* PRD revision was recorded after the last planning
        batch that wrote graph rows for the PRD. Title-only revisions keep the
        material digest and never make a graph stale. A PRD with no planning
        batch at all (legacy per-event graphs) has unknown provenance and is
        not judged here.
        """
        current = conn.execute(
            "SELECT revision, material_sha256 FROM prds WHERE id = ?", (prd_id,)
        ).fetchone()
        if current is None or current[1] is None:
            return None  # An unbound PRD is refused by the PRD binding gate.
        content_actions = {"prd.parsed", "prd.revised"}
        oldest_content_after_plan: tuple[str, Any] | None = None
        planned = False
        cursor = conn.execute(
            "SELECT action, payload_json FROM events WHERE action IN "
            "('prd.parsed', 'prd.revised', 'planning.batch_applied') "
            "AND COALESCE(json_extract(payload_json, '$.prd_id'), ?) = ? "
            "ORDER BY rowid DESC",
            (DEFAULT_PRD_ID, prd_id),
        )
        for action, raw_payload in cursor:
            try:
                payload = json.loads(raw_payload)
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            if action != "planning.batch_applied":
                oldest_content_after_plan = (action, payload)
                continue
            operations = payload.get("operations")
            if not isinstance(operations, list):
                continue
            embedded_content = [
                operation
                for operation in operations
                if isinstance(operation, dict)
                and operation.get("action") in content_actions
            ]
            if len(operations) > len(embedded_content):
                # This batch wrote graph rows from the revision current at its
                # append (its own embedded content, when present, included).
                planned = True
                break
            for operation in embedded_content:
                oldest_content_after_plan = (
                    str(operation.get("action")),
                    operation.get("payload_json"),
                )
        cursor.close()
        if not planned or oldest_content_after_plan is None:
            return None
        action, content = oldest_content_after_plan
        planned_material = (
            content.get("parent_material_sha256")
            if action == "prd.revised" and isinstance(content, dict)
            else None
        )
        if planned_material is not None and planned_material == current[1]:
            return None
        return (
            f"the task graph for PRD '{prd_id}' was planned before its current "
            f"revision {current[0]}; run `anvil plan` to regenerate tasks from "
            "the current PRD before claiming."
        )

    def _validate_claim_created_locked(
        self,
        conn: sqlite3.Connection,
        payload: ClaimCreatedPayload,
    ) -> None:
        """Run the claim.created concurrency guards against a fresh snapshot.

        Invoked from ``_check_claim_created`` while holding a BEGIN IMMEDIATE
        write lock, so every read sees the latest committed state. Raises
        :class:`EventRejected` on any guard failure; performs no writes.
        """
        row = conn.execute(
            "SELECT status, prd_id FROM tasks WHERE id = ?", (payload.task_id,)
        ).fetchone()
        if row is None:
            raise EventRejected(f"claim.created: task '{payload.task_id}' not found.")
        actual_status = row[0]
        if actual_status not in ("ready", "claimed"):
            raise EventRejected(
                f"claim.created: concurrency guard failed for task "
                f"'{payload.task_id}'. Expected status 'ready', got "
                f"'{actual_status}'. Another claim may have already acquired "
                "this task."
            )
        stale_graph = self._prd_task_graph_stale_reason(conn, row[1] or DEFAULT_PRD_ID)
        if stale_graph is not None:
            raise EventRejected(f"claim.created: {stale_graph}")

        terminal = tuple(status.value for status in TERMINAL_BUNDLE_STATUSES)
        placeholders = ",".join("?" for _ in terminal)
        active_bundle = conn.execute(
            f"""SELECT b.id
                  FROM execution_bundle_members m
                  JOIN execution_bundles b ON b.id = m.bundle_id
                 WHERE m.task_id = ?
                   AND b.status NOT IN ({placeholders})
                 ORDER BY b.id
                 LIMIT 1""",
            (payload.task_id,) + terminal,
        ).fetchone()
        if active_bundle is not None:
            raise EventRejected(
                f"claim.created: task '{payload.task_id}' belongs to active "
                f"execution bundle '{active_bundle[0]}'. Use the bundle "
                "coordinator claim flow instead of an independent task claim."
            )

        # Replay / idempotent re-apply: if THIS claim id is already present we
        # are re-seeing a committed event (crash-recovery forward catch-up or a
        # duplicated git-merged line). Its own row would otherwise register as a
        # self-conflict; skip the guards entirely — INSERT OR IGNORE makes the
        # write a no-op anyway.
        existing = conn.execute(
            "SELECT 1 FROM claims WHERE id = ?", (payload.id,)
        ).fetchone()
        if existing is not None:
            return

        expected_generation = int(
            conn.execute(
                "SELECT COALESCE(MAX(generation), 0) + 1 "
                "FROM claims WHERE task_id = ?",
                (payload.task_id,),
            ).fetchone()[0]
        )
        if (
            payload.generation is not None
            and payload.generation != expected_generation
        ):
            raise EventRejected(
                "claim.created: generation must equal the next authoritative "
                f"task generation ({expected_generation})."
            )
        if payload.generation is None and payload.attestation_context is not None:
            raise EventRejected(
                "claim.created: attestation context requires an explicit generation."
            )

        context = payload.attestation_context
        if context is not None:
            if payload.bundle_claim_id is not None:
                raise EventRejected(
                    "claim.created: bundle member claims cannot carry attestation context."
                )
            if context.prd_id != row[1]:
                raise EventRejected("claim.created: attestation PRD binding mismatch.")
            prd_row = conn.execute(
                "SELECT revision FROM prds WHERE id = ?", (context.prd_id,)
            ).fetchone()
            if prd_row is None or int(prd_row[0]) != context.prd_revision:
                raise EventRejected("claim.created: attestation PRD revision mismatch.")
            context_paths = [entry.path for entry in context.expected_paths]
            if context_paths != [str(path) for path in payload.expected_files]:
                raise EventRejected(
                    "claim.created: attestation paths must exactly bind expected_files."
                )

        # Same-task race guard (TOCTOU): the status check above admits a
        # 'claimed' task so a replayed claim.created can still run its
        # idempotent write. That tolerance is exactly what lets a *concurrent*
        # second claim slip through — the loser of a same-task race finds the
        # task already 'claimed', passes the status check, and (pre-fix) inserts
        # a SECOND active claim row whose 0-row task UPDATE goes unnoticed.
        # Reject whenever a DIFFERENT active claim already exists on this task.
        # This is never overridable by --force: two live leases on one task is
        # never valid (force only overrides cross-task file/group overlap).
        active_same_task = conn.execute(
            "SELECT id, claimed_by FROM claims "
            "WHERE task_id = ? AND status = 'active' AND id != ?",
            (payload.task_id, payload.id),
        ).fetchone()
        if active_same_task is not None:
            raise EventRejected(
                f"claim.created: concurrency guard failed for task "
                f"'{payload.task_id}'. Active claim '{active_same_task[0]}' by "
                f"'{active_same_task[1]}' already holds this task. Another claim "
                "acquired it first."
            )

        self._check_claim_file_overlap(conn, payload)
        self._check_claim_group_overlap(conn, payload)

    def _check_claim_file_overlap(
        self,
        conn: sqlite3.Connection,
        payload: ClaimCreatedPayload,
    ) -> None:
        """Reject the claim if its ``expected_files`` overlap an active claim.

        Runs inside ``append()``'s serialized critical section (flock + thread
        lock), making it the atomic source of truth for file-overlap conflicts
        — the partner half of the TOCTOU fix described in
        ``_check_claim_created``. A conflict is an active claim by a DIFFERENT
        actor on a DIFFERENT task that shares at least one ``expected_files``
        entry. Same-actor and same-task active claims are not conflicts (they
        mirror ``ClaimManager.check_conflicts``' self/own-task skips). With
        ``payload.force`` set, the overlap is logged and allowed through.
        """
        try:
            new_files = canonical_claim_file_scope(payload.expected_files or [])
        except BundlePlanningError as exc:
            raise EventRejected(f"claim.created: invalid claim file scope: {exc}") from exc
        if not new_files:
            return

        rows = conn.execute(
            "SELECT id, claimed_by, task_id, expected_files, bundle_claim_id "
            "FROM claims WHERE status = 'active'"
        ).fetchall()

        for row in rows:
            other_id = row[0]
            other_actor = row[1]
            other_task_id = row[2]
            # Skip the owning actor's own claims and same-task re-claims, exactly
            # like the pre-claim check in ClaimManager.check_conflicts.
            if other_task_id == payload.task_id:
                continue
            other_bundle_claim_id = row[4]
            if other_actor == payload.claimed_by and other_bundle_claim_id is None:
                continue
            try:
                other_files = canonical_claim_file_scope(json.loads(row[3] or "[]"))
            except (json.JSONDecodeError, TypeError):
                continue
            except BundlePlanningError as exc:
                raise EventRejected(
                    f"claim.created: invalid active claim file scope: {exc}"
                ) from exc
            overlap = sorted(new_files & other_files)
            if not overlap:
                continue
            if payload.force and other_bundle_claim_id is None:
                logger.warning(
                    "Forced claim %r on task %r: in-transaction file overlap "
                    "with active claim %r by %r (files: %r) — overridden.",
                    payload.id,
                    payload.task_id,
                    other_id,
                    other_actor,
                    overlap,
                )
                continue
            raise EventRejected(
                f"claim.created: concurrency guard failed for task "
                f"'{payload.task_id}'. expected_files overlap active claim "
                f"'{other_id}' by '{other_actor}' (files: {overlap}). Another "
                "claim acquired these files first; re-pick a task or use "
                "--force to override."
            )

    def _check_claim_group_overlap(
        self,
        conn: sqlite3.Connection,
        payload: ClaimCreatedPayload,
    ) -> None:
        """Reject the claim if its task shares a conflict_group with an active claim.

        Second half of the TOCTOU fix: ``ClaimManager._check_group_conflicts``
        runs OUTSIDE the serialized write path, so two concurrent claims on two
        *different* tasks that share a conflict_group can both pass that
        pre-check and both commit. This re-check runs inside the same
        flock + BEGIN IMMEDIATE critical section, comparing the claimed task's
        conflict_groups against the conflict_groups of every task that already
        holds a DIFFERENT active claim. A non-empty intersection is a conflict —
        rejected unless ``payload.force`` overrides it (mirroring the pre-check's
        warn-and-proceed behaviour).
        """
        group_row = conn.execute(
            "SELECT conflict_groups FROM tasks WHERE id = ?", (payload.task_id,)
        ).fetchone()
        if group_row is None:
            return
        try:
            my_groups: set[str] = {str(g) for g in json.loads(group_row[0] or "[]")}
        except (json.JSONDecodeError, TypeError):
            return
        if not my_groups:
            return

        # Active claims on OTHER tasks, joined to those tasks' conflict_groups.
        rows = conn.execute(
            """
            SELECT c.id, c.claimed_by, c.task_id, t.conflict_groups
              FROM claims c
              JOIN tasks t ON t.id = c.task_id
             WHERE c.status = 'active'
            """
        ).fetchall()

        for row in rows:
            other_claim_id = row[0]
            other_actor = row[1]
            other_task_id = row[2]
            if other_task_id == payload.task_id:
                continue
            try:
                other_groups = {str(g) for g in json.loads(row[3] or "[]")}
            except (json.JSONDecodeError, TypeError):
                continue
            shared = sorted(my_groups & other_groups)
            if not shared:
                continue
            if payload.force:
                logger.warning(
                    "Forced claim %r on task %r: in-transaction conflict_group "
                    "overlap with active claim %r on task %r by %r "
                    "(groups: %r) — overridden.",
                    payload.id,
                    payload.task_id,
                    other_claim_id,
                    other_task_id,
                    other_actor,
                    shared,
                )
                continue
            raise EventRejected(
                f"claim.created: concurrency guard failed for task "
                f"'{payload.task_id}'. conflict_group overlap (groups: {shared}) "
                f"with active claim '{other_claim_id}' on task '{other_task_id}' "
                f"by '{other_actor}'. Another claim in this group is active; "
                "re-pick a task or use --force to override."
            )

    def _write_claim_created(
        self,
        conn: sqlite3.Connection,
        payload: ClaimCreatedPayload,
        event: Event,
    ) -> None:
        """INSERT the claim and transition the task ready → claimed.

        Payload fields (all required):
            id (str)                — claim PK
            task_id (str)          — FK into tasks
            claimed_by (str)       — agent identifier
            claim_type (str)       — ClaimType value
            status (str)           — must be 'active' for a new claim
            branch (str | None)
            worktree_path (str | None)
            expected_files (list[str])
            created_at (str)       — ISO 8601 UTC
            lease_expires_at (str) — ISO 8601 UTC
            last_heartbeat_at (str) — ISO 8601 UTC

        Idempotent: INSERT OR IGNORE on the claim id PK — replay is safe. The
        task UPDATE keeps its WHERE status='ready' guard; when the task is
        already 'claimed' (replay of a committed claim) it matches 0 rows
        harmlessly, which ``_check_claim_created`` already determined is
        acceptable.
        """
        claim_id: str = payload.id
        task_id: str = payload.task_id
        claimed_by: str = payload.claimed_by
        claim_type: str = payload.claim_type
        status: str = payload.status
        created_at: str = payload.created_at
        lease_expires_at: str = payload.lease_expires_at
        last_heartbeat_at: str = payload.last_heartbeat_at
        branch: str | None = payload.branch
        worktree_path: str | None = payload.worktree_path
        git_metadata = payload.git_metadata
        root_set = payload.root_set
        expected_files = payload.expected_files
        generation = payload.generation
        if generation is None:
            # Legacy replay only: old events cannot attest, but their lifecycle
            # still receives a deterministic per-task generation.
            generation = int(
                conn.execute(
                    "SELECT COALESCE(MAX(generation), 0) + 1 "
                    "FROM claims WHERE task_id = ?",
                    (task_id,),
                ).fetchone()[0]
            )
        attestation_context = payload.attestation_context
        timestamp: str = event.timestamp.astimezone(datetime.UTC).isoformat()

        if event.target_kind != "claim" or event.target_id != claim_id:
            return
        if conn.execute(
            "SELECT 1 FROM tasks WHERE id = ? AND status = 'closed'", (task_id,),
        ).fetchone():
            return  # A prior closure wins over a divergent claim creation.

        # A claim ID identifies one immutable creation fact. Merged branches
        # can independently reuse an ID for different tasks; the first
        # HLC-ordered fact wins, and a losing duplicate must have no projection
        # side effects on either its task or a competing bundle.
        existing_claim = conn.execute(
            "SELECT task_id FROM claims WHERE id = ?", (claim_id,)
        ).fetchone()
        if existing_claim is not None:
            fingerprint = self._claim_creation_fingerprint(payload)
            lineage = conn.execute(
                "SELECT creation_fingerprint FROM claim_replay_lineages "
                "WHERE claim_id = ?",
                (claim_id,),
            ).fetchone()
            if lineage is None:
                conn.execute(
                    "INSERT INTO claim_replay_lineages "
                    "(claim_id, creation_fingerprint) VALUES (?, ?)",
                    (claim_id, fingerprint),
                )
            elif lineage[0] != fingerprint:
                conn.execute(
                    "UPDATE claim_replay_lineages SET collision_detected = 1 "
                    "WHERE claim_id = ?",
                    (claim_id,),
                )
            return

        try:
            self._check_invalidation_claim_actor(conn, task_id, claimed_by)
        except EventRejected as exc:
            raise TransactionAborted(str(exc)) from exc

        # Replay is write-only. Preserve first-writer exclusion when a prior
        # standalone or internal bundle authorization already owns this task;
        # losing claim descendants fail closed because their claim row is absent.
        if conn.execute(
            "SELECT 1 FROM claims WHERE task_id = ? AND status = 'active' "
            "AND bundle_claim_id IS NOT NULL LIMIT 1",
            (task_id,),
        ).fetchone():
            return
        try:
            incoming_files = canonical_claim_file_scope(payload.expected_files or [])
        except BundlePlanningError:
            # Early standalone claims allowed glob scopes. Dropping those
            # immutable facts also drops their evidence and breaks later review
            # replay. Preserve only the pre-binding historical shape; live
            # append and every modern claim still require portable exact paths.
            if not self._replaying or payload.model_fields_set.intersection({
                "actor_input", "generation", "attestation_context", "git_metadata", "root_set",
            }):
                return
            if not all(isinstance(path, str) for path in payload.expected_files):
                return
            try:
                canonical_claim_file_scope(
                    path.translate(str.maketrans("*?[]", "xxxx"))
                    for path in payload.expected_files
                )
            except BundlePlanningError:
                return
            # A historical glob cannot be compared to an exact modern bundle
            # reservation. Refuse rather than assume their scopes are disjoint.
            if conn.execute(
                "SELECT 1 FROM claims WHERE status = 'active' "
                "AND bundle_claim_id IS NOT NULL LIMIT 1"
            ).fetchone():
                return
            incoming_files = set(payload.expected_files)
        task_group_row = conn.execute(
            "SELECT conflict_groups FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        incoming_groups = set(
            json.loads(task_group_row[0] or "[]") if task_group_row else []
        )
        for bundle_child in conn.execute(
            "SELECT c.expected_files, t.conflict_groups FROM claims c "
            "JOIN tasks t ON t.id = c.task_id WHERE c.status = 'active' "
            "AND c.bundle_claim_id IS NOT NULL"
        ).fetchall():
            try:
                if incoming_files and incoming_files.intersection(
                    canonical_claim_file_scope(json.loads(bundle_child[0] or "[]"))
                ):
                    return
            except BundlePlanningError:
                return
            if incoming_groups.intersection(json.loads(bundle_child[1] or "[]")):
                return

        terminal = tuple(bundle_status.value for bundle_status in TERMINAL_BUNDLE_STATUSES)
        terminal_placeholders = ",".join("?" for _ in terminal)
        # Git branches can independently create a bundle and claim one of its
        # tasks. The claim may already have evidence/review descendants, so
        # dropping it would poison replay on those FKs. Deterministically let
        # the complete claim lineage win in merged history: retire competing
        # bundles, then project the claim normally. Live append still rejects
        # this ordering in _validate_claim_created_locked.
        conn.execute(
            f"""UPDATE execution_bundles
                   SET status = 'superseded',
                       updated_at = CASE
                           WHEN updated_at < ? THEN ?
                           ELSE updated_at
                       END
                 WHERE id IN (
                    SELECT b.id
                      FROM execution_bundle_members m
                      JOIN execution_bundles b ON b.id = m.bundle_id
                     WHERE m.task_id = ?
                       AND b.status NOT IN ({terminal_placeholders})
                 )""",
            (timestamp, timestamp, task_id) + terminal,
        )

        # INSERT OR IGNORE: idempotent on replay — duplicate claim.created events
        # (after crash mid-transaction) do not produce duplicate rows.
        inserted = conn.execute(
            """
            INSERT OR IGNORE INTO claims
                (id, task_id, claimed_by, claim_type, status, branch,
                 worktree_path, git_metadata, root_set, session_id, expected_files, generation,
                 attestation_context, created_at,
                 lease_expires_at, last_heartbeat_at, released_at, release_reason)
            VALUES
                (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
            """,
            (
                claim_id,
                task_id,
                claimed_by,
                claim_type,
                status,
                branch,
                worktree_path,
                (
                    json.dumps(
                        git_metadata.model_dump(mode="json"),
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    if git_metadata is not None
                    else None
                ),
                (
                    json.dumps(
                        root_set.model_dump(mode="json"),
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    if root_set is not None
                    else None
                ),
                getattr(payload, "session_id", None),
                json.dumps(expected_files),
                generation,
                (
                    json.dumps(
                        attestation_context.model_dump(mode="json"),
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    if attestation_context is not None
                    else None
                ),
                created_at,
                lease_expires_at,
                last_heartbeat_at,
            ),
        )
        # Distinct Git branches can allocate different claim ids for the same
        # task generation. The unique index makes the first replay-ordered
        # lineage authoritative; the loser has no row, so descendants fail
        # closed instead of aborting rebuild on a foreign-key insert below.
        if inserted.rowcount != 1:
            return
        conn.execute(
            "INSERT OR IGNORE INTO claim_replay_lineages "
            "(claim_id, creation_fingerprint) VALUES (?, ?)",
            (claim_id, self._claim_creation_fingerprint(payload)),
        )

        # Side-effect: transition the task status from 'ready' → 'claimed'.
        # The WHERE status='ready' guard is preserved; on an already-claimed
        # task it matches 0 rows (acceptable per the check) and on a fresh ready
        # task it promotes to claimed.
        conn.execute(
            """
            UPDATE tasks
               SET status = 'claimed',
                   updated_at = ?
             WHERE id = ?
               AND status = 'ready'
            """,
            (timestamp, task_id),
        )

    @staticmethod
    def _claim_release_target(force: bool) -> tuple[str, str]:
        """Return (target_status, SQL status_guard) for a claim release (pure).

        Force-release writes a distinct terminal status (force_released) so the
        audit trail captures the override; normal release uses 'released'. Force
        also allows non-active claims to be released so a stranded stale claim
        can be cleaned up after the fact.
        """
        if force:
            return "force_released", "status NOT IN ('released', 'force_released')"
        return "released", "status = 'active'"

    def _check_claim_released(
        self,
        conn: sqlite3.Connection,
        payload: ClaimReleasedPayload,
        event: EventDraft,
    ) -> None:
        """Decide whether a claim release mutates or is an idempotent no-op.

        The old handler ran the guarded UPDATE then on a 0-row result: claim
        not found → TransactionAborted; already-terminal → warn.idempotent_no_op
        + silent return. This check reproduces those on read-only state: reject
        a missing claim, or signal an ``IdempotentNoOp`` (carrying the warn-log
        metadata so the prior tombstone is still emitted) for an already-terminal
        claim that the guard would not match.
        """
        claim_id: str = payload.claim_id
        if event.target_kind != "claim" or event.target_id != claim_id:
            raise EventRejected("claim.released: event target mismatch.")
        if event.actor != payload.released_by:
            raise EventRejected("claim.released: event actor mismatch.")
        self._reject_claim_replay_collision(conn, claim_id, "claim.released")
        row = conn.execute(
            "SELECT status, bundle_claim_id, claimed_by, task_id FROM claims WHERE id = ?",
            (claim_id,),
        ).fetchone()
        if row is None:
            raise EventRejected(f"claim.released: claim '{claim_id}' not found.")
        if row[1] is not None:
            raise EventRejected(
                "claim.released: bundle member authorizations are managed by "
                "their coordinator claim."
            )
        if not payload.force and row[2] != payload.released_by:
            raise EventRejected(
                "claim.released: only the exact claim owner may release without force."
            )
        current_status = row[0]
        if payload.force:
            guard_matches = current_status not in ("released", "force_released")
        else:
            guard_matches = current_status == "active"
        if not guard_matches:
            # Already terminal — idempotent no-op; the old handler emitted a
            # warn.idempotent_no_op line and returned without raising.
            raise _idempotent_no_op(
                f"claim.released: claim '{claim_id}' already has status "
                f"'{current_status}'; treating as idempotent no-op.",
                warn_action="claim.released",
                warn_target_id=claim_id or "",
            )
        if current_status != "active":
            # Force can release a claim that already went stale. By then
            # another claim may hold the task, and the write below would
            # return that claim's task to 'ready': its holder could no longer
            # submit and nobody else could claim. Refused here, not skipped in
            # the write, so logs written before this check replay unchanged.
            holder = conn.execute(
                "SELECT id, claimed_by FROM claims WHERE task_id = ? AND status = 'active' "
                "ORDER BY id LIMIT 1",
                (row[3],),
            ).fetchone()
            if holder is not None:
                raise EventRejected(
                    f"claim.released: claim '{claim_id}' is {current_status} and task "
                    f"'{row[3]}' has since been claimed by '{holder[1]}' (claim "
                    f"'{holder[0]}'). Releasing '{claim_id}' would take the task away "
                    f"from that claim. '{claim_id}' no longer holds the task, so there "
                    "is nothing to release."
                )

    def _write_claim_released(
        self,
        conn: sqlite3.Connection,
        payload: ClaimReleasedPayload,
        event: Event,
    ) -> None:
        """Release the claim and return its task to 'ready'.

        Payload fields (all required):
            claim_id (str)       — PK of the claim to release
            released_by (str)    — agent releasing the claim
            release_reason (str) — human-readable reason

        ``_check_claim_released`` already proved the guard matches, so the
        claims UPDATE always hits a row. The task UPDATE keeps its widened
        WHERE-status guard and tolerates 0 rows (the task may have legitimately
        advanced).
        """
        claim_id: str = payload.claim_id
        child_row = conn.execute(
            "SELECT bundle_claim_id, claimed_by, generation FROM claims WHERE id = ?",
            (claim_id,),
        ).fetchone()
        if (
            event.target_kind != "claim"
            or event.target_id != claim_id
            or child_row is None
            or child_row[0] is not None
            or (not payload.force and child_row[1] != payload.released_by)
        ):
            return
        if self._claim_replay_collision(conn, claim_id):
            return
        release_reason: str | None = payload.release_reason
        force: bool = payload.force
        timestamp: str = event.timestamp.isoformat()

        target_status, status_guard = self._claim_release_target(force)

        released = conn.execute(
            f"""
            UPDATE claims
               SET status = ?,
                   released_at = ?,
                   release_reason = ?
             WHERE id = ?
               AND {status_guard}
            """,  # noqa: S608 — status_guard is a literal, not user input
            (target_status, timestamp, release_reason, claim_id),
        )
        if released.rowcount == 1:
            conn.execute(
                "UPDATE claim_progress_attestations "
                "SET invalidated_by_event_id = ? "
                "WHERE claim_id = ? AND generation = ? "
                "AND consumed_by_event_id IS NULL "
                "AND invalidated_by_event_id IS NULL",
                (event.id, claim_id, child_row[2]),
            )

        # Side-effect: return the task to 'ready'. Widened from the original
        # WHERE status='claimed' (which would TransactionAborted on tasks that
        # had advanced to in_progress or blocked) to all post-claim, pre-done
        # statuses. Critic flagged this: release --force is supposed to work
        # even when the task has progressed mid-work.
        task_row = conn.execute(
            "SELECT task_id FROM claims WHERE id = ?", (claim_id,)
        ).fetchone()
        if task_row is not None:
            task_id = task_row[0]
            conn.execute(
                """
                UPDATE tasks
                   SET status = 'ready',
                       updated_at = ?
                 WHERE id = ?
                   AND status IN ('claimed', 'in_progress', 'blocked')
                """,
                (timestamp, task_id),
            )
            # 0 rows is now acceptable: the task may have legitimately advanced
            # to needs_review, accepted, or done in parallel (Phase 5 completion).
            # No error — releasing the claim is the right behaviour regardless.

    def _check_claim_renewed(
        self,
        conn: sqlite3.Connection,
        payload: ClaimRenewedPayload,
        event: EventDraft,
    ) -> None:
        """Confirm the claim exists and is active before extending its lease.

        Was two validation guards in the old handler (claim not found; claim not
        active) interpreted from a 0-row UPDATE; both now reject up front.
        """
        claim_id: str = payload.claim_id
        conn.execute("BEGIN IMMEDIATE")
        try:
            if event.target_kind != "claim" or event.target_id != claim_id:
                raise EventRejected("claim.renewed: event target mismatch.")
            if payload.renewed_by is None or event.actor != payload.renewed_by:
                raise EventRejected("claim.renewed: event actor mismatch.")
            self._reject_claim_replay_collision(conn, claim_id, "claim.renewed")
            row = conn.execute(
                "SELECT status, bundle_claim_id, claimed_by, generation, "
                "attestation_context FROM claims WHERE id = ?",
                (claim_id,),
            ).fetchone()
            if row is None:
                raise EventRejected(f"claim.renewed: claim '{claim_id}' not found.")
            if row[1] is not None:
                raise EventRejected(
                    "claim.renewed: renew the public bundle coordinator claim instead."
                )
            if row[2] != payload.renewed_by:
                raise EventRejected(
                    "claim.renewed: only the exact claim owner may renew."
                )
            actual_status = row[0]
            if actual_status != "active":
                raise EventRejected(
                    f"claim.renewed: cannot renew claim '{claim_id}' "
                    f"with status '{actual_status}' (must be 'active')."
                )
            if payload.attestation_digest is not None:
                if row[4] is None or row[3] != payload.attestation_generation:
                    raise EventRejected(
                        "claim.renewed: attestation generation or context mismatch."
                    )
                attestation = conn.execute(
                    "SELECT trust_mode FROM claim_progress_attestations "
                    "WHERE semantic_digest = ? AND claim_id = ? AND generation = ? "
                    "AND claimed_by = ? AND consumed_by_event_id IS NULL "
                    "AND invalidated_by_event_id IS NULL AND collision_detected = 0",
                    (
                        payload.attestation_digest,
                        claim_id,
                        payload.attestation_generation,
                        payload.renewed_by,
                    ),
                ).fetchone()
                if (
                    attestation is None
                    or attestation[0] != payload.attestation_trust_mode
                ):
                    raise EventRejected(
                        "claim.renewed: pending attestation binding mismatch."
                    )
        finally:
            conn.execute("COMMIT")

    def _write_claim_renewed(
        self,
        conn: sqlite3.Connection,
        payload: ClaimRenewedPayload,
        event: Event,
    ) -> None:
        """Extend the lease on an active claim.

        Payload fields (all required):
            claim_id (str)          — PK of the claim to renew
            lease_expires_at (str)  — new expiry (ISO 8601 UTC)
            last_heartbeat_at (str) — updated heartbeat timestamp (ISO 8601 UTC)

        Does NOT mutate the tasks table.

        ``_check_claim_renewed`` already proved the claim exists and is active,
        so the WHERE status='active' UPDATE always hits a row.

        The event-level timestamp is not used here — the renewed lease timestamps
        come from the payload itself.
        """
        claim_id: str = payload.claim_id
        child_row = conn.execute(
            "SELECT bundle_claim_id, claimed_by, generation, attestation_context, status "
            "FROM claims WHERE id = ?",
            (claim_id,),
        ).fetchone()
        renewed_by = payload.renewed_by
        if (
            event.target_kind != "claim"
            or event.target_id != claim_id
            or child_row is None
            or child_row[0] is not None
            or (renewed_by is not None and child_row[1] != renewed_by)
        ):
            return
        if self._claim_replay_collision(conn, claim_id):
            return
        lease_expires_at: str = payload.lease_expires_at
        last_heartbeat_at: str = payload.last_heartbeat_at

        if payload.attestation_digest is not None:
            if (
                child_row[3] is None
                or child_row[2] != payload.attestation_generation
                or child_row[4] != "active"
            ):
                return
            consumed = conn.execute(
                "UPDATE claim_progress_attestations "
                "SET consumed_by_event_id = ?, consumed_at = ? "
                "WHERE semantic_digest = ? AND claim_id = ? AND generation = ? "
                "AND claimed_by = ? AND trust_mode = ? "
                "AND consumed_by_event_id IS NULL "
                "AND invalidated_by_event_id IS NULL AND collision_detected = 0",
                (
                    event.id,
                    last_heartbeat_at,
                    payload.attestation_digest,
                    claim_id,
                    payload.attestation_generation,
                    renewed_by,
                    payload.attestation_trust_mode,
                ),
            )
            if consumed.rowcount != 1:
                return

        conn.execute(
            """
            UPDATE claims
               SET lease_expires_at = ?,
                   last_heartbeat_at = ?
             WHERE id = ?
               AND status = 'active'
            """,
            (lease_expires_at, last_heartbeat_at, claim_id),
        )

    def _check_claim_stale(
        self,
        conn: sqlite3.Connection,
        payload: ClaimStalePayload,
        event: EventDraft,
    ) -> None:
        """Decide whether marking a claim stale mutates or is a no-op.

        The old handler ran the guarded UPDATE then on a 0-row result: claim not
        found → TransactionAborted; not active (already stale / terminal) →
        warn.idempotent_no_op + silent return. This check reproduces those on
        read-only state: reject a missing claim, or signal an ``IdempotentNoOp``
        (carrying warn-log metadata) for a non-active claim.
        """
        _ = event
        claim_id: str = payload.claim_id
        self._reject_claim_replay_collision(conn, claim_id, "claim.stale")
        row = conn.execute(
            "SELECT status, bundle_claim_id FROM claims WHERE id = ?", (claim_id,)
        ).fetchone()
        if row is None:
            raise EventRejected(f"claim.stale: claim '{claim_id}' not found.")
        if row[1] is not None:
            raise EventRejected(
                "claim.stale: reap the public bundle coordinator claim instead."
            )
        current_status = row[0]
        if current_status != "active":
            raise _idempotent_no_op(
                f"claim.stale: claim '{claim_id}' already has status "
                f"'{current_status}'; treating as idempotent no-op.",
                warn_action="claim.stale",
                warn_target_id=claim_id or "",
            )

    def _write_claim_stale(
        self,
        conn: sqlite3.Connection,
        payload: ClaimStalePayload,
        event: Event,
    ) -> None:
        """Mark an active claim as stale and return the task to 'ready'.

        Payload fields (all required):
            claim_id (str)    — PK of the claim to mark stale
            detected_at (str) — when staleness was detected (ISO 8601 UTC)
            reason (str)      — typically 'lease_expired'

        ``_check_claim_stale`` already proved the claim is active, so the WHERE
        status='active' UPDATE always hits a row.

        Side-effect: UPDATE tasks SET status='ready' WHERE id=task_id AND
        status IN ('claimed', 'in_progress', 'blocked').  If the task status
        has already moved beyond those states (e.g., accepted, done), the
        UPDATE is a no-op — that is intentional and not an error.
        """
        claim_id: str = payload.claim_id
        child_row = conn.execute(
            "SELECT bundle_claim_id, generation FROM claims WHERE id = ?", (claim_id,)
        ).fetchone()
        if child_row is not None and child_row[0] is not None:
            return
        if self._claim_replay_collision(conn, claim_id):
            return
        timestamp: str = event.timestamp.isoformat()

        staled = conn.execute(
            """
            UPDATE claims
               SET status = 'stale',
                   released_at = ?,
                   release_reason = 'lease_expired'
             WHERE id = ?
               AND status = 'active'
            """,
            (timestamp, claim_id),
        )
        if staled.rowcount == 1 and child_row is not None:
            conn.execute(
                "UPDATE claim_progress_attestations "
                "SET invalidated_by_event_id = ? "
                "WHERE claim_id = ? AND generation = ? "
                "AND consumed_by_event_id IS NULL "
                "AND invalidated_by_event_id IS NULL",
                (event.id, claim_id, child_row[1]),
            )

        # Side-effect: return the task to 'ready' if it is still in an
        # active-work status.  Tasks already at accepted/done/rejected are
        # left untouched — the work completed before the lease expired.
        task_row = conn.execute(
            "SELECT task_id FROM claims WHERE id = ?", (claim_id,)
        ).fetchone()
        if task_row is not None:
            task_id = task_row[0]
            conn.execute(
                """
                UPDATE tasks
                   SET status = 'ready',
                       updated_at = ?
                 WHERE id = ?
                   AND status IN ('claimed', 'in_progress', 'blocked')
                """,
                (timestamp, task_id),
            )
            # No error if 0 rows — the task may have been completed already.

    # ------------------------------------------------------------------
    # Phase 5 handlers — completion flow
    # ------------------------------------------------------------------

    @staticmethod
    def _claim_command_proof_material_is_valid(
        proof: ClaimCommandProof, *, require_configured_trust: bool
    ) -> bool:
        """Recompute every durable command-proof identity and trust assertion."""
        core = proof.evidence_core.model_dump(mode="json")
        semantic_projection = claim_command_semantic_projection(proof.evidence_core)
        try:
            command_bytes = base64.b64decode(
                proof.evidence_core.command_base64.encode("ascii"), validate=True
            )
            output_bytes = base64.b64decode(
                proof.evidence_core.output_base64.encode("ascii"), validate=True
            )
            command = command_bytes.decode("utf-8", errors="strict")
            semantic_digest = domain_separated_sha256(
                _COMMAND_PROOF_SEMANTIC_DOMAIN,
                semantic_projection,
                max_bytes=_PROGRESS_ATTESTATION_MAX_BYTES,
                max_nodes=canonical_node_budget_for_bytes(
                    _PROGRESS_ATTESTATION_MAX_BYTES
                ),
                max_string_bytes=_PROGRESS_ATTESTATION_MAX_BYTES,
            )
            ended_at = datetime.datetime.fromisoformat(
                proof.evidence_core.ended_at.replace("Z", "+00:00")
            )
        except (CanonicalJsonRefusal, UnicodeError, ValueError):
            return False
        if not _command_cwd_is_canonical(proof.evidence_core.cwd_relative):
            return False
        if (
            proof.evidence_core.exit_code != 0
            or proof.exit_code != 0
            or command != proof.command
            or hashlib.sha256(output_bytes).hexdigest()
            != proof.evidence_core.output_sha256
            or proof.output_sha256 != proof.evidence_core.output_sha256
            or proof.semantic_digest != semantic_digest
            or proof.captured_at != ended_at
        ):
            return False
        issuer = proof.issuer
        if proof.trust_mode == "claim_owner_self_attested":
            return issuer is None and proof.issuer_id is None
        if issuer is None or proof.issuer_id is None:
            return False
        try:
            genuine_id = signing.fingerprint(issuer.public_key)
        except ValueError:
            return False
        cryptographically_valid = (
            issuer.algorithm == "ed25519"
            and issuer.signer_id == proof.issuer_id == genuine_id
            and signing.verify(
                issuer.public_key,
                canonical_json_bytes(
                    core,
                    max_bytes=_PROGRESS_ATTESTATION_MAX_BYTES,
                    max_nodes=canonical_node_budget_for_bytes(
                        _PROGRESS_ATTESTATION_MAX_BYTES
                    ),
                    max_string_bytes=_PROGRESS_ATTESTATION_MAX_BYTES,
                ),
                issuer.signature,
            )
        )
        if not cryptographically_valid or not require_configured_trust:
            return cryptographically_valid
        configured_path = os.environ.get("ANVIL_TRUST_LIST")
        trust_path = (
            Path(configured_path).expanduser()
            if configured_path
            else Path.home() / ".anvil" / "trust.txt"
        )
        return signing.is_trusted(
            issuer.public_key, signing.load_trust_list(trust_path)
        )

    @staticmethod
    def _hook_command_proof_material_is_valid(proof: CommandProof) -> bool:
        """Recompute the integrity identity of one attributed hook proof."""
        if proof.attribution is None or proof.semantic_digest is None:
            return False
        try:
            expected = hook_command_semantic_digest(
                attribution=proof.attribution,
                command=proof.command,
                exit_code=proof.exit_code,
                output_sha256=proof.output_sha256,
                captured_at=proof.captured_at,
            )
        except (CanonicalJsonRefusal, ValueError):
            return False
        return proof.semantic_digest == expected

    def _hook_command_proof_batch_matches_claim(
        self,
        conn: sqlite3.Connection,
        payload: EvidenceSubmittedPayload,
        event: EventDraft | Event,
        *,
        authoritative_now: datetime.datetime | None = None,
        allow_historical_unattributed: bool = False,
    ) -> bool:
        """Bind hook proofs to the exact active claim that produced them.

        Pre-T008.1 events carried no attribution. Replay may retain that exact
        historical all-unattributed shape, but live append never accepts it and
        a mixed attributed/unattributed batch is never a compatibility shape.
        """
        proofs = [proof for proof in payload.proofs if isinstance(proof, CommandProof)]
        if not proofs:
            return True
        attributed = [proof.attribution is not None for proof in proofs]
        if not any(attributed):
            return allow_historical_unattributed and all(
                proof.semantic_digest is None for proof in proofs
            )
        if not all(attributed) or any(proof.semantic_digest is None for proof in proofs):
            return False
        if len(proofs) > MAX_CLAIM_COMMAND_PROOF_BATCH_ITEMS:
            return False
        try:
            artifact_sizes = [
                len(
                    canonical_json_bytes(
                        proof.model_dump(mode="json"),
                        max_bytes=MAX_CLAIM_COMMAND_PROOF_ARTIFACT_BYTES,
                        max_nodes=canonical_node_budget_for_bytes(
                            MAX_CLAIM_COMMAND_PROOF_ARTIFACT_BYTES
                        ),
                        max_string_bytes=MAX_CLAIM_COMMAND_PROOF_ARTIFACT_BYTES,
                    )
                )
                for proof in proofs
            ]
        except (CanonicalJsonRefusal, ValueError):
            return False
        if sum(artifact_sizes) > MAX_CLAIM_COMMAND_PROOF_BATCH_BYTES:
            return False
        digests = [proof.semantic_digest for proof in proofs]
        if len(digests) != len(set(digests)):
            return False
        if (
            event.target_kind != "task"
            or event.target_id != payload.task_id
            or event.actor != payload.submitted_by
            or self._claim_replay_collision(conn, payload.claim_id)
        ):
            return False
        row = conn.execute(
            "SELECT task_id, claimed_by, status, bundle_claim_id, generation, "
            "attestation_context, created_at, lease_expires_at, released_at "
            "FROM claims WHERE id = ?",
            (payload.claim_id,),
        ).fetchone()
        if (
            row is None
            or row[0] != payload.task_id
            or row[1] != payload.submitted_by
            or row[2] != "active"
            or row[8] is not None
        ):
            return False
        if authoritative_now is not None and (
            not isinstance(authoritative_now, datetime.datetime)
            or authoritative_now.tzinfo is None
            or authoritative_now.utcoffset() is None
        ):
            return False
        try:
            generation = int(row[4])
            context = (
                ClaimAttestationContext.model_validate(json.loads(row[5]))
                if row[5] is not None
                else None
            )
            claim_created_at = datetime.datetime.fromisoformat(
                row[6].replace("Z", "+00:00")
            )
            lease_expires_at = datetime.datetime.fromisoformat(
                row[7].replace("Z", "+00:00")
            )
            event_time = event.timestamp.astimezone(datetime.UTC)
            live_now = (
                authoritative_now.astimezone(datetime.UTC)
                if authoritative_now is not None
                else None
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            return False
        if row[3] is not None and not self._bundle_proof_custody_matches(
            conn, row[3], payload, event_time, live_now,
        ):
            return False
        project = conn.execute("SELECT id FROM projects LIMIT 1").fetchone()
        task_row = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (payload.task_id,)
        ).fetchone()
        if task_row is None:
            return False
        try:
            task = self._row_to_task(task_row, conn)
            current_task_revision = task_snapshot_revision(task)
        except (CanonicalJsonRefusal, TypeError, ValueError, json.JSONDecodeError):
            return False
        current_prd = conn.execute(
            "SELECT revision FROM prds WHERE id = ?", (task.prd_id,)
        ).fetchone()
        if (
            project is None
            or current_prd is None
            or event_time >= lease_expires_at
            or (live_now is not None and live_now >= lease_expires_at)
            or (live_now is not None and event_time > live_now)
        ):
            return False
        for proof in proofs:
            attribution = proof.attribution
            if attribution is None:
                return False
            captured_at = proof.captured_at.astimezone(datetime.UTC)
            if (
                not self._hook_command_proof_material_is_valid(proof)
                or attribution.project_id != project[0]
                or attribution.claim_id != payload.claim_id
                or attribution.generation != generation
                or attribution.claimed_by != payload.submitted_by
                or attribution.task_id != payload.task_id
                or (
                    context is not None
                    and (
                        task.prd_id != context.prd_id
                        or int(current_prd[0]) != context.prd_revision
                        or attribution.task_revision != context.task_revision
                        or attribution.prd_id != context.prd_id
                        or attribution.prd_revision != context.prd_revision
                        or attribution.repository_id != context.repository_id
                        or attribution.claim_start_sha != context.claim_start_sha
                    )
                )
                or (
                    context is None
                    and (
                        attribution.task_revision != current_task_revision
                        or attribution.prd_id != task.prd_id
                        or attribution.prd_revision != int(current_prd[0])
                        or attribution.repository_id is not None
                        or attribution.claim_start_sha is not None
                    )
                )
                or claim_created_at > captured_at
                or captured_at > event_time
                or captured_at >= lease_expires_at
                or (live_now is not None and captured_at > live_now)
            ):
                return False
        return True

    @staticmethod
    def _bundle_proof_custody_matches(
        conn: sqlite3.Connection,
        bundle_claim_id: str,
        payload: EvidenceSubmittedPayload,
        event_time: datetime.datetime,
        live_now: datetime.datetime | None,
    ) -> bool:
        """Imported and hook proofs share the same coordinator custody gate."""
        parent = conn.execute(
            "SELECT bc.claimed_by, bc.status, bc.released_at, bc.lease_expires_at, "
            "bc.member_claim_ids, b.coordinator, b.status "
            "FROM bundle_claims bc JOIN execution_bundles b ON b.id = bc.bundle_id "
            "WHERE bc.id = ?", (bundle_claim_id,),
        ).fetchone()
        if parent is None:
            return False
        try:
            members = json.loads(parent[4])
            parent_expiry = datetime.datetime.fromisoformat(parent[3])
            if (
                parent[0] != payload.submitted_by or parent[1] != "active"
                or parent[2] is not None or parent[5] != payload.submitted_by
                or parent[6] != "active" or not isinstance(members, dict)
                or members.get(payload.task_id) != payload.claim_id
                or event_time >= parent_expiry
                or (live_now is not None and live_now >= parent_expiry)
            ):
                return False
        except (TypeError, ValueError, json.JSONDecodeError):
            return False
        return True

    @classmethod
    def _claim_command_proof_batch_matches_claim(
        cls,
        conn: sqlite3.Connection,
        payload: EvidenceSubmittedPayload,
        event: EventDraft | Event,
        *,
        authoritative_now: datetime.datetime | None = None,
    ) -> bool:
        """Bind an imported batch to one exact active claim generation.

        ``authoritative_now`` is supplied only by the live append check while
        the cross-process append lock is held. Replay deliberately omits it and
        remains a deterministic function of the persisted event timestamp.
        """
        imported = [
            proof for proof in payload.proofs if isinstance(proof, ClaimCommandProof)
        ]
        if not imported:
            return True
        if (
            event.target_kind != "task"
            or event.target_id != payload.task_id
            or event.actor != payload.submitted_by
            or cls._claim_replay_collision(conn, payload.claim_id)
        ):
            return False
        row = conn.execute(
            "SELECT task_id, claimed_by, status, bundle_claim_id, generation, "
            "attestation_context, created_at, lease_expires_at, released_at "
            "FROM claims WHERE id = ?",
            (payload.claim_id,),
        ).fetchone()
        if (
            row is None
            or row[0] != payload.task_id
            or row[1] != payload.submitted_by
            or row[2] != "active"
            or row[5] is None
            or row[8] is not None
        ):
            return False
        if authoritative_now is not None and (
            not isinstance(authoritative_now, datetime.datetime)
            or authoritative_now.tzinfo is None
            or authoritative_now.utcoffset() is None
        ):
            return False
        try:
            generation = int(row[4])
            context = ClaimAttestationContext.model_validate(json.loads(row[5]))
            claim_created_at = datetime.datetime.fromisoformat(
                row[6].replace("Z", "+00:00")
            )
            lease_expires_at = datetime.datetime.fromisoformat(
                row[7].replace("Z", "+00:00")
            )
            event_time = event.timestamp.astimezone(datetime.UTC)
            live_now = (
                authoritative_now.astimezone(datetime.UTC)
                if authoritative_now is not None
                else None
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            return False
        if row[3] is not None and not cls._bundle_proof_custody_matches(
            conn, row[3], payload, event_time, live_now,
        ):
            return False
        project = conn.execute("SELECT id FROM projects LIMIT 1").fetchone()
        task_binding = conn.execute(
            "SELECT prd_id, verification FROM tasks WHERE id = ?", (payload.task_id,)
        ).fetchone()
        current_prd = conn.execute(
            "SELECT revision FROM prds WHERE id = ?", (context.prd_id,)
        ).fetchone()
        if task_binding is None:
            return False
        try:
            verification = Verification.model_validate(json.loads(task_binding[1]))
        except (TypeError, ValueError, json.JSONDecodeError):
            return False
        required_commands = {
            requirement.command
            for requirement in verification.required_proofs
            if requirement.kind is ProofKind.command
            and requirement.command is not None
            and 0 in requirement.passing_exit_codes
        }
        if (
            project is None
            or task_binding[0] != context.prd_id
            or current_prd is None
            or int(current_prd[0]) != context.prd_revision
            or not required_commands
            or event_time >= lease_expires_at
            or (live_now is not None and live_now >= lease_expires_at)
            or (live_now is not None and event_time > live_now)
        ):
            return False
        for proof in imported:
            core = proof.evidence_core
            try:
                started_at = datetime.datetime.fromisoformat(
                    core.started_at.replace("Z", "+00:00")
                )
                ended_at = datetime.datetime.fromisoformat(
                    core.ended_at.replace("Z", "+00:00")
                )
            except ValueError:
                return False
            if (
                not cls._claim_command_proof_material_is_valid(
                    proof, require_configured_trust=True
                )
                or core.project_id != project[0]
                or core.claim_id != payload.claim_id
                or core.generation != generation
                or core.claimed_by != payload.submitted_by
                or core.task_id != payload.task_id
                or core.task_revision != context.task_revision
                or core.prd_id != context.prd_id
                or core.prd_revision != context.prd_revision
                or core.repository_id != context.repository_id
                or core.claim_start_sha != context.claim_start_sha
                or proof.command not in required_commands
                or claim_created_at > started_at
                or started_at > ended_at
                or ended_at > event_time
                or ended_at >= lease_expires_at
                or (live_now is not None and ended_at > live_now)
            ):
                return False
        return True

    def _check_root_set_evidence_binding(
        self,
        *,
        claim_id: str,
        stored_root_set: str | None,
        submitted: dict[str, Any] | None,
        evidence_id: str,
        commands_run: list[str],
        files_changed: list[str],
    ) -> None:
        """Keep coordinated evidence bound to the retained canonical claim.

        The live registry capability authorizes use, but it intentionally is not
        an evidence serializer.  This local check is therefore also required for
        direct backend writers and for replay: no global registry access occurs
        while SQLite validates the historical claim facts.
        """
        if stored_root_set is None:
            if submitted is not None:
                raise EventRejected(
                    "evidence.submitted: ordinary claims cannot carry root-set evidence."
                )
            return
        if submitted is None:
            raise EventRejected(
                "evidence.submitted: coordinated claims require root-set evidence."
            )
        try:
            binding = RootSetClaimBinding.model_validate(json.loads(stored_root_set))
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise EventRejected(
                "evidence.submitted: retained coordinated claim binding is invalid."
            ) from exc
        roots = submitted["roots"]
        expected = {fact.root_id: fact for fact in binding.root_facts}
        actual = {item["root_id"]: item for item in roots}
        if set(actual) != set(expected):
            raise EventRejected(
                "evidence.submitted: root-set evidence roots do not match the canonical claim."
            )
        for root_id, fact in expected.items():
            item = actual[root_id]
            if (
                item["baseline_sha"] != fact.baseline_sha
                or item["commands"] != list(fact.verification_commands)
            ):
                raise EventRejected(
                    "evidence.submitted: root-set evidence does not match frozen root facts."
                )
        expected_digest = binding.evidence_owner_manifest_digest(
            claim_id=claim_id,
            submission_id=submitted["submission_id"],
            serving_manifest_digest=submitted["serving_manifest_digest"],
            roots=roots,
        )
        if submitted["owner_manifest_digest"] != expected_digest:
            raise EventRejected(
                "evidence.submitted: root-set evidence owner digest does not match "
                "the canonical claim."
            )
        expected_commands = [command for root in roots for command in root["commands"]]
        expected_files = [
            f"{root['root_id']}/{path}" for root in roots for path in root["files"]
        ]
        if (
            evidence_id != "EVROOT-" + expected_digest[:24]
            or commands_run != expected_commands
            or files_changed != expected_files
        ):
            raise EventRejected(
                "evidence.submitted: root-set evidence summary does not match "
                "immutable per-root material."
            )

    def _check_evidence_submitted(
        self,
        conn: sqlite3.Connection,
        payload: EvidenceSubmittedPayload,
        event: EventDraft,
    ) -> None:
        """Validate the evidence payload and decide the submission outcome.

        Reproduces the old handler's pre-mutation guards on read-only state:

        - Empty ``commands_run`` / ``files_changed`` → reject (was
          TransactionAborted).
        - CL-8 double-submit (this claim already carries evidence under a
          *different* id) → ``IdempotentNoOp`` carrying the warn-log metadata, so
          the prior warn.idempotent_no_op tombstone is still emitted and nothing
          mutates.
        - Task missing → reject; task not in an eligible status and not already
          ``needs_review`` → reject (was the 0-row TransactionAborted).

        The claim auto-release branch (and its conditional warn log) is NOT a
        gate — it is a side effect of the write and stays there.
        """
        if event.target_kind != "task" or event.target_id != payload.task_id:
            raise EventRejected("evidence.submitted: event target mismatch.")
        if event.actor != payload.submitted_by:
            raise EventRejected("evidence.submitted: event actor mismatch.")
        if not self._claim_command_proof_batch_matches_claim(
            conn,
            payload,
            event,
            authoritative_now=self._clock.now(),
        ):
            raise EventRejected(
                "evidence.submitted: claim-bound command proof batch does not match "
                "the exact active claim generation or durable proof material."
            )
        if not self._hook_command_proof_batch_matches_claim(
            conn,
            payload,
            event,
            authoritative_now=self._clock.now(),
        ):
            raise EventRejected(
                "evidence.submitted: hook command proof batch does not match the "
                "exact active claim generation or durable attribution."
            )
        # At least one proof is mandatory: a non-empty `commands_run`. An empty
        # `files_changed` is legitimate for a verification-only / check step that
        # runs commands but changes no files (B32) — the older rule forced a
        # "(none)" placeholder. Honesty is preserved: a "done" with zero commands
        # is still rejected.
        if not payload.commands_run:
            raise EventRejected(
                "evidence.submitted payload requires non-empty 'commands_run'."
            )

        claim_id: str = payload.claim_id
        evidence_id: str = payload.evidence_id
        task_id: str = payload.task_id

        claim_row = conn.execute(
            "SELECT task_id, claimed_by, root_set FROM claims WHERE id = ?", (claim_id,)
        ).fetchone()
        if claim_row is None:
            raise EventRejected(
                f"evidence.submitted: claim '{claim_id}' not found."
            )
        if claim_row[0] != task_id:
            raise EventRejected(
                f"evidence.submitted: claim '{claim_id}' belongs to task "
                f"'{claim_row[0]}', not '{task_id}'."
            )
        if claim_row[1] != payload.submitted_by:
            raise EventRejected(
                "evidence.submitted: only the exact claim owner may submit evidence."
            )
        self._check_root_set_evidence_binding(
            claim_id=claim_id,
            stored_root_set=claim_row[2],
            submitted=payload.root_set_evidence,
            evidence_id=evidence_id,
            commands_run=payload.commands_run,
            files_changed=payload.files_changed,
        )
        active_bundle_child = conn.execute(
            "SELECT id FROM claims WHERE task_id = ? AND status = 'active' "
            "AND bundle_claim_id IS NOT NULL",
            (task_id,),
        ).fetchone()
        if active_bundle_child is not None and active_bundle_child[0] != claim_id:
            raise EventRejected(
                "evidence.submitted: task is owned by a bundle member claim; "
                f"expected '{active_bundle_child[0]}'."
            )
        self._reject_claim_replay_collision(conn, claim_id, "evidence.submitted")

        # CL-8 idempotency guard: a second submit under a DIFFERENT evidence_id
        # is a double-submit; the old handler emitted a warn line and returned.
        existing_row = conn.execute(
            "SELECT id FROM evidence WHERE claim_id = ?",
            (claim_id,),
        ).fetchone()
        if existing_row is not None and existing_row[0] != evidence_id:
            raise _idempotent_no_op(
                f"evidence.submitted: claim '{claim_id}' already has evidence "
                f"'{existing_row[0]}'; rejecting duplicate submission with new "
                f"evidence_id '{evidence_id}' as idempotent no-op (CL-8).",
                warn_action="evidence.submitted",
                warn_target_id=claim_id or "",
            )
        if existing_row is None:
            # First evidence for this claim. Surfaces look the active claim up
            # before they take the append lock, so a release, force-release,
            # stale reap, or lease expiry can land in between; decide it here,
            # under the lock, against the engine clock. An exact replay of an
            # already-recorded submission (same evidence id) is not re-judged.
            self._require_live_claim_for_first_evidence(conn, claim_id)

        # Task eligibility: must exist and be in an active-work status, or be
        # already at needs_review (idempotent replay — write's task UPDATE will
        # no-op harmlessly).
        row = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise EventRejected(
                f"evidence.submitted: task '{task_id}' not found."
            )
        actual_status = row[0]
        if actual_status not in (
            "claimed",
            "in_progress",
            "blocked",
            "needs_review",
        ):
            raise EventRejected(
                f"evidence.submitted: task '{task_id}' has status "
                f"'{actual_status}', which is not eligible for evidence submission "
                "(must be 'claimed', 'in_progress', or 'blocked')."
            )

    def _require_live_claim_for_first_evidence(
        self, conn: sqlite3.Connection, claim_id: str
    ) -> None:
        """Reject evidence for a claim that no longer holds its task.

        Mirrors the stale reaper's rule exactly (``lease_expires_at < now`` is
        expired; a bundle member is governed by its bundle claim's lease), so a
        submission the surfaces would have refused after reaping is refused
        even when the reap has not run or lost a race.
        """
        row = conn.execute(
            "SELECT status, lease_expires_at, bundle_claim_id FROM claims WHERE id = ?",
            (claim_id,),
        ).fetchone()
        if row is None or row[0] != ClaimStatus.active.value:
            status = "missing" if row is None else row[0]
            raise EventRejected(
                f"evidence.submitted: claim '{claim_id}' is no longer active "
                f"(status '{status}'); claim the task again before submitting evidence."
            )
        lease_text = row[1]
        if row[2] is not None:
            bundle_row = conn.execute(
                "SELECT status, lease_expires_at FROM bundle_claims WHERE id = ?",
                (row[2],),
            ).fetchone()
            if bundle_row is None or bundle_row[0] != "active":
                raise EventRejected(
                    f"evidence.submitted: claim '{claim_id}' belongs to a bundle "
                    "claim that is no longer active; claim the bundle again before "
                    "submitting evidence."
                )
            lease_text = bundle_row[1]
        try:
            lease_expires_at = datetime.datetime.fromisoformat(lease_text)
            expired = lease_expires_at < self._clock.now()
        except (TypeError, ValueError):
            raise EventRejected(
                f"evidence.submitted: claim '{claim_id}' has an unreadable lease."
            ) from None
        if expired:
            raise EventRejected(
                f"evidence.submitted: the lease on claim '{claim_id}' expired at "
                f"{lease_text}; claim the task again before submitting evidence."
            )

    def _write_evidence_submitted(
        self,
        conn: sqlite3.Connection,
        payload: EvidenceSubmittedPayload,
        event: Event,
    ) -> None:
        """Insert evidence, transition task to needs_review, auto-release claim.

        Payload fields:
            task_id (str)            — required; FK into tasks
            claim_id (str)           — required; FK into claims
            submitted_by (str)       — required; agent identifier
            evidence_id (str)        — required; PK for the evidence row
            commands_run (list[str]) — required; must be non-empty
            files_changed (list[str])— required
            output_excerpt (str | None) — optional
            pr_url (str | None)         — optional
            commit_sha (str | None)     — optional
            screenshots (list[str])     — optional, default []
            known_limitations (str | None) — optional

        ``_check_evidence_submitted`` already validated the payload, screened the
        CL-8 double-submit, and proved task eligibility. The mutations here are
        infallible:
            - INSERT OR IGNORE on evidence.id PK — idempotent on replay.
            - Task UPDATE (claimed/in_progress/blocked → needs_review) matches a
              row, or no-ops when the task was already needs_review.
            - Claim auto-release (UPDATE active → released). 0 rows means the
              claim was already released/stale; the conditional warn log records
              that — it is an audit side effect, not a rejection.
        """
        imported = any(isinstance(proof, ClaimCommandProof) for proof in payload.proofs)
        if imported and not self._claim_command_proof_batch_matches_claim(
            conn, payload, event
        ):
            raise EventRejected(
                "evidence.submitted: replay claim-bound command proof batch is invalid."
            )
        hooked = any(isinstance(proof, CommandProof) for proof in payload.proofs)
        if hooked and not self._hook_command_proof_batch_matches_claim(
            conn,
            payload,
            event,
            allow_historical_unattributed=True,
        ):
            raise EventRejected(
                "evidence.submitted: replay hook command proof batch is invalid."
            )
        task_id: str = payload.task_id
        claim_id: str = payload.claim_id
        claim_row = conn.execute(
            "SELECT task_id, claimed_by FROM claims WHERE id = ?", (claim_id,)
        ).fetchone()
        if (
            claim_row is None
            or claim_row[0] != task_id
            or claim_row[1] != payload.submitted_by
            or event.target_kind != "task"
            or event.target_id != task_id
            or self._claim_replay_collision(conn, claim_id)
        ):
            return
        submitted_by: str = payload.submitted_by
        evidence_id: str = payload.evidence_id
        commands_run: list[Any] = payload.commands_run
        files_changed: list[Any] = payload.files_changed
        timestamp: str = event.timestamp.isoformat()

        output_excerpt: str | None = payload.output_excerpt
        pr_url: str | None = payload.pr_url
        commit_sha: str | None = payload.commit_sha
        screenshots: list[Any] = payload.screenshots or []
        known_limitations: str | None = payload.known_limitations
        # SL-3 / B48: serialize the typed proofs to the JSON column. The payload
        # already validated each proof against the discriminated union, so
        # model_dump(mode="json") round-trips losslessly.
        proofs_json = json.dumps([p.model_dump(mode="json") for p in payload.proofs])

        observed_files_json = (
            json.dumps(payload.observed_files)
            if payload.observed_files is not None
            else None
        )

        # INSERT OR IGNORE: idempotent on replay — duplicate evidence.submitted
        # events (after crash mid-transaction) do not produce duplicate rows.
        conn.execute(
            """
            INSERT OR IGNORE INTO evidence
                (id, task_id, claim_id, commands_run, output_excerpt,
                 files_changed, pr_url, commit_sha, screenshots,
                 known_limitations, proofs, category, submitted_at,
                 submitted_by, observed_files)
            VALUES
                (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                evidence_id,
                task_id,
                claim_id,
                json.dumps(commands_run),
                output_excerpt,
                json.dumps(files_changed),
                pr_url,
                commit_sha,
                json.dumps(screenshots),
                known_limitations,
                proofs_json,
                payload.category or "completion",
                timestamp,
                submitted_by,
                observed_files_json,
            ),
        )

        # Atomically transition the task to needs_review.
        # WHERE status IN ('claimed', 'in_progress', 'blocked') is the
        # concurrency guard — allows submit from any active-work status.
        # ``_check_evidence_submitted`` already proved the task is in one of
        # those statuses or already at needs_review, so a 0-row result here is
        # the harmless idempotent-replay case (no raise needed).
        conn.execute(
            """
            UPDATE tasks
               SET status = 'needs_review',
                   updated_at = ?
             WHERE id = ?
               AND status IN ('claimed', 'in_progress', 'blocked')
            """,
            (timestamp, task_id),
        )

        # Auto-release the active claim.
        released = conn.execute(
            """
            UPDATE claims
               SET status = 'released',
                   released_at = ?,
                   release_reason = 'auto-released on submit'
             WHERE id = ?
               AND status = 'active'
            """,
            (timestamp, claim_id),
        )
        if released.rowcount == 1:
            conn.execute(
                "UPDATE claim_progress_attestations "
                "SET invalidated_by_event_id = ? "
                "WHERE claim_id = ? "
                "AND generation = (SELECT generation FROM claims WHERE id = ?) "
                "AND consumed_by_event_id IS NULL "
                "AND invalidated_by_event_id IS NULL",
                (event.id, claim_id, claim_id),
            )

        if released.rowcount == 0:
            # Claim already released or stale — idempotent; log warning to audit.jsonl
            # only during normal (non-replay) execution. During replay/catch-up the
            # audit line was already written on the first run; re-writing it would
            # cause unbounded audit.jsonl growth contradicting the "no logging during
            # replay" contract.
            if not self._replaying:
                row = conn.execute(
                    "SELECT status FROM claims WHERE id = ?", (claim_id,)
                ).fetchone()
                current_status = row[0] if row else "not found"
                self._write_warn_to_audit(
                    action="evidence.submitted",
                    target_id=claim_id or "",
                    reason=(
                        f"evidence.submitted: claim '{claim_id}' auto-release skipped; "
                        f"current status is '{current_status}'."
                    ),
                )

    def _check_task_applied(
        self,
        conn: sqlite3.Connection,
        payload: TaskAppliedPayload,
        event: EventDraft,
    ) -> None:
        """Validate the decision and the task's eligibility for it.

        Reproduces the old handler's pre-mutation guards on read-only state:

        - ``decision`` must be 'accepted' or 'rejected' → reject.
        - Task must exist → reject.
        - Task status must be ``needs_review`` (fresh apply) or, for replay
          idempotency, already in the decision's terminal set
          (accepted/done for accept, rejected/drafted for reject) → otherwise
          reject as status-drift.

        The accepted → done / rejected → drafted auto-promotion (and its
        defensive 0-row invariant) is a write-phase concern, left in
        ``_write_task_applied``.
        """
        decision: str = payload.decision
        task_id: str = payload.task_id

        if not self._task_review_binding_matches(conn, payload):
            raise EventRejected("stale_review: task or evidence changed since preview")

        if payload.invalidation is not None:
            self._check_acceptance_invalidation(conn, payload, event)

        if payload.schema_version != 1:
            raise EventRejected("task.applied: live event requires schema_version 1")
        if decision not in ("accepted", "rejected"):
            raise EventRejected(
                f"task.applied: 'decision' must be 'accepted' or 'rejected', "
                f"got {decision!r}."
            )
        if decision == "accepted":
            bundle_blocker = self._bundle_member_acceptance_blocker(
                conn, task_id, guard_version=payload.bundle_review_guard_version,
            )
            if bundle_blocker is not None:
                raise EventRejected(bundle_blocker)
            attempt_row = self._latest_evidence_row(conn, task_id)
            if attempt_row is None:
                raise EventRejected(
                    "task.applied: acceptance requires a persisted review attempt"
                )
            current_attempt_id = self._row_to_evidence(attempt_row).id
            if payload.review_attempt_id != current_attempt_id:
                raise EventRejected(
                    "task.applied: accepted review attempt does not match persisted state"
                )
        if decision == "rejected":
            if payload.rejection is None:
                raise EventRejected(
                    "task.applied: live rejection requires engine-derived provenance"
                )
            if event.actor != payload.reviewer:
                raise EventRejected("task.applied: event actor must equal reviewer")
            expected = self._derive_task_rejection_provenance(
                conn,
                task_id,
                reason_code=payload.rejection.reason_code,
                quality_findings=list(payload.rejection.quality_findings),
            )
            if payload.rejection != expected:
                raise EventRejected(
                    "task.applied: rejection provenance does not match persisted state"
                )

        row = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise EventRejected(f"task.applied: task '{task_id}' not found.")
        actual_status = row[0]
        if actual_status == "needs_review" or (
            payload.invalidation is not None and actual_status == "done"
        ):
            return  # fresh apply or fully checked invalidation — proceed.
        if decision == "rejected" and payload.rejection is not None:
            # Replay bypasses ``_check`` and is handled idempotently by the
            # writer. A second live event would classify the same persisted
            # review attempt again under a caller-selected reason code.
            raise EventRejected(
                f"task.applied: status-drift for task '{task_id}'. "
                f"Expected 'needs_review', got '{actual_status}'. "
                "The rejection attempt has already been applied."
            )
        acceptable = (
            ("accepted", "done")
            if decision == "accepted"
            else ("rejected", "drafted")
        )
        if actual_status not in acceptable:
            raise EventRejected(
                f"task.applied: status-drift for task '{task_id}'. "
                f"Expected 'needs_review', got '{actual_status}'. "
                "The task may have been reviewed by a concurrent operation."
            )

    def bundle_member_acceptance_blocker(self, task_id: str) -> str | None:
        """Explain a bundled attempt's review gate without accepting any work."""
        return self._bundle_member_acceptance_blocker(self._require_conn(), task_id)

    def _bundle_member_acceptance_blocker(
        self, conn: sqlite3.Connection, task_id: str, *, guard_version: int | None = 1,
    ) -> str | None:
        attempt_row = self._latest_evidence_row(conn, task_id)
        if attempt_row is None:
            return None  # The ordinary acceptance-evidence guard owns this case.
        attempt = self._row_to_evidence(attempt_row)
        member_claim = conn.execute(
            "SELECT bundle_claim_id FROM claims WHERE id = ? AND task_id = ?",
            (attempt.claim_id, task_id),
        ).fetchone()
        if member_claim is None or member_claim[0] is None:
            return None  # A standalone attempt is not governed by an old bundle.
        bundle_claim = conn.execute(
            "SELECT bundle_id, member_claim_ids, expected_scope_digest "
            "FROM bundle_claims WHERE id = ?",
            (member_claim[0],),
        ).fetchone()
        reason = (
            "bundle_review_required: finalize the current bundle review before member acceptance."
        )
        if bundle_claim is None:
            return reason
        if bundle_claim[2] is None:
            return None  # Preserve legacy sequential bundle progress and replay.
        if guard_version != 1:
            return "bundle_review_required: new member acceptance requires review guard version 1."
        member_claim_ids = json.loads(bundle_claim[1])
        if member_claim_ids.get(task_id) != attempt.claim_id:
            return reason
        bundle_row = conn.execute(
            "SELECT status, creation_event_id, review_disposition_event_id "
            "FROM execution_bundles WHERE id = ?", (bundle_claim[0],),
        ).fetchone()
        if (
            bundle_row is None
            or bundle_row[0] not in {"reviewed_unintegrated", "integrated", "merged", "completed"}
            or bundle_row[2] is None
            or not self._bundle_review_round_passes(conn, bundle_claim[0], bundle_row[1])
        ):
            return reason
        return None

    def _legacy_claimed_apply_evidence(
        self,
        conn: sqlite3.Connection,
        payload: TaskAppliedPayload,
    ) -> tuple[EvidenceSubmittedPayload, str, str] | None:
        """Return the one recoverable legacy evidence submission, if any.

        Early logs could record a valid-looking ``evidence.submitted`` fact
        under a submitter different from the active claim owner.  The current
        writer correctly refuses that fact, so a following unversioned,
        unbound apply replays against ``claimed`` rather than ``needs_review``.
        Replay alone may recover this precise historical shape: the exact
        active, non-collided claim must be named by exactly one earlier raw
        evidence event for the same task, and that event must carry the known
        submitter/owner mismatch.  All live and versioned transitions retain
        the regular state-machine and proof guards.
        """
        if (
            not self._replaying
            or payload.schema_version is not None
            or "schema_version" in payload.model_fields_set
            or payload.review_attempt_id is not None
            or "review_attempt_id" in payload.model_fields_set
            or payload.rejection is not None
            or "rejection" in payload.model_fields_set
        ):
            return None
        task_row = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (payload.task_id,)
        ).fetchone()
        if task_row is None or task_row[0] != "claimed":
            return None
        claim_rows = conn.execute(
            """
            SELECT id, claimed_by
              FROM claims
             WHERE task_id = ?
               AND status = 'active'
               AND bundle_claim_id IS NULL
            """,
            (payload.task_id,),
        ).fetchall()
        if len(claim_rows) != 1:
            return None
        claim_id, claimed_by = claim_rows[0]
        if self._claim_replay_collision(conn, claim_id):
            return None
        evidence_rows = conn.execute(
            """
            SELECT id, timestamp, actor, payload_json
              FROM events
             WHERE action = 'evidence.submitted'
               AND target_kind = 'task'
               AND target_id = ?
               AND json_extract(payload_json, '$.task_id') = ?
               AND json_extract(payload_json, '$.claim_id') = ?
             ORDER BY rowid
            """,
            (payload.task_id, payload.task_id, claim_id),
        ).fetchall()
        if len(evidence_rows) != 1:
            return None
        evidence_event_id, evidence_timestamp, evidence_actor, raw_payload = evidence_rows[0]
        try:
            evidence = EvidenceSubmittedPayload.model_validate(json.loads(raw_payload))
        except Exception:  # noqa: BLE001 - malformed historical facts are not recoverable.
            return None
        if (
            evidence.task_id != payload.task_id
            or evidence.claim_id != claim_id
            or evidence_actor != evidence.submitted_by
            or evidence.submitted_by == claimed_by
        ):
            return None
        return evidence, evidence_event_id, evidence_timestamp

    @staticmethod
    def _restore_legacy_evidence_submission(
        conn: sqlite3.Connection,
        evidence: EvidenceSubmittedPayload,
        *,
        evidence_event_id: str,
        evidence_timestamp: str,
    ) -> None:
        """Restore the missing projection of one verified legacy evidence fact."""
        proofs_json = json.dumps([proof.model_dump(mode="json") for proof in evidence.proofs])
        observed_files_json = (
            json.dumps(evidence.observed_files)
            if evidence.observed_files is not None
            else None
        )
        conn.execute(
            """
            INSERT INTO evidence
                (id, task_id, claim_id, commands_run, output_excerpt,
                 files_changed, pr_url, commit_sha, screenshots,
                 known_limitations, proofs, category, submitted_at,
                 submitted_by, observed_files)
            VALUES
                (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                evidence.evidence_id,
                evidence.task_id,
                evidence.claim_id,
                json.dumps(evidence.commands_run),
                evidence.output_excerpt,
                json.dumps(evidence.files_changed),
                evidence.pr_url,
                evidence.commit_sha,
                json.dumps(evidence.screenshots or []),
                evidence.known_limitations,
                proofs_json,
                evidence.category or "completion",
                evidence_timestamp,
                evidence.submitted_by,
                observed_files_json,
            ),
        )
        transitioned = conn.execute(
            """
            UPDATE tasks
               SET status = 'needs_review', updated_at = ?
             WHERE id = ? AND status = 'claimed'
            """,
            (evidence_timestamp, evidence.task_id),
        )
        released = conn.execute(
            """
            UPDATE claims
               SET status = 'released',
                   released_at = ?,
                   release_reason = 'auto-released on submit'
             WHERE id = ? AND task_id = ? AND status = 'active'
            """,
            (evidence_timestamp, evidence.claim_id, evidence.task_id),
        )
        if transitioned.rowcount != 1 or released.rowcount != 1:
            raise TransactionAborted(
                "task.applied: legacy evidence projection state changed during replay"
            )
        conn.execute(
            """
            UPDATE claim_progress_attestations
               SET invalidated_by_event_id = ?
             WHERE claim_id = ?
               AND generation = (SELECT generation FROM claims WHERE id = ?)
               AND consumed_by_event_id IS NULL
               AND invalidated_by_event_id IS NULL
            """,
            (evidence_event_id, evidence.claim_id, evidence.claim_id),
        )

    def _task_review_binding_matches(
        self, conn: sqlite3.Connection, payload: TaskAppliedPayload,
    ) -> bool:
        """Bind preview decisions during both live append and ordered replay."""
        if payload.expected_evidence_id is None:
            return True
        attempt = self._latest_evidence_row(conn, payload.task_id)
        task_row = conn.execute(
            "SELECT updated_at, status FROM tasks WHERE id = ?", (payload.task_id,),
        ).fetchone()
        return bool(
            attempt is not None and task_row is not None
            and task_row[1] == "needs_review"
            and self._row_to_evidence(attempt).id == payload.expected_evidence_id
            and datetime.datetime.fromisoformat(task_row[0]) == payload.expected_task_updated_at
        )

    def _write_task_applied(
        self,
        conn: sqlite3.Connection,
        payload: TaskAppliedPayload,
        event: Event,
    ) -> None:
        """Gate needs_review → accepted → done (or rejected) and record a Review.

        Payload fields:
            task_id (str)              — required
            reviewer (str)             — required
            decision (str)             — required; 'accepted' or 'rejected'
            notes (str | None)         — optional

        Transition logic:
            - decision='accepted': UPDATE tasks SET status='accepted' WHERE
              status='needs_review', then immediately UPDATE tasks SET
              status='done'. These two mutations are committed in the same
              transaction (accepted → done is automatic; they are never split).
            - decision='rejected': UPDATE tasks SET status='rejected' WHERE
              status='needs_review'.

        Review row:
            INSERT OR REPLACE INTO reviews with id=f"RV-{event_id}" for
            replay safety. target_kind='task', target_id=task_id.

        ``_check_task_applied`` already validated the decision and proved the
        task is at needs_review (or in the idempotent-replay terminal set). The
        WHERE-status guards and 0-row branches remain as a defensive belt that
        handles the idempotent-replay no-op without raising; the only surviving
        raise is the accepted → done auto-promote invariant, which signals a
        genuine unexpected concurrent mutation (infra-class, not a validation
        rejection).
        """
        if conn.execute(
            "SELECT 1 FROM tasks WHERE id = ? AND status = 'closed'", (payload.task_id,),
        ).fetchone():
            # Legacy CLI decisions do not carry preview versions. A closure
            # ordered first still owns the disposition; the later review fact
            # remains auditable without reopening the task or aborting replay.
            return
        if not self._task_review_binding_matches(conn, payload):
            # A divergent earlier fact changed the preview's bound inputs.
            # Retain the event for audit but do not manufacture acceptance or
            # a Review row for an obsolete decision.
            return
        if (
            payload.decision == "accepted"
            and self._bundle_member_acceptance_blocker(
                conn, payload.task_id, guard_version=payload.bundle_review_guard_version,
            ) is not None
        ):
            # Retain a premature acceptance fact for audit without allowing it
            # to bypass the same disposition-bound quorum required live.
            return
        task_id: str = payload.task_id
        reviewer: str = payload.reviewer
        decision: str = payload.decision
        notes: str | None = payload.notes
        rejection = payload.rejection
        event_id: str = event.id
        timestamp: str = event.timestamp.isoformat()
        review_attempt_id = (
            rejection.review_attempt_id
            if rejection is not None
            else payload.review_attempt_id
        )

        if payload.schema_version is None:
            if "schema_version" in payload.model_fields_set:
                raise TransactionAborted(
                    "task.applied: explicit-null schema_version is invalid"
                )
            if (
                "review_attempt_id" in payload.model_fields_set
                or "rejection" in payload.model_fields_set
            ):
                raise TransactionAborted(
                    "task.applied: unversioned review provenance is invalid"
                )

        if payload.invalidation is not None:
            try:
                self._check_acceptance_invalidation(conn, payload, event)
            except IdempotentNoOp:
                return
            except EventRejected as exc:
                raise TransactionAborted(str(exc)) from exc

        legacy_evidence = self._legacy_claimed_apply_evidence(conn, payload)
        if legacy_evidence is not None:
            self._restore_legacy_evidence_submission(
                conn,
                legacy_evidence[0],
                evidence_event_id=legacy_evidence[1],
                evidence_timestamp=legacy_evidence[2],
            )

        if decision == "accepted":
            if review_attempt_id is not None:
                # Replay/catch-up bypasses ``_check_task_applied``. New-format
                # accepted events must still bind the causally latest evidence
                # attempt; only historical events that omitted the field stay
                # intentionally unbound.
                attempt_row = self._latest_evidence_row(conn, task_id)
                current_attempt_id = (
                    self._row_to_evidence(attempt_row).id
                    if attempt_row is not None
                    else None
                )
                if review_attempt_id != current_attempt_id:
                    raise TransactionAborted(
                        "task.applied: accepted review attempt replay mismatch"
                    )
            # Both current events and reconstructed legacy evidence transition
            # from needs_review.  The compatibility helper above restores the
            # missing evidence projection before this unchanged apply branch.
            conn.execute(
                """
                UPDATE tasks
                   SET status = 'accepted',
                       updated_at = ?
                 WHERE id = ?
                   AND status = ?
                """,
                (timestamp, task_id, "needs_review"),
            )
            if conn.execute("SELECT changes()").fetchone()[0] == 0:
                row = conn.execute(
                    "SELECT status FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                if row is None:
                    raise TransactionAborted(
                        f"task.applied: task '{task_id}' not found."
                    )
                actual_status = row[0]
                # Idempotent replay: already accepted or done.
                if actual_status not in ("accepted", "done"):
                    raise TransactionAborted(
                        f"task.applied: status-drift for task '{task_id}'. "
                        f"Expected 'needs_review', got '{actual_status}'. "
                        "The task may have been reviewed by a concurrent operation."
                    )
            else:
                # Immediately promote accepted → done in the same transaction.
                conn.execute(
                    """
                    UPDATE tasks
                       SET status = 'done',
                           updated_at = ?
                     WHERE id = ?
                       AND status = 'accepted'
                    """,
                    (timestamp, task_id),
                )
                # accepted → done is an automatic follow-up; 0 rows here would
                # be a logic error (we just set it to 'accepted' above), so we
                # do raise — it signals an unexpected concurrent mutation.
                if conn.execute("SELECT changes()").fetchone()[0] == 0:
                    raise TransactionAborted(
                        f"task.applied: failed to auto-promote task '{task_id}' "
                        "from 'accepted' to 'done'. Unexpected concurrent mutation."
                    )

        else:  # decision == "rejected"
            if rejection is not None:
                # Replay/catch-up skips ``_check_task_applied``. Recompute from
                # the state established by all prior events so a modified new-
                # format event cannot reclassify its attempt during replay.
                expected = self._derive_task_rejection_provenance(
                    conn,
                    task_id,
                    reason_code=rejection.reason_code,
                    quality_findings=list(rejection.quality_findings),
                )
                if rejection != expected or event.actor != reviewer:
                    raise TransactionAborted(
                        "task.applied: rejection provenance replay mismatch"
                    )
            # Per spec: needs_review → rejected → drafted (automatic; same txn).
            # The 'rejected' state is a brief audit marker; the task immediately
            # transitions to 'drafted' so it can be re-reviewed and re-promoted.
            # Critic-1 + Critic-2 both flagged that the original code left the
            # task permanently at 'rejected' with no path back, contradicting
            # docs/specs/2026-05-24-anvil-v0.md and skills/finish/SKILL.md.
            conn.execute(
                """
                UPDATE tasks
                   SET status = 'rejected',
                       updated_at = ?
                 WHERE id = ?
                   AND status = ?
                """,
                (
                    timestamp, task_id,
                    "done" if payload.invalidation is not None else "needs_review",
                ),
            )
            if conn.execute("SELECT changes()").fetchone()[0] == 0:
                row = conn.execute(
                    "SELECT status FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                if row is None:
                    raise TransactionAborted(
                        f"task.applied: task '{task_id}' not found."
                    )
                actual_status = row[0]
                # Idempotent replay: either we already rejected (transient
                # marker before drafted) or already drafted (final state).
                if actual_status not in ("rejected", "drafted"):
                    raise TransactionAborted(
                        f"task.applied: status-drift for task '{task_id}'. "
                        f"Expected 'needs_review', got '{actual_status}'. "
                        "The task may have been reviewed by a concurrent operation."
                    )
            else:
                # Initial run (not replay): auto-promote rejected → drafted
                # in the same transaction. The audit log carries 'rejected'
                # as the recorded decision; the task lifecycle continues
                # at 'drafted' so it can be re-reviewed.
                conn.execute(
                    """
                    UPDATE tasks
                       SET status = 'drafted',
                           updated_at = ?
                     WHERE id = ?
                       AND status = 'rejected'
                    """,
                    (timestamp, task_id),
                )

        # Insert the Review row — INSERT OR REPLACE for replay safety.
        review_id = f"RV-{event_id}"
        rejection_category = (
            rejection.category.value if rejection is not None else (
                RejectionCategory.quality.value if decision == "rejected" else None
            )
        )
        rejection_reason_code = (
            rejection.reason_code.value if rejection is not None else (
                RejectionReasonCode.unspecified_quality.value
                if decision == "rejected"
                else None
            )
        )
        counts_toward_accept_rate = (
            rejection.counts_toward_accept_rate if rejection is not None else True
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO reviews
                (id, target_kind, target_id, reviewed_by, decision, notes,
                 rejection_category, rejection_reason_code, claim_id,
                 review_attempt_id, supporting_evidence_digest,
                 quality_findings, matched_process_predicate,
                 counts_toward_accept_rate, created_at)
            VALUES
                (?, 'task', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                review_id,
                task_id,
                reviewer,
                decision,
                notes,
                rejection_category,
                rejection_reason_code,
                rejection.claim_id if rejection is not None else None,
                review_attempt_id,
                (
                    rejection.supporting_evidence_digest
                    if rejection is not None
                    else None
                ),
                json.dumps(
                    [finding.model_dump(mode="json") for finding in rejection.quality_findings]
                    if rejection is not None
                    else [],
                    separators=(",", ":"),
                ),
                (
                    rejection.matched_process_predicate.value
                    if rejection is not None
                    and rejection.matched_process_predicate is not None
                    else None
                ),
                int(counts_toward_accept_rate),
                timestamp,
            ),
        )

    # ------------------------------------------------------------------
    # Phase 8 handlers — sync_mappings (external-system mirror)
    # ------------------------------------------------------------------

    def _check_sync_mapping_upserted(
        self,
        conn: sqlite3.Connection,
        payload: SyncMappingUpsertedPayload,
        event: EventDraft,
    ) -> None:
        """Validate the SyncMapping (enum / UTC checks) before the upsert.

        Was a validation guard inside the old handler (``raise
        TransactionAborted`` on an invalid SyncMapping); now rejects up front.

        Note on ``entity_kind='prd'`` (milestone) mappings: the model + validator
        accept a prd-kind shape (``task_id=None``), but the ``sync_mappings`` DDL
        still declares ``task_id TEXT NOT NULL`` (T026 is the data-only phase; the
        column is relaxed in the milestone phase). Persisting a prd-kind row would
        therefore abort the write transaction with an opaque NOT NULL
        ``IntegrityError`` inside the lock — exactly the deferred-failure mode this
        gate exists to prevent. So reject prd-kind events here, at the call site,
        rather than mid-write/mid-replay.
        """
        _ = (conn, event)
        try:
            SyncMapping.model_validate(payload.model_dump())
        except Exception as exc:
            raise EventRejected(
                f"sync_mapping.upserted: invalid SyncMapping payload: {exc}"
            ) from exc
        if payload.entity_kind == "prd":
            raise EventRejected(
                "sync_mapping.upserted: entity_kind='prd' (milestone) mappings "
                "are not yet persistable — sync_mappings.task_id is still "
                "NOT NULL (deferred to the milestone phase)"
            )

    def _write_sync_mapping_upserted(
        self,
        conn: sqlite3.Connection,
        payload: SyncMappingUpsertedPayload,
        event: Event,
    ) -> None:
        """Insert a sync_mappings row, or UPDATE on (task_id, external_system) conflict.

        The composite primary key is (task_id, external_system), so a task that
        is mirrored into two external systems gets two rows — the upsert keys
        on the full PK, not on task_id alone. This is intentional: a task can
        legitimately have a github_issues mapping AND, in the future, a
        linear mapping, both kept in sync.

        ``_check_sync_mapping_upserted`` already validated the payload; the
        ``model_validate`` here is an infallible rebuild that yields the
        canonical serialized form.
        """
        mapping = SyncMapping.model_validate(payload.model_dump())

        # Use the validated model's serialized form so enum values become the
        # canonical string. last_synced_at is already an ISO string from the
        # payload model.
        data = mapping.model_dump(mode="json")
        _ = event  # event-level timestamp not used; mapping carries last_synced_at
        # provider_metadata is opaque dict — serialise to JSON for the
        # provider_metadata_json TEXT column.
        provider_metadata_json = json.dumps(data.get("provider_metadata") or {})
        # prd_id / entity_kind are exclude=True on SyncMapping, so they are NOT
        # in ``data`` — read the persisted partition straight off the payload
        # (which defaults to prd_id='default' / entity_kind='task' for a
        # pre-change event, matching the v6->v7 migration backfill).
        conn.execute(
            """
            INSERT INTO sync_mappings
                (task_id, external_system, external_id, external_url,
                 last_synced_at, sync_state, conflict_resolution_strategy,
                 provider_metadata_json, prd_id, entity_kind)
            VALUES
                (:task_id, :external_system, :external_id, :external_url,
                 :last_synced_at, :sync_state, :conflict_resolution_strategy,
                 :provider_metadata_json, :prd_id, :entity_kind)
            ON CONFLICT(task_id, external_system) DO UPDATE SET
                external_id                  = excluded.external_id,
                external_url                 = excluded.external_url,
                last_synced_at               = excluded.last_synced_at,
                sync_state                   = excluded.sync_state,
                conflict_resolution_strategy = excluded.conflict_resolution_strategy,
                provider_metadata_json       = excluded.provider_metadata_json,
                prd_id                       = excluded.prd_id,
                entity_kind                  = excluded.entity_kind
            """,
            {
                "task_id": data["task_id"],
                "external_system": data["external_system"],
                "external_id": data["external_id"],
                "external_url": data.get("external_url"),
                "last_synced_at": data["last_synced_at"],
                "sync_state": data["sync_state"],
                "conflict_resolution_strategy": data["conflict_resolution_strategy"],
                "provider_metadata_json": provider_metadata_json,
                "prd_id": payload.prd_id,
                "entity_kind": payload.entity_kind,
            },
        )

    def _check_sync_mapping_deleted(
        self,
        conn: sqlite3.Connection,
        payload: SyncMappingDeletedPayload,
        event: EventDraft,
    ) -> None:
        """No validation gate — sync_mapping.deleted is an idempotent delete."""
        _ = (conn, payload, event)

    def _write_sync_mapping_deleted(
        self,
        conn: sqlite3.Connection,
        payload: SyncMappingDeletedPayload,
        event: Event,
    ) -> None:
        """Delete sync_mappings row(s) for ``task_id``.

        If ``external_system`` is provided the delete is scoped to that single
        row (composite-key delete). If absent, every mapping for the task is
        removed — supports the "untrack everything" case.

        Idempotent: a delete against an already-absent row is a silent no-op.
        Audit visibility comes from the event row itself, recorded by the
        caller in the events table.
        """
        _ = event  # event-level timestamp not used; delete carries no audit field
        if payload.external_system is None:
            conn.execute(
                "DELETE FROM sync_mappings WHERE task_id = ?",
                (payload.task_id,),
            )
        else:
            conn.execute(
                "DELETE FROM sync_mappings WHERE task_id = ? AND external_system = ?",
                (payload.task_id, payload.external_system),
            )

    # ------------------------------------------------------------------
    # Internal helpers — task row insertion (shared by task.created and
    # task.expanded)
    # ------------------------------------------------------------------

    @staticmethod
    def _task_upsert_preserves_closure(conn: sqlite3.Connection, task: Task) -> bool:
        """Task upserts may copy, but never create or alter, audited closure."""
        if task.closure is None:
            return task.status.value != "closed"
        existing = conn.execute(
            "SELECT status, closure FROM tasks WHERE id = ?", (task.id,),
        ).fetchone()
        return bool(
            existing is not None and existing[0] == "closed" and existing[1] is not None
            and json.loads(existing[1]) == task.closure.model_dump(mode="json")
        )

    def _insert_task_row(self, conn: sqlite3.Connection, task: Task) -> None:
        """Insert or upsert a Task row in the tasks table.

        Uses INSERT ... ON CONFLICT DO UPDATE (not INSERT OR REPLACE) for the
        same reason as feature.created: INSERT OR REPLACE is DELETE + INSERT,
        which trips ON DELETE RESTRICT on claims.task_id and evidence.task_id
        if anything has been claimed against this task. The upsert pattern
        preserves the row identity, so foreign keys remain valid even when
        `plan` is re-run after work has begun.
        """
        if not self._task_upsert_preserves_closure(conn, task):
            raise TransactionAborted("task upsert cannot create or alter an audited closure")
        data = task.model_dump(mode="json")
        # prd_id is Field(exclude=True) — read it as the in-memory attribute and
        # write the column explicitly (pre-v7 replay carries 'default').
        prd_id = task.prd_id
        # Denormalization invariant: a task lives in its owning feature's PRD
        # partition. Assert Task.prd_id == owning Feature.prd_id at write time so
        # a cross-partition mismatch fails fast here rather than silently
        # producing an orphaned partition. The owning feature row exists by the
        # time a task is written (feature.created precedes task.created in both
        # the live path and replay ordering); if it is somehow absent we skip the
        # check rather than invent a constraint.
        feat_row = conn.execute(
            "SELECT prd_id FROM features WHERE id = ?", (task.feature_id,)
        ).fetchone()
        if feat_row is not None and feat_row[0] != prd_id:
            raise TransactionAborted(
                f"task {task.id!r} prd_id={prd_id!r} does not match owning "
                f"feature {task.feature_id!r} prd_id={feat_row[0]!r}"
            )
        conn.execute(
            """
            INSERT INTO tasks
                (id, prd_id, feature_id, title, description, status, priority,
                 task_type, dependencies, conflict_groups, scores,
                 acceptance_criteria, implementation_notes, verification,
                 likely_files, claims, parent_task_id, created_at, updated_at)
            VALUES
                (:id, :prd_id, :feature_id, :title, :description, :status, :priority,
                 :task_type, :dependencies, :conflict_groups, :scores,
                 :acceptance_criteria, :implementation_notes, :verification,
                 :likely_files, :claims, :parent_task_id, :created_at, :updated_at)
            ON CONFLICT(id) DO UPDATE SET
                prd_id               = excluded.prd_id,
                feature_id           = excluded.feature_id,
                title                = excluded.title,
                description          = excluded.description,
                -- status is intentionally OMITTED from the upsert. Status
                -- transitions go exclusively through task.status_changed
                -- events. If task.created carried status=proposed and we
                -- overwrote it on re-plan, a re-plan after Phase 4 claims
                -- would silently reset claimed/in_progress tasks back to
                -- proposed, stripping the claim. Greptile flagged this on
                -- PR #38; the fix is to let status be managed by its
                -- dedicated transition handler only.
                -- revision is likewise omitted so new rows default to 1 and
                -- re-plan upserts preserve existing task.revised versions.
                priority             = excluded.priority,
                task_type            = excluded.task_type,
                dependencies         = excluded.dependencies,
                conflict_groups      = excluded.conflict_groups,
                scores               = excluded.scores,
                acceptance_criteria  = excluded.acceptance_criteria,
                implementation_notes = excluded.implementation_notes,
                verification         = excluded.verification,
                likely_files         = excluded.likely_files,
                claims               = excluded.claims,
                parent_task_id       = excluded.parent_task_id,
                updated_at           = excluded.updated_at
            """,
            {
                "id": data["id"],
                "prd_id": prd_id,
                "feature_id": data["feature_id"],
                "title": data["title"],
                "description": data["description"],
                "status": data["status"],
                "priority": data["priority"],
                "task_type": data["task_type"],
                "dependencies": json.dumps(data["dependencies"]),
                "conflict_groups": json.dumps(data["conflict_groups"]),
                "scores": json.dumps(data["scores"]),
                "acceptance_criteria": json.dumps(data["acceptance_criteria"]),
                "implementation_notes": json.dumps(data["implementation_notes"]),
                "verification": json.dumps(data["verification"]),
                "likely_files": json.dumps(data["likely_files"]),
                "claims": json.dumps(data.get("claims") or []),
                "parent_task_id": data["parent_task_id"],
                "created_at": data["created_at"],
                "updated_at": data["updated_at"],
            },
        )

    def _insert_event_row(
        self,
        conn: sqlite3.Connection,
        event: Event,
        *,
        seq: int | None = None,
    ) -> None:
        """Insert the event into the events mirror table.

        ``seq`` is the replay-assigned display order — DERIVED state for git
        mode (where hash ids carry no order), never written back to the log.
        Local mode passes None and the column stays NULL because the
        monotonic id IS the order there.
        """
        data = event.model_dump(mode="json")
        conn.execute(
            """
            INSERT OR IGNORE INTO events
                (id, timestamp, actor, action, target_kind, target_id, payload_json, seq)
            VALUES
                (:id, :timestamp, :actor, :action, :target_kind, :target_id,
                 :payload_json, :seq)
            """,
            {
                "id": data["id"],
                "timestamp": data["timestamp"],
                "actor": data["actor"],
                "action": data["action"],
                "target_kind": data["target_kind"],
                "target_id": data["target_id"],
                "payload_json": json.dumps(data["payload_json"]),
                "seq": seq,
            },
        )
        if self._events_storage == "git":
            fingerprint = self._git_event_fingerprint(event)
            conn.execute(
                "INSERT OR IGNORE INTO git_event_material "
                "(event_id, fingerprint) VALUES (?, ?)",
                (event.id, fingerprint),
            )
            row = conn.execute(
                "SELECT fingerprint FROM git_event_material WHERE event_id = ?",
                (event.id,),
            ).fetchone()
            if row is None or row[0] != fingerprint:
                raise TransactionAborted(
                    f"event projection: conflicting material for Git event {event.id!r}"
                )

    # ------------------------------------------------------------------
    # Internal helpers — error handling
    # ------------------------------------------------------------------

    def _safe_rollback(self, conn: sqlite3.Connection) -> None:
        """Attempt a ROLLBACK; ignore errors (connection may already be closed)."""
        try:
            conn.execute("ROLLBACK")
        except Exception:  # noqa: BLE001
            pass

    def _write_warn_to_audit(
        self,
        action: str,
        target_id: str,
        reason: str,
    ) -> None:
        """Write an idempotent-no-op warning to audit.jsonl.

        Used by ``_write_*`` methods that have post-mutation audit side-effects
        (e.g. ``_write_evidence_submitted``'s conditional claim auto-release warn).
        Unlike ``_append_audit_line`` this does not require an ``EventDraft``
        object — the action + target_id are sufficient.

        Writes to ``audit.jsonl`` (sibling of ``events.jsonl``); never to
        ``events.jsonl``.
        """
        audit_path = self._audit_path()
        now = self._clock.now().isoformat()
        record = {
            "ts": now,
            "kind": "idempotent_no_op",
            "action": action,
            "target_id": target_id,
            "reason": reason,
        }
        try:
            with open(audit_path, "a", encoding="utf-8", opener=_state_log_opener) as fh:
                fh.write(json.dumps(record) + "\n")
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Internal helpers — row → model conversion
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_dict(
        row: sqlite3.Row | tuple[Any, ...],
        conn: sqlite3.Connection,
    ) -> dict[str, Any]:
        """Convert a sqlite3 row (with description) to a plain dict."""
        # sqlite3.Row supports keys() if the connection has row_factory set.
        # We use description-based conversion to avoid requiring row_factory.
        if isinstance(row, sqlite3.Row):
            return dict(row)
        # Fallback: use the cursor description from a previous query.
        # This path should not be reached if callers use fetchone()/fetchall()
        # on a cursor configured with row_factory.
        raise RuntimeError(  # pragma: no cover
            "Unexpected row type; configure row_factory on the connection."
        )

    def _row_to_task(
        self,
        row: Any,
        conn: sqlite3.Connection,  # noqa: ARG002 — reserved for future join queries
    ) -> Task:
        """Deserialise a tasks row into a Task model instance."""
        d = dict(row)
        # JSON columns need parsing back.
        for col in (
            "dependencies",
            "conflict_groups",
            "acceptance_criteria",
            "implementation_notes",
            "likely_files",
            "claims",
        ):
            if isinstance(d.get(col), str):
                d[col] = json.loads(d[col])
        # Pre-v9 rows read through an un-migrated SELECT have no claims key;
        # NULL (pre-backfill) means "no claims". Drop so the default applies.
        if d.get("claims") is None:
            d.pop("claims", None)
        if d.get("revision") is None:
            d.pop("revision", None)
        for col in ("scores", "verification", "closure"):
            if isinstance(d.get(col), str):
                d[col] = json.loads(d[col])
        return Task.model_validate(d)

    @staticmethod
    def _row_to_bundle(row: Any, conn: sqlite3.Connection) -> ExecutionBundle:
        """Deserialise a bundle row plus normalized, position-ordered members."""
        d = dict(row)
        member_rows = conn.execute(
            "SELECT task_id FROM execution_bundle_members "
            "WHERE bundle_id = ? ORDER BY position",
            (d["id"],),
        ).fetchall()
        d["task_ids"] = [member[0] for member in member_rows]
        for column in (
            "review_policy",
            "throughput_budget",
            "delegated_agents",
            "checkpoint",
        ):
            if isinstance(d.get(column), str):
                d[column] = json.loads(d[column])
        return ExecutionBundle.model_validate(d)

    @staticmethod
    def _row_to_bundle_claim(row: Any) -> BundleClaim:
        d = dict(row)
        for column in ("expected_files", "member_claim_ids"):
            if isinstance(d.get(column), str):
                d[column] = json.loads(d[column])
        if isinstance(d.get("git_metadata"), str):
            d["git_metadata"] = json.loads(d["git_metadata"])
        return BundleClaim.model_validate(d)

    def _row_to_claim(self, row: Any) -> Claim:
        """Deserialise a claims row into a Claim model instance."""
        d = dict(row)
        if isinstance(d.get("expected_files"), str):
            d["expected_files"] = json.loads(d["expected_files"])
        if isinstance(d.get("attestation_context"), str):
            d["attestation_context"] = json.loads(d["attestation_context"])
        if isinstance(d.get("git_metadata"), str):
            d["git_metadata"] = json.loads(d["git_metadata"])
        if isinstance(d.get("root_set"), str):
            d["root_set"] = json.loads(d["root_set"])
        return Claim.model_validate(d)

    @staticmethod
    def _row_to_progress_attestation(row: Any) -> ClaimProgressAttestation:
        d = dict(row)
        if isinstance(d.get("changed_paths"), str):
            d["changed_paths"] = json.loads(d["changed_paths"])
        d["collision_detected"] = bool(d.get("collision_detected", 0))
        return ClaimProgressAttestation.model_validate(d)

    @staticmethod
    def _row_to_review(row: Any) -> Review:
        """Deserialise a reviews row into a Review model instance.

        The reviews table stores two decision vocabularies:
        - prd.approved writes ``"approve"`` (ReviewDecision canonical value).
        - task.applied writes the raw outcome string (``"accepted"`` or
          ``"rejected"``), which predates the ReviewDecision enum.

        To allow the Review model's enum to validate correctly we map
        task-outcome values to their ReviewDecision equivalents using the
        module-level ``_TASK_OUTCOME_TO_REVIEW_DECISION`` constant:
          ``"accepted"`` → ``ReviewDecision.approve``   (``"approve"``)
          ``"rejected"`` → ``ReviewDecision.needs_changes`` (``"needs_changes"``)

        ``"rejected"`` maps to ``needs_changes`` (NOT ``reject``) because a
        rejected task auto-promotes to ``drafted`` for rework; it is not a
        terminal closure.  See _TASK_OUTCOME_TO_REVIEW_DECISION and
        _handle_task_applied for the full rationale.

        All other decision values (``"approve"``, ``"reject"``,
        ``"needs_changes"``) are passed through unchanged.
        """
        d = dict(row)
        raw_decision = d.get("decision")
        raw_category = d.get("rejection_category")
        quality_findings_raw = d.pop("quality_findings", "[]")
        if isinstance(quality_findings_raw, str):
            quality_findings_raw = json.loads(quality_findings_raw)
        counts_toward_accept_rate = bool(d.get("counts_toward_accept_rate", 1))
        if raw_decision == "rejected" and raw_category is None:
            raw_category = RejectionCategory.quality.value
        d["rejection_category"] = raw_category
        d["counts_toward_accept_rate"] = counts_toward_accept_rate

        provenance_fields = (
            d.get("rejection_reason_code"),
            d.get("claim_id"),
            d.get("review_attempt_id"),
            d.get("supporting_evidence_digest"),
        )
        if raw_category is not None and all(value is not None for value in provenance_fields):
            d["rejection"] = TaskRejectionProvenance(
                category=raw_category,
                reason_code=d["rejection_reason_code"],
                claim_id=d["claim_id"],
                review_attempt_id=d["review_attempt_id"],
                supporting_evidence_digest=d["supporting_evidence_digest"],
                quality_findings=quality_findings_raw,
                matched_process_predicate=d.get("matched_process_predicate"),
                counts_toward_accept_rate=counts_toward_accept_rate,
            )
        for column in (
            "rejection_reason_code",
            "claim_id",
            "review_attempt_id",
            "supporting_evidence_digest",
            "matched_process_predicate",
        ):
            d.pop(column, None)
        if raw_decision in _TASK_OUTCOME_TO_REVIEW_DECISION:
            d["decision"] = _TASK_OUTCOME_TO_REVIEW_DECISION[raw_decision]
        elif raw_decision is not None and raw_decision not in {v.value for v in ReviewDecision}:
            _valid = sorted(_TASK_OUTCOME_TO_REVIEW_DECISION) + [v.value for v in ReviewDecision]
            raise ValueError(
                f"_row_to_review: unexpected decision value {raw_decision!r}. "
                f"Expected one of {_valid}."
            )
        # A NULL decision column (raw_decision is None) is left as-is for
        # Review.model_validate to reject with a schema-level error, rather than
        # the misleading "unexpected value" mapping error above.
        return Review.model_validate(d)

    @staticmethod
    def _row_to_evidence(row: Any) -> Evidence:
        """Deserialise an evidence row (positional tuple) into an Evidence model instance.

        Row column order must match the SELECT used in list_evidence and
        get_latest_evidence:
          0:id  1:task_id  2:claim_id  3:commands_run  4:output_excerpt
          5:files_changed  6:pr_url  7:commit_sha  8:screenshots
          9:known_limitations  10:submitted_at  11:submitted_by  12:proofs
          13:category  14:observed_files
        ``proofs`` is index 12 (appended last) so the pre-v6 indices are stable;
        ``len(row) <= 12`` tolerates a row read before the v6 column landed.
        """
        import datetime

        from pydantic import TypeAdapter

        from anvil.state.models import Evidence as _Evidence
        from anvil.state.models import ProofArtifact as _ProofArtifact

        submitted_at = datetime.datetime.fromisoformat(row[10])
        if submitted_at.tzinfo is None:
            submitted_at = submitted_at.replace(tzinfo=datetime.UTC)
        proofs_raw = row[12] if len(row) > 12 else None
        proofs = TypeAdapter(list[_ProofArtifact]).validate_json(proofs_raw or "[]")
        # v9 evidence-contracts category is index 13 (appended last so the
        # pre-v9 indices stay stable); tolerate short rows like proofs does.
        category = EvidenceCategory(
            row[13] if len(row) > 13 and row[13] else "completion"
        )
        observed_files_raw = row[14] if len(row) > 14 else None
        observed_files = (
            json.loads(observed_files_raw) if observed_files_raw is not None else None
        )
        return _Evidence(
            id=row[0],
            task_id=row[1],
            claim_id=row[2],
            commands_run=json.loads(row[3] or "[]"),
            output_excerpt=row[4],
            files_changed=json.loads(row[5] or "[]"),
            pr_url=row[6],
            commit_sha=row[7],
            screenshots=json.loads(row[8] or "[]"),
            known_limitations=row[9],
            proofs=proofs,
            category=category,
            observed_files=observed_files,
            submitted_at=submitted_at,
            submitted_by=row[11],
        )

    def _row_to_prd(self, row: Any, conn: sqlite3.Connection) -> PRD:
        """Deserialise a prds row into a PRD model instance.

        Maps the v7 identity/release columns (id / title / target_version /
        target_tag / is_default / created_at / updated_at) into the PRD model.
        Those model fields carry ``Field(exclude=True)`` — they round-trip as
        in-memory attributes but stay out of ``model_dump()`` (and therefore out
        of ``serialize_state``), so reading them here is purely additive and the
        replay-equivalence golden is unaffected.
        """
        d = dict(row)
        # project_id is the migration's stored owner column. The PRD model has no
        # such field, so drop it from the validation dict (it is NOT exclude=True —
        # it simply does not exist on the model).
        d.pop("project_id", None)
        for col in (
            "goals",
            "non_goals",
            "requirements",
            "acceptance_criteria",
            "risks",
            "open_questions",
            "assumptions",
        ):
            if isinstance(d.get(col), str):
                d[col] = json.loads(d[col])
        # is_default is stored as INTEGER (0/1); coerce to bool for the model.
        if "is_default" in d and d["is_default"] is not None:
            d["is_default"] = bool(d["is_default"])
        if d.get("source_bytes") is not None:
            d["source_bytes"] = bytes(d["source_bytes"])
        if "content_available" in d and d["content_available"] is not None:
            d["content_available"] = bool(d["content_available"])
        if d.get("content_event_id") is not None:
            content = conn.execute(
                "SELECT payload_json FROM events WHERE id = ?",
                (d["content_event_id"],),
            ).fetchone()
            if content is not None:
                d["profile_bindings"] = json.loads(content[0]).get("profile_bindings")
        # Review #13: created_at / updated_at are backfilled by the v6->v7
        # migration via COALESCE(last_reviewed_at, project.created_at), both of
        # which are stored as tz-aware UTC ISO strings — so the PRD field
        # validators (which reject naive datetimes) normally pass. Defensively
        # normalize any value that parses naive to UTC here, so get_prd() on a
        # migrated DB can never raise on a legacy row that predates tz
        # enforcement.
        for col in ("created_at", "updated_at", "last_reviewed_at"):
            d[col] = self._coerce_utc_iso(d.get(col))
        return PRD.model_validate(d)

    @staticmethod
    def _coerce_utc_iso(value: Any) -> Any:
        """Return an ISO timestamp string normalized to tz-aware UTC.

        A naive ISO string (no offset) is reinterpreted as UTC by appending the
        ``+00:00`` offset, so the PRD model's UTC field-validators accept it.
        Non-string / None / already-offset-aware values pass through unchanged.
        """
        if not isinstance(value, str) or not value:
            return value
        import datetime as _dt

        try:
            parsed = _dt.datetime.fromisoformat(value)
        except ValueError:
            return value
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=_dt.UTC).isoformat()
        return value

    def _row_to_project(self, row: Any) -> Project:
        """Deserialise a projects row into a Project model instance."""
        return Project.model_validate(dict(row))

    @staticmethod
    def _row_to_requirement(row: Any) -> Requirement:
        """Deserialise a requirements row into a Requirement model instance.

        Row column order must match the SELECT used in list_requirements:
          0:id  1:prd_section  2:text  3:source_paragraph  4:derived
          5:revision_introduced  6:revision_superseded  7:prd_id

        The ``derived`` column is stored as an integer (0/1) — bool() is
        applied so the Requirement model receives a proper Python bool.

        T023 — the lineage columns are surfaced so a revised PRD's requirements
        carry their correct introduction/supersession revisions in memory.
        ``revision_introduced`` is nullable for pre-lineage (v6-migrated) rows;
        NULL means "introduced at revision 1", so it falls back to the model
        default of 1 (the field is ``ge=1`` and would reject ``None``).
        ``revision_superseded`` stays nullable (None = still live).

        T024 — the ``prd_id`` partition column is surfaced so a multi-PRD DB's
        requirements carry their owning PRD in memory (the model field is
        ``exclude=True`` so model_dump() still drops it, but serialize_state
        reads ``rq.prd_id`` directly to partition the snapshot). A pre-v7 /
        single-PRD row carries ``DEFAULT_PRD_ID`` via the column DEFAULT, so this
        falls back to the model default of ``DEFAULT_PRD_ID`` when NULL.
        """
        revision_introduced = row[5] if row[5] is not None else 1
        return Requirement(
            id=row[0],
            prd_id=row[7] if row[7] is not None else DEFAULT_PRD_ID,
            prd_section=row[1],
            text=row[2],
            source_paragraph=row[3],
            derived=bool(row[4]),
            revision_introduced=revision_introduced,
            revision_superseded=row[6],
        )

    @staticmethod
    def _row_to_sync_mapping(row: Any) -> SyncMapping:
        """Deserialise a sync_mappings row into a SyncMapping model instance.

        The DB column ``provider_metadata_json`` is renamed to the model
        field ``provider_metadata`` after a JSON parse; ``external_url``
        passes through directly. The v7 partition columns ``prd_id`` /
        ``entity_kind`` map straight onto the (exclude=True) model fields, so a
        task-kind row surfaces its owning PRD without changing the serialized
        (``model_dump``) shape. Missing columns (older rows) default cleanly via
        the model's own defaults.
        """
        d = dict(row)
        raw_meta = d.pop("provider_metadata_json", None)
        if raw_meta:
            d["provider_metadata"] = json.loads(raw_meta)
        else:
            d["provider_metadata"] = {}
        # entity_kind is NOT NULL DEFAULT 'task' in the DDL, but guard a legacy
        # row that somehow stored NULL so model_validate falls back to the model
        # default instead of raising on a None Literal.
        if d.get("entity_kind") is None:
            d.pop("entity_kind", None)
        return SyncMapping.model_validate(d)
