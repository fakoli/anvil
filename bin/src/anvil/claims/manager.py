"""ClaimManager — stateless orchestrator for the claim/lock/lease primitive.

Design contract
---------------
ClaimManager produces EventDrafts; the Backend's _check_claim_*/_write_claim_*
phases do the actual mutation atomically via append().

This module never calls datetime.now() directly. All timestamps flow through
self._clock.now() so every time-sensitive code path is deterministically testable
with FrozenClock without monkey-patching or sleep().

Event actions emitted by this module (welder maps these to SQL handlers):
  claim.created   — new active claim; task moves ready → claimed
  claim.released  — voluntary or forced release; task moves claimed → ready
  claim.renewed   — heartbeat; lease_expires_at extended, last_heartbeat_at updated
  claim.stale     — lease expired; task moves claimed/in_progress → stale → ready

Payload shapes are documented in each method's docstring so welder can implement
the SQL handlers against a stable contract.
"""

from __future__ import annotations

import datetime
import logging
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from anvil.claims.conflicts import canonical_claim_file_scope
from anvil.clock import Clock
from anvil.planning.inference import BundlePlanningError
from anvil.state import transitions
from anvil.state.backend import BackendError
from anvil.state.models import (
    Claim,
    ClaimGitMetadata,
    ClaimStatus,
    ClaimType,
    EventDraft,
    RootSetClaimBinding,
    Task,
    TaskPriority,
    TaskStatus,
)
from anvil.verification_profiles import ProfileError, require_profile_current

if TYPE_CHECKING:
    from anvil.claims.metrics import AcceptRateMetrics
    from anvil.claims.progress_attestation import LoadedProgressAttestation
    from anvil.state.backend import Backend
    from anvil.state.models import ClaimProgressAttestation

logger = logging.getLogger(__name__)


def within_risk_ceiling(
    task: Task, *, max_blast: int | None, max_review_risk: int | None
) -> bool:
    """True if ``task`` is claimable under the given risk-axis ceilings (B45/#56).

    A ceilinged caller gets a task only if each ceilinged dimension is CONFIRMED
    and within the ceiling; unscored / unconfirmed / over-ceiling tasks are
    frontier-only. A ``None`` ceiling on a dimension imposes no limit there. This
    is the ONE shared implementation, called by both
    :meth:`ClaimManager.next_claimable` and the MCP ``get_next_task``, so the two
    seams cannot diverge — the #56 root cause was two independent copies.
    """
    if max_blast is not None:
        blast = task.scores.blast_radius
        if blast is None or blast > max_blast or not task.scores.blast_radius_confirmed:
            return False
    if max_review_risk is not None:
        risk = task.scores.review_risk
        if (
            risk is None
            or risk > max_review_risk
            or not task.scores.review_risk_confirmed
        ):
            return False
    return True


# ---------------------------------------------------------------------------
# Priority ordering for next_claimable() — higher number = higher priority.
# ---------------------------------------------------------------------------

_PRIORITY_ORDER: dict[str, int] = {
    TaskPriority.critical: 4,
    TaskPriority.high: 3,
    TaskPriority.medium: 2,
    TaskPriority.low: 1,
}


# ---------------------------------------------------------------------------
# Public data classes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ClaimResult:
    """Result of a successful claim() — what the agent needs to start work."""

    claim: Claim
    task: Task
    branch: str | None  # set by git_ops integration; None at this layer
    worktree_path: str | None


@dataclass(frozen=True)
class RenewResult:
    """A lease-renewal result plus the progress fact that authorized it."""

    claim: Claim
    renewed: bool
    progress_source: Literal[
        "attestation", "file_changed", "legacy_unmeasurable", "none"
    ]
    attestation_digest: str | None = None
    attestation_generation: int | None = None
    attestation_trust_mode: Literal[
        "claim_owner_self_attested", "configured_issuer_verified"
    ] | None = None


@dataclass(frozen=True)
class OfferDiagnosis:
    """One authoritative task-offer decision shared by CLI and MCP."""

    task: Task | None
    withheld_reason: str | None
    governor_task_id: str | None
    ready_count: int


@dataclass(frozen=True)
class ConflictWarning:
    """Returned by check_conflicts when a proposed claim overlaps with an active one."""

    other_claim_id: str
    other_actor: str
    overlapping_files: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class ClaimError(Exception):
    """Base for claim-flow errors (gate failures, missing tasks, etc.)."""


# ---------------------------------------------------------------------------
# ClaimManager
# ---------------------------------------------------------------------------


class ClaimManager:
    """Stateless orchestrator for claim/lock/lease operations.

    Takes a Backend + Clock + actor identity. Issues events to the Backend;
    the Backend's _check_claim_*/_write_claim_* phases do the actual SQLite
    mutation atomically inside append().

    Args:
        backend:                  Backend instance (SQLite or in-memory).
        clock:                    Clock instance for all timestamp generation.
        actor:                    Identity string for this agent (e.g. "agent-guido").
        default_lease_minutes:    How many minutes a fresh claim lease lasts.
                                  Accepts a float so sub-minute leases work
                                  (e.g. 0.5 → a 30-second lease); the lease is
                                  computed via timedelta(minutes=value).
        default_heartbeat_minutes: Not used directly; present for future rate-limiting.
    """

    # B46 — default hard max-claim-age as a multiple of the base lease when no
    # explicit ``max_claim_age_minutes`` is supplied. So the cap applies even
    # for projects without a config.yaml.
    DEFAULT_MAX_CLAIM_AGE_MULTIPLIER = 4.0

    def __init__(
        self,
        backend: Backend,
        clock: Clock,
        *,
        actor: str,
        # 240 (was 60): dogfooding sessions showed real agent workflows run
        # >15 min per task and the 60-min default expired mid-work, SILENTLY
        # reverting tasks to ready (post-session findings, anvil v0.3.0
        # multi-PRD build — operators had to discover `--lease 240` by
        # failing). Four hours covers observed task cycles; max-claim-age
        # (4x) still caps a wedged agent at 16h.
        default_lease_minutes: float = 240,
        default_heartbeat_minutes: float = 5,
        max_claim_age_minutes: float | None = None,
        project_root: Path | None = None,
    ) -> None:
        self._backend = backend
        self._clock = clock
        self._actor = actor
        # The current loop's session discriminator — recorded on new claims and
        # compared on claim/renew for the same-actor/different-session
        # fail-fast. Resolved from the environment here (not threaded through
        # every constructor) so all CLI/MCP/hook entry points get it for free.
        from anvil.naming import session_discriminator

        self._session_id = session_discriminator()
        self._default_lease = default_lease_minutes
        self._default_heartbeat = default_heartbeat_minutes
        self._project_root = project_root
        # B46: a wedged agent that keeps heartbeating must still lose its claim
        # eventually. ``renew()`` refuses once a claim is older than this, so the
        # lease then expires and the stale reaper takes it. None -> 4x the lease.
        self._max_claim_age_minutes = (
            max_claim_age_minutes
            if max_claim_age_minutes is not None
            else default_lease_minutes * self.DEFAULT_MAX_CLAIM_AGE_MULTIPLIER
        )

    def _actor_for_new_claim(self) -> tuple[str, str | None]:
        """Return a validated NFC identity for a newly created claim.

        Exact legacy identities remain usable for lifecycle lookup, but every
        new claim must satisfy the current identity contract. SQLite repeats
        the validation and collision check under its append lock.
        """
        existing = {claim.claimed_by for claim in self._backend.list_claims()}
        existing.update(bundle.coordinator for bundle in self._backend.list_bundles())
        from anvil.actors import canonicalize_new_actor

        try:
            candidate = canonicalize_new_actor(self._actor)
        except ValueError as exc:
            raise ClaimError(f"Invalid actor identity: {exc}") from exc
        for persisted in existing:
            try:
                collision = unicodedata.normalize("NFC", persisted) == candidate
            except UnicodeError:
                collision = False
            if collision and not (
                persisted == candidate and self._actor == candidate
            ):
                raise ClaimError(
                    "Actor identity collides with an existing owner after NFC "
                    "normalization; use the exact persisted owner or choose a "
                    "distinct actor."
                )
        return candidate, self._actor if candidate != self._actor else None

    # ------------------------------------------------------------------
    # Main flow
    # ------------------------------------------------------------------

    def next_claimable(
        self,
        *,
        task_type: str | None = None,
        max_blast: int | None = None,
        max_review_risk: int | None = None,
        metrics: AcceptRateMetrics | None = None,
        prd_id: str | None = None,
    ) -> Task | None:
        """Pick the highest-priority claimable Task.

        Ordering: priority desc (critical > high > medium > low),
                  then complexity asc (lower score = simpler = first),
                  then created_at asc (oldest first for fairness).

        Filters out tasks that:
          - are not in 'ready' status
          - have unmet dependencies (any dependency not in 'done' status)
          - have an active claim (any claim with status='active') by any actor
          - belong to a conflict_group that already has an active claim

        ``task_type`` (T015): when given, restrict the candidate pool to that
        type (feature / bugfix / refactor / modify). Omitting it keeps the
        pre-T015 behaviour (all types eligible).

        ``max_blast`` / ``max_review_risk`` (B45): risk-axis ceilings for a
        low-risk runner. SAFE-BY-CONSTRUCTION — when a ceiling is given, a task
        is eligible only if that dimension is CONFIRMED (human/LLM, not the
        filename-regex heuristic) AND scored at or below the ceiling. An
        unscored, unconfirmed, or over-ceiling task is treated as frontier-only
        (ineligible), so the filter fails safe rather than routing weakly-scored
        risk to a local runner. Omitting both keeps the pre-B45 behaviour.

        ``prd_id`` (T019): when given, restrict the *candidate pool* (the final
        ready tasks we might return) to that PRD partition. The EXCLUSION sets
        — active claims, done-dependency set, and active conflict groups — are
        ALWAYS built from ALL PRDs first, then the candidates are narrowed.
        Coordination is cross-PRD: a ``--prd v0.1`` pick must still skip a v0.1
        task whose conflict_group is held by an active v0.2 claim. Omitting it
        keeps the pre-T019 behaviour (all PRDs eligible as candidates).

        Returns None if no task is claimable.
        """
        return self.diagnose_next_offer(
            task_type=task_type,
            max_blast=max_blast,
            max_review_risk=max_review_risk,
            metrics=metrics,
            prd_id=prd_id,
        ).task

    def diagnose_next_offer(
        self,
        *,
        task_type: str | None = None,
        max_blast: int | None = None,
        max_review_risk: int | None = None,
        metrics: AcceptRateMetrics | None = None,
        prd_id: str | None = None,
        _as_of: datetime.datetime | None = None,
    ) -> OfferDiagnosis:
        """Select and explain one offer using the same rules on every surface."""
        all_tasks = self._backend.list_tasks()
        if not all_tasks:
            return OfferDiagnosis(None, "no_tasks", None, 0)

        ready_tasks = [
            task
            for task in all_tasks
            if task.status == TaskStatus.ready
            and (task_type is None or task.task_type.value == task_type)
            and (prd_id is None or task.prd_id == prd_id)
        ]
        if not ready_tasks:
            return OfferDiagnosis(None, "no_ready_tasks", None, 0)

        now = _as_of if _as_of is not None else self._clock.now()
        active_claims = [
            claim
            for claim in self._backend.list_active_claims()
            if claim.lease_expires_at > now
        ]
        claimed_task_ids = {claim.task_id for claim in active_claims}
        done_task_ids = {
            task.id for task in all_tasks if task.status == TaskStatus.done
        }
        active_conflict_groups: set[str] = set()
        for task in all_tasks:
            if task.id in claimed_task_ids:
                active_conflict_groups.update(task.conflict_groups)

        structurally_eligible = [
            task
            for task in ready_tasks
            if task.id not in claimed_task_ids
            and all(dep_id in done_task_ids for dep_id in task.dependencies)
            and not any(
                group_id in active_conflict_groups
                for group_id in task.conflict_groups
            )
        ]
        if not structurally_eligible:
            return OfferDiagnosis(None, "no_claimable_tasks", None, len(ready_tasks))

        if metrics is not None:
            global_reason = metrics.withhold_reason(self._actor)
            if global_reason is not None:
                return OfferDiagnosis(None, global_reason, None, len(ready_tasks))

        def sort_key(task: Task) -> tuple[int, int, datetime.datetime, str]:
            priority_rank = _PRIORITY_ORDER.get(task.priority, 0)
            complexity = (
                task.scores.complexity
                if task.scores.complexity is not None
                else 6
            )
            return (-priority_rank, complexity, task.created_at, task.id)

        structurally_eligible.sort(key=sort_key)
        candidates: list[Task] = []
        governor_blocked: list[Task] = []
        risk_blocked: list[Task] = []
        for task in structurally_eligible:
            if metrics is not None and metrics.task_blocked_for_actor(
                task.id, self._actor
            ):
                governor_blocked.append(task)
            elif not within_risk_ceiling(
                task, max_blast=max_blast, max_review_risk=max_review_risk
            ):
                risk_blocked.append(task)
            else:
                candidates.append(task)

        if candidates:
            return OfferDiagnosis(candidates[0], None, None, len(ready_tasks))
        if governor_blocked:
            return OfferDiagnosis(
                None,
                "task_accept_rate_floor",
                governor_blocked[0].id,
                len(ready_tasks),
            )
        if risk_blocked:
            return OfferDiagnosis(None, "risk_ceiling", None, len(ready_tasks))
        return OfferDiagnosis(None, "no_claimable_tasks", None, len(ready_tasks))

    def next_ready_excluding_active_files(
        self, *, prd_id: str | None = None
    ) -> Task | None:
        """Pick the next claimable Task, also excluding file-conflict overlaps.

        Identical to :meth:`next_claimable` (priority desc, complexity asc,
        created_at asc; respecting status, dependencies, active claims, and
        conflict_groups) with ONE additional exclusion: a candidate is skipped
        when its declared ``likely_files`` overlap the ``expected_files`` of any
        active claim held by another actor. (``Task`` carries only the
        planner-populated ``likely_files`` hint; the concrete ``expected_files``
        list lives on a ``Claim`` and does not exist until the task is claimed.)

        This is the helper behind the ``next_ready`` field returned by the
        finish/submit surfaces (T014): after an agent finishes task A, the
        named "next ready" task must never be one whose files collide with
        work another agent is already holding a claim on.

        ``next_claimable`` deliberately keeps its narrower contract (it does
        not file-exclude) because the ``next`` command pairs with a follow-up
        ``check_conflicts`` / ``claim --force`` flow; this method is the
        stricter variant used where we surface a single safe suggestion.

        ``prd_id`` (T019): scopes the CANDIDATE pool to one PRD partition while
        the exclusion sets (active claims, locked files, done-deps, conflict
        groups) still span ALL PRDs — same cross-PRD coordination contract as
        :meth:`next_claimable`. Omitting it keeps the all-PRDs behaviour.

        Returns None if no task is claimable.
        """
        # One observation instant governs both the base offer and the stricter
        # file-lock pass. A lease crossing its deadline mid-read must not mix
        # pre-expiry conflict groups with post-expiry file locks.
        now = self._clock.now()
        base = self.diagnose_next_offer(prd_id=prd_id, _as_of=now).task
        if base is None:
            return None

        active_claims = [
            claim
            for claim in self._backend.list_active_claims()
            if claim.lease_expires_at > now
        ]
        # Files locked by an active claim, keyed by owning actor so we can skip
        # our own claims (re-suggesting work we already hold is not a conflict).
        # Spans ALL PRDs: a foreign lock in another partition still excludes a
        # candidate in the requested one (T019 cross-PRD coordination).
        locked_by_others: set[str] = set()
        for claim in active_claims:
            if claim.claimed_by == self._actor:
                continue
            locked_by_others.update(canonical_claim_file_scope(claim.expected_files))

        if not locked_by_others:
            # No foreign locks at all — the base pick is already safe.
            return base

        # Re-run the candidate scan so we can fall through to the next-best
        # task when the top pick collides. Mirrors next_claimable's filters.
        # The candidate pool is prd_id-scoped; the exclusion sets below are not.
        ready_tasks = self._backend.list_tasks(
            status=TaskStatus.ready, prd_id=prd_id
        )
        if not ready_tasks:
            return None

        claimed_task_ids: set[str] = {c.task_id for c in active_claims}
        all_tasks = self._backend.list_tasks()
        done_task_ids: set[str] = {
            t.id for t in all_tasks if t.status == TaskStatus.done
        }
        active_conflict_groups: set[str] = set()
        for t in all_tasks:
            if t.id in claimed_task_ids:
                for cg_id in t.conflict_groups:
                    active_conflict_groups.add(cg_id)

        candidates: list[Task] = []
        for task in ready_tasks:
            if task.id in claimed_task_ids:
                continue
            if any(dep_id not in done_task_ids for dep_id in task.dependencies):
                continue
            if any(cg_id in active_conflict_groups for cg_id in task.conflict_groups):
                continue
            if canonical_claim_file_scope(task.likely_files) & locked_by_others:
                continue
            candidates.append(task)

        if not candidates:
            return None

        def _sort_key(t: Task) -> tuple[int, int, datetime.datetime, str]:
            priority_rank = _PRIORITY_ORDER.get(t.priority, 0)
            complexity = t.scores.complexity if t.scores.complexity is not None else 6
            return (-priority_rank, complexity, t.created_at, t.id)

        candidates.sort(key=_sort_key)
        return candidates[0]

    def claim(
        self,
        task_id: str,
        *,
        expected_files: list[str] | None = None,
        claim_type: ClaimType = ClaimType.task,
        force: bool = False,
        branch: str | None = None,
        worktree_path: str | None = None,
        git_metadata: ClaimGitMetadata | None = None,
        root_set: RootSetClaimBinding | None = None,
        root_set_authorization: object | None = None,
        operation_locked: bool = False,
        pre_log_check: Callable[[], None] | None = None,
    ) -> ClaimResult:
        """Atomically claim a task.

        Gates (in order):
        1. Task must exist; raises ClaimError if not.
        2. Task.status must be 'ready'; raises ClaimError with current status.
        3. PRD must be reviewed or approved (via transitions.task_ready_to_claimed).
        4. Active claims by OTHER actors with overlapping expected_files:
           - force=False: raise ClaimError with ConflictWarning details
           - force=True: log warning and proceed
        5. Any task in same conflict_group already claimed: same warn/force pattern.

        On success:
          Emits claim.created event + task.status_changed event (ready → claimed).
          Returns ClaimResult with the new Claim. ``branch`` is None unless a
          caller-supplied branch name is passed (T027), in which case it is
          recorded on the Claim and persisted to the claims row.

        Event payloads (for welder's SQL handlers):

        claim.created payload_json:
          {
            "id": str,                  # C### or UUID fallback
            "task_id": str,
            "claimed_by": str,
            "claim_type": str,          # ClaimType value
            "status": "active",
            "branch": null,
            "worktree_path": null,
            "expected_files": list[str],
            "created_at": str,          # ISO 8601 UTC
            "lease_expires_at": str,    # ISO 8601 UTC
            "last_heartbeat_at": str,   # ISO 8601 UTC
            "released_at": null,
            "release_reason": null,
          }

        task.status_changed payload_json:
          {
            "task_id": str,
            "from": "ready",
            "to": "claimed",
            "reason": str | null,
          }

        Args:
            task_id:        ID of the Task to claim.
            expected_files: Files this claim intends to modify (used for conflict detection).
            claim_type:     Type of claim (default: ClaimType.task).
            force:          If True, proceed despite file-overlap or group conflicts.
            branch:         Optional caller-supplied branch name to record on the
                            claim (T027). When None (default) the claim carries no
                            branch at this layer — git_ops/the CLI may attach an
                            auto-generated branch separately.

        Returns:
            ClaimResult with the new Claim and the updated Task.

        Raises:
            ClaimError: If any gate fails (task not found, wrong status, PRD gate,
                        or conflict with force=False).
        """
        # The owner-global root registry is intentionally consulted before the
        # State operation lock.  It is never read under SQLite's append lock.
        # Absent activation preserves legacy claims byte-for-byte.
        if root_set is not None:
            from anvil.roots.registry import root_set_claim_authorized

            if not root_set_claim_authorized(root_set, root_set_authorization):
                raise ClaimError(
                    "root_set_authorization_required: canonical root-set claims "
                    "must be created by the locked owner registry."
                )
        elif operation_locked:
            # Callers that already hold the State operation lock must have
            # acquired the owner lock first.  Opening the registry here would
            # invert global -> State ordering.
            from anvil.roots.registry import ordinary_claim_coordinator_held

            if not ordinary_claim_coordinator_held():
                raise ClaimError(
                    "root_set_coordinator_required: ordinary claims under the "
                    "State operation lock require the owner coordinator."
                )
        else:
            from anvil.roots.registry import (
                RootSetError,
                RootSetRegistry,
                assert_unscoped_claim_allowed,
            )

            try:
                if self._project_root is None:
                    assert_unscoped_claim_allowed()
                else:
                    with RootSetRegistry().ordinary_claim_coordinator(self._project_root):
                        return self._claim_after_authorization(
                            task_id, expected_files, claim_type, force, branch,
                            worktree_path, git_metadata, root_set,
                            root_set_authorization, pre_log_check, operation_locked,
                        )
            except RootSetError as exc:
                raise ClaimError(f"{exc.code}: {exc}") from exc
        return self._claim_after_authorization(
            task_id, expected_files, claim_type, force, branch, worktree_path,
            git_metadata, root_set, root_set_authorization, pre_log_check,
            operation_locked,
        )

    def _claim_after_authorization(
        self,
        task_id: str,
        expected_files: list[str] | None,
        claim_type: ClaimType,
        force: bool,
        branch: str | None,
        worktree_path: str | None,
        git_metadata: ClaimGitMetadata | None,
        root_set: RootSetClaimBinding | None,
        root_set_authorization: object | None,
        pre_log_check: Callable[[], None] | None,
        operation_locked: bool,
    ) -> ClaimResult:
        lock_factory = getattr(self._backend, "claim_operation_lock", None)
        if lock_factory is not None and not operation_locked:
            with lock_factory():
                return self._claim_with_live_append_authorization(
                    task_id, expected_files, claim_type, force, branch,
                    worktree_path, git_metadata, root_set,
                    root_set_authorization, pre_log_check,
                )
        return self._claim_with_live_append_authorization(
            task_id, expected_files, claim_type, force, branch, worktree_path,
            git_metadata, root_set, root_set_authorization, pre_log_check,
        )

    def _claim_with_live_append_authorization(
        self, task_id: str, expected_files: list[str] | None, claim_type: ClaimType,
        force: bool, branch: str | None, worktree_path: str | None,
        git_metadata: ClaimGitMetadata | None, root_set: RootSetClaimBinding | None,
        root_set_authorization: object | None,
        pre_log_check: Callable[[], None] | None,
    ) -> ClaimResult:
        from anvil.roots.registry import live_claim_append_authorized

        with live_claim_append_authorized(
            binding=root_set, authorization=root_set_authorization
        ):
            return self._claim_unlocked(
                task_id, expected_files=expected_files, claim_type=claim_type,
                force=force, branch=branch, worktree_path=worktree_path,
                git_metadata=git_metadata, root_set=root_set,
                pre_log_check=pre_log_check,
            )

    def _claim_unlocked(
        self,
        task_id: str,
        *,
        expected_files: list[str] | None = None,
        claim_type: ClaimType = ClaimType.task,
        force: bool = False,
        branch: str | None = None,
        worktree_path: str | None = None,
        git_metadata: ClaimGitMetadata | None = None,
        root_set: RootSetClaimBinding | None = None,
        pre_log_check: Callable[[], None] | None = None,
    ) -> ClaimResult:
        """Claim implementation; caller owns same-backend serialization."""

        files: list[str] = expected_files or []

        # Gate 1: task must exist.
        task = self._backend.get_task(task_id)
        if task is None:
            raise ClaimError(f"Task '{task_id}' not found.")

        if task.verification.profile is not None:
            if self._project_root is None:
                raise ClaimError("verification profile refused: invalid_path")
            try:
                require_profile_current(task.verification, self._project_root)
            except ProfileError as exc:
                raise ClaimError(str(exc)) from None
            caller_check = pre_log_check

            def check_profile_before_log() -> None:
                if caller_check is not None:
                    caller_check()
                current = self._backend.get_task(task_id)
                if current != task:
                    raise ClaimError("verification profile refused: binding_mismatch")
                try:
                    require_profile_current(current.verification, self._project_root)
                except ProfileError as exc:
                    raise ClaimError(str(exc)) from None

            pre_log_check = check_profile_before_log

        # Gate 2: task must be ready.
        if task.status != TaskStatus.ready:
            raise ClaimError(
                f"Task '{task_id}' cannot be claimed: status is '{task.status}', "
                "expected 'ready'."
            )

        # Gate 3: the task's OWNING PRD must be reviewed or approved (T011).
        # Resolve via task.prd_id so a task in an approved PRD is claimable while
        # a sibling in a draft PRD is refused; the transition gate stays pure.
        prd = self._backend.get_prd_for_task(task)
        if prd is None:
            # Defensive guard: legacy/corrupt state or direct library callers
            # can reach claim() without an owning PRD projection row.
            raise ClaimError(
                f"Task '{task_id}' cannot be claimed: no PRD found. "
                "Parse and review the PRD before claiming tasks."
            )
        # Actor identity creation is part of the serialized claim operation.
        # Exact persisted owners bypass the new-id policy; all new identities
        # are canonicalized before any Claim/Event model is built.
        self._actor, actor_input = self._actor_for_new_claim()
        now = self._clock.now()
        # Build a temporary Claim shell for the transition gate check.
        # The transition only uses claim for context in error messages; the
        # actual Claim model is constructed after all gates pass.
        _temp_claim = self._build_claim_model(
            claim_id="__probe__",
            task_id=task_id,
            expected_files=files,
            claim_type=claim_type,
            now=now,
        )
        try:
            transitions.task_ready_to_claimed(task, _temp_claim, prd, now)
        except transitions.TransitionError as exc:
            raise ClaimError(str(exc)) from exc

        # Gate 3.5 — distinct-actor fail-fast (retro corpus, concurrency
        # theme): two concurrent LOOPS sharing one actor string (typically a
        # pinned ANVIL_ACTOR) corrupt each other's leases — heartbeats renew
        # the wrong claim, releases release the wrong claim. When BOTH the new
        # claim and an existing ACTIVE claim carry a session id and they
        # differ while the actor is identical, that is two live loops sharing
        # an actor: refuse (force overrides). NULL/absent sessions skip the
        # check — local-first, never guess.
        if self._session_id is not None:
            shared = [
                c for c in self._backend.list_active_claims()
                if c.claimed_by == self._actor
                and c.session_id is not None
                and c.session_id != self._session_id
                # A lease-expired claim is a CRASHED loop awaiting the
                # reaper, not a concurrent one — refusing on it would force
                # --force on every crash-restart under a pinned actor.
                and c.lease_expires_at > now
            ]
            if shared and not force:
                sightings = "; ".join(
                    f"claim {c.id} on task {c.task_id} (session {c.session_id})"
                    for c in shared
                )
                raise ClaimError(
                    f"Actor '{self._actor}' already has active claim(s) from a "
                    f"DIFFERENT session: {sightings}. Two concurrent loops are "
                    "sharing one actor id — give each loop its own ANVIL_ACTOR "
                    "(or unset it to get a per-session default). "
                    "Use force=True to override."
                )

        # Gate 4 + 5: file overlap and conflict_group checks.
        conflicts = self.check_conflicts(task_id, files)
        if conflicts:
            if not force:
                conflict_summary = "; ".join(
                    f"claim {c.other_claim_id} by {c.other_actor} "
                    f"(files: {c.overlapping_files})"
                    for c in conflicts
                )
                raise ClaimError(
                    f"Task '{task_id}' conflicts with active claims: {conflict_summary}. "
                    "Use force=True to override."
                )
            for conflict in conflicts:
                logger.warning(
                    "Forced claim on task %r: conflict with claim %r by %r "
                    "(overlapping files: %r)",
                    task_id,
                    conflict.other_claim_id,
                    conflict.other_actor,
                    conflict.overlapping_files,
                )

        # Conflict_group check for tasks in the same group.
        group_conflicts = self._check_group_conflicts(task)
        if group_conflicts:
            group_summary = "; ".join(
                f"task {gc_task_id} claimed by {gc_actor}"
                for gc_task_id, gc_actor in group_conflicts
            )
            if not force:
                raise ClaimError(
                    f"Task '{task_id}' shares a conflict_group with already-claimed "
                    f"tasks: {group_summary}. Use force=True to override."
                )
            for gc_task_id, gc_actor in group_conflicts:
                logger.warning(
                    "Forced claim on task %r: conflict_group overlap with task %r "
                    "claimed by %r",
                    task_id,
                    gc_task_id,
                    gc_actor,
                )

        # All gates passed — generate IDs and timestamps.
        claim_id = self._generate_claim_id()
        generation = (
            self._backend.next_claim_generation(task_id)
            if claim_type == ClaimType.task
            else 1
        )
        attestation_context: dict[str, object] | None = None
        if self._project_root is not None and claim_type == ClaimType.task:
            from anvil.claims.progress_attestation import (
                ProgressAttestationError,
                capture_claim_progress_context,
            )

            project = self._backend.get_project()
            if project is None:
                raise ClaimError(
                    "Cannot capture progress-attestation context: project not found."
                )
            try:
                context = capture_claim_progress_context(
                    self._project_root,
                    project_id=project.id,
                    claim_id=claim_id,
                    claim_generation=generation,
                    task_id=task_id,
                    task_snapshot=task,
                    prd_id=prd.id,
                    prd_revision=prd.revision,
                    actor=self._actor,
                    claim_created_at=now,
                    expected_paths=files,
                    claim_start_sha=(
                        git_metadata.claim_start_sha
                        if git_metadata is not None
                        else None
                    ),
                )
            except ProgressAttestationError as exc:
                if exc.code in {
                    "repository_unavailable",
                    "git_unavailable",
                } and git_metadata is None:
                    context = None
                else:
                    raise ClaimError(
                        f"Cannot capture progress-attestation context ({exc.code}): {exc}"
                    ) from exc
            if context is not None:
                files = [entry.path for entry in context.expected_paths]
                attestation_context = context.context_dict()
        claim = self._build_claim_model(
            claim_id=claim_id,
            task_id=task_id,
            expected_files=files,
            claim_type=claim_type,
            now=now,
            branch=branch,
            worktree_path=worktree_path,
            git_metadata=git_metadata,
            root_set=root_set,
            generation=generation,
            attestation_context=attestation_context,
        )

        # Emit claim.created event.
        #
        # TOCTOU fix: the pre-check above (check_conflicts / _check_group_conflicts)
        # runs OUTSIDE the atomic claim transaction, so two concurrent claims on
        # different task rows with overlapping expected_files can both pass it and
        # both reach append(). The authoritative re-check now runs INSIDE
        # _check_claim_created (the claim.created write-spec validation), guarded
        # by the same flock + BEGIN IMMEDIATE that writes the claim row. We thread
        # the force flag through the payload so `claim --force` still overrides
        # the in-transaction overlap rejection exactly like it overrides the
        # pre-check. force is NOT a field of the Claim model, so we inject it into
        # the payload dict directly.
        claim_payload = claim.model_dump(mode="json")
        claim_payload["force"] = force
        if actor_input is not None:
            claim_payload["actor_input"] = actor_input
        claim_draft = EventDraft(
            timestamp=now,
            actor=self._actor,
            action="claim.created",
            target_kind="claim",
            target_id=claim_id,
            payload_json=claim_payload,
        )
        try:
            if pre_log_check is None:
                self._backend.append(claim_draft)
            else:
                self._backend.append(claim_draft, pre_log_check=pre_log_check)
        except BackendError as exc:
            # The in-transaction guard (status race OR expected_files overlap
            # race) rejected this claim — a concurrent claim won. Surface it as
            # the engine's rejection error so the CLI/MCP layers report a clean
            # "lost the race" failure instead of leaking a backend exception.
            raise ClaimError(str(exc)) from exc

        # DO NOT emit a separate task.status_changed event here.
        # _handle_claim_created already transitions the task to 'claimed'
        # atomically with the INSERT INTO claims, so a second event is
        # always either (a) an idempotent no-op (the WHERE status='ready'
        # guard matches 0 rows on the second go) producing 25-30% audit
        # noise, or (b) a real race condition during concurrent operation.
        # Critic-2 + Critic-3 flagged this on PR #41 — same fix pattern
        # as release().

        return ClaimResult(
            claim=claim,
            task=task,
            branch=claim.branch,
            worktree_path=claim.worktree_path,
        )

    def release(
        self,
        claim_id: str,
        *,
        force: bool = False,
        reason: str | None = None,
    ) -> None:
        """Release a claim, returning the task to 'ready'.

        Without force: claim's actor must match self._actor; claim.status
                       must be 'active'.
        With force:    any actor can release; claim.status can be any
                       non-terminal status (active, stale).

        Emits claim.released event + task.status_changed event (claimed → ready).

        Event payloads (for welder's SQL handlers):

        claim.released payload_json:
          {
            "claim_id": str,
            "released_by": str,
            "released_at": str,   # ISO 8601 UTC
            "release_reason": str | null,
            "force": bool,
          }

        task.status_changed payload_json:
          {
            "task_id": str,
            "from": str,          # actual current task status (claimed, in_progress, etc.)
            "to": "ready",
            "reason": str | null,
          }

        Args:
            claim_id: ID of the Claim to release.
            force:    If True, bypass actor-ownership and allow non-active status.
            reason:   Optional human-readable reason for the release.

        Raises:
            ClaimError: If claim not found, actor mismatch (without force), or
                        claim already in a terminal status.
        """
        claim = self._backend.get_claim(claim_id)
        if claim is None:
            raise ClaimError(f"Claim '{claim_id}' not found.")

        terminal_statuses = {ClaimStatus.released, ClaimStatus.force_released}

        # A bundle member's claim is held by the bundle's coordinator claim and
        # is released with it; the event check refuses it, with or without
        # force. Say so here, as the error every caller already reports.
        if claim.bundle_claim_id is not None and claim.status not in terminal_statuses:
            bundle_id = next(
                (
                    bundle_claim.bundle_id
                    for bundle_claim in self._backend.list_bundle_claims()
                    if bundle_claim.id == claim.bundle_claim_id
                ),
                "<bundle_id>",
            )
            if claim.status != ClaimStatus.active:
                # The coordinator's lease expired and took the members with
                # it; `anvil bundle release` changes nothing by then.
                raise ClaimError(
                    f"Claim '{claim_id}' (task {claim.task_id}) is a member of bundle "
                    f"'{bundle_id}' and is {claim.status.value}: it ended with the "
                    "bundle's coordinator claim, so there is nothing to release."
                )
            raise ClaimError(
                f"Claim '{claim_id}' (task {claim.task_id}) is a member of bundle "
                f"'{bundle_id}' and is released with it, by the bundle's coordinator: "
                f"`anvil bundle release {bundle_id}` (over MCP: `release_task` with "
                f"task_id='{bundle_id}' and target_kind='bundle')."
            )

        if force:
            if claim.status in terminal_statuses:
                raise ClaimError(
                    f"Claim '{claim_id}' is already in terminal status "
                    f"'{claim.status}'; cannot release."
                )
        else:
            if claim.claimed_by != self._actor:
                raise ClaimError(
                    f"Claim '{claim_id}' belongs to '{claim.claimed_by}', "
                    f"not '{self._actor}'. Use force=True to release another actor's claim."
                )
            if claim.status != ClaimStatus.active:
                raise ClaimError(
                    f"Claim '{claim_id}' has status '{claim.status}', "
                    "expected 'active'. Use force=True to release non-active claims."
                )

        task = self._backend.get_task(claim.task_id)
        now = self._clock.now()

        # Emit claim.released event.
        # append() may return None for an idempotent no-op (already-released
        # claim) — this is a legal outcome, not an error. The claim was
        # already released, so the task state is already correct.
        release_draft = EventDraft(
            timestamp=now,
            actor=self._actor,
            action="claim.released",
            target_kind="claim",
            target_id=claim_id,
            payload_json={
                "claim_id": claim_id,
                "released_by": self._actor,
                "released_at": now.isoformat(),
                "release_reason": reason,
                "force": force,
            },
        )
        self._backend.append(release_draft)

        # DO NOT emit a separate task.status_changed event here.
        # _handle_claim_released already transitions the task back to 'ready'
        # atomically with the claim status update — emitting a second event
        # with from=task.status (read BEFORE the handler ran) would either
        # (a) hit the idempotent no-op path (audit noise; 25-30% of events
        # in a busy workflow are redundant), OR (b) for tasks already at
        # needs_review (mid-evidence-submission), silently reset them to
        # ready, destroying the link to the submitted Evidence row.
        # Critic-3 + Critic-2 both flagged this on PR #41.
        _ = task  # retained in signature for future audit/event payload use

    def _has_progress_since(self, claim: Claim) -> bool:
        """True if the claim shows forward progress since its last heartbeat.

        B46 part 2 — "progress" is a ``file_changed`` event (recorded by the
        record-file-change hook) on one of the claim's declared
        ``expected_files`` with a timestamp AFTER ``last_heartbeat_at``. A
        busy-but-useless agent — e.g. re-running a failing test — writes no
        files, so its renews find no progress. ``file_changed`` events are keyed
        by file path, not task id, which is why this looks them up per expected
        file rather than by task.

        A legacy claim that declared NO ``expected_files`` cannot be assessed
        this way, so it remains permissive. A new context-bearing claim has an
        explicit scope and requires an attestation even when that scope is empty.
        """
        if not claim.expected_files:
            return claim.attestation_context is None
        since = claim.last_heartbeat_at
        if since.tzinfo is None:
            since = since.replace(tzinfo=datetime.UTC)
        for path in claim.expected_files:
            for action, ts_iso in self._backend.list_events(
                target_id=path, target_kind="file", limit=3
            ):
                if action != "file_changed":
                    continue
                ts = datetime.datetime.fromisoformat(ts_iso)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=datetime.UTC)
                if ts > since:
                    return True
        return False

    def accept_progress_attestation(
        self,
        loaded: LoadedProgressAttestation,
        *,
        project_root: Path | None = None,
    ) -> ClaimProgressAttestation:
        """Verify and persist one claim-bound external progress attestation."""
        from anvil.claims.progress_attestation import (
            ClaimProgressContext,
            ProgressAttestationError,
            verify_progress_attestation,
        )

        payload = loaded.payload
        claim = self._backend.get_claim(payload.claim_id)
        if claim is None:
            raise ProgressAttestationError(
                "claim_not_found", "attestation claim was not found"
            )
        if claim.claimed_by != self._actor:
            raise ProgressAttestationError(
                "actor_mismatch", "only the exact active claim owner may attest progress"
            )
        if claim.attestation_context is None:
            raise ProgressAttestationError(
                "context_missing", "claim has no progress-attestation context"
            )
        project = self._backend.get_project()
        if project is None:
            raise ProgressAttestationError(
                "project_not_found", "attestation project was not found"
            )
        root = project_root or self._project_root
        if root is None:
            raise ProgressAttestationError(
                "project_root_missing", "project root is required for attestation"
            )
        context = ClaimProgressContext.from_context_dict(
            claim.attestation_context.model_dump(mode="json"),
            project_id=project.id,
            claim_id=claim.id,
            generation=claim.generation,
            task_id=claim.task_id,
            claimed_by=claim.claimed_by,
            claim_created_at=claim.created_at,
        )
        now = self._clock.now()
        verified = verify_progress_attestation(
            loaded,
            context,
            project_root=root,
            now=now,
            claim_status=claim.status.value,
            lease_expires_at=claim.lease_expires_at,
            released_at=claim.released_at,
        )
        draft = EventDraft(
            timestamp=now,
            actor=self._actor,
            action="progress.attested",
            target_kind="claim",
            target_id=claim.id,
            payload_json=verified.model_dump(),
        )
        try:
            if claim.root_set is None:
                self._backend.append(draft)
            else:
                from anvil.roots.registry import root_set_use_authorized

                with root_set_use_authorized(claim.root_set, backend=self._backend):
                    self._backend.append(draft)
        except BackendError as exc:
            raise ProgressAttestationError("attestation_rejected", str(exc)) from exc
        persisted = self._backend.get_progress_attestation(
            verified.loaded.semantic_digest
        )
        if persisted is None:  # pragma: no cover - backend contract violation
            raise ProgressAttestationError(
                "attestation_not_persisted", "accepted attestation was not persisted"
            )
        return persisted

    def renew(self, claim_id: str) -> Claim:
        """Compatibility wrapper returning only the updated Claim model."""
        return self.renew_with_result(claim_id).claim

    def renewal_is_eligible(self, claim_id: str) -> bool:
        """Validate the non-mutating gates required before a global renewal.

        The owner-global roots journal must record its extension before the
        canonical State event.  Keeping this preflight here ensures that it
        uses the same owner, lease, max-age, and progress semantics as
        :meth:`renew_with_result`; the latter repeats all gates under State's
        normal append path before it mutates anything.
        """
        claim = self._backend.get_claim(claim_id)
        if claim is None:
            raise ClaimError(f"Claim '{claim_id}' not found.")
        if claim.claimed_by != self._actor:
            raise ClaimError(
                f"Claim '{claim_id}' belongs to '{claim.claimed_by}', "
                f"not '{self._actor}'. Only the owning actor can renew a claim."
            )
        if claim.status != ClaimStatus.active:
            raise ClaimError(
                f"Claim '{claim_id}' has status '{claim.status}'; "
                "only active claims can be renewed."
            )
        now = self._clock.now()
        # Defensive expiry checks: CLI `anvil renew` reaps stale claims first,
        # but direct ClaimManager callers and cross-process boundary races can
        # still hit an expired active lease here.
        if claim.lease_expires_at < now:
            raise ClaimError(
                f"Claim '{claim_id}' lease expired at "
                f"{claim.lease_expires_at.isoformat()} "
                f"(now: {now.isoformat()}). The lease has already expired; "
                "please re-claim the task."
            )
        max_age_deadline = claim.created_at + datetime.timedelta(
            minutes=self._max_claim_age_minutes
        )
        if now >= max_age_deadline:
            raise ClaimError(
                f"Claim '{claim_id}' has exceeded its max age of "
                f"{self._max_claim_age_minutes:g} min; renewal refused."
            )
        pending = (
            self._backend.get_pending_progress_attestation(claim.id, claim.generation)
            if claim.attestation_context is not None
            else None
        )
        return pending is not None or self._has_progress_since(claim)

    def renew_with_result(
        self, claim_id: str, *, never_shorten: bool = False
    ) -> RenewResult:
        """Heartbeat a claim — extend the lease and record last_heartbeat_at.

        Gates:
          - Claim must exist.
          - Current actor must own the claim.
          - Claim must be active (not stale, released, or force_released).
          - Lease must not already be expired (raise ClaimError — caller should re-claim).
          - Claim must be under its max age (B46 hard cap; else ClaimError).
          - There must be forward progress since the last heartbeat (B46 part 2):
            a renew with no ``file_changed`` on an expected file is a NO-OP that
            leaves the lease unchanged (no raise), so a wedged-but-heartbeating
            agent's lease still expires and the stale reaper reclaims the task.

        Emits claim.renewed when progress permits it. Returns a RenewResult
        describing whether the lease changed and which progress fact authorized
        the extension.

        Event payload (for welder's SQL handler):

        claim.renewed payload_json:
          {
            "claim_id": str,
            "renewed_by": str,
            "last_heartbeat_at": str,   # ISO 8601 UTC (= now)
            "lease_expires_at": str,    # ISO 8601 UTC (= now + default_lease_minutes)
          }

        Args:
            claim_id: ID of the Claim to renew.

        Returns:
            The renewal result and locally-updated Claim model.

        Raises:
            ClaimError: If claim not found, actor mismatch, non-active status,
                        or lease already expired.
        """
        claim = self._backend.get_claim(claim_id)
        if claim is None:
            raise ClaimError(f"Claim '{claim_id}' not found.")
        if claim.root_set is not None:
            from anvil.roots.registry import (
                RootSetError,
                require_root_set_lifecycle_authorization,
            )

            try:
                require_root_set_lifecycle_authorization(claim.root_set)
            except RootSetError as exc:
                raise ClaimError(f"{exc.code}: {exc}") from exc

        if claim.claimed_by != self._actor:
            raise ClaimError(
                f"Claim '{claim_id}' belongs to '{claim.claimed_by}', "
                f"not '{self._actor}'. Only the owning actor can renew a claim."
            )

        # Distinct-actor anomaly, renewal side: a renew arriving from a
        # DIFFERENT session than the one that created the claim usually means
        # two loops share an actor id. WARN, do not refuse: legitimate
        # cross-process surfaces (a persistent MCP server, a hook subprocess
        # with different env, a claim renewed from a later shell) resolve
        # different sessions for the SAME owner, and a hard refusal here was
        # silently swallowed by the heartbeat's non-fatal handler — killing
        # leases mid-work. The actual corruption vector (the heartbeat hook
        # renewing a sibling loop's claim wholesale) is closed at the hook by
        # a session filter; claim-time keeps the hard gate.
        if (
            self._session_id is not None
            and claim.session_id is not None
            and claim.session_id != self._session_id
        ):
            logger.warning(
                "Claim %r was created by session %r but this renew comes "
                "from session %r under the same actor %r — if two loops "
                "share one actor id, give each its own ANVIL_ACTOR.",
                claim_id, claim.session_id, self._session_id, self._actor,
            )

        if claim.status != ClaimStatus.active:
            raise ClaimError(
                f"Claim '{claim_id}' has status '{claim.status}'; "
                "only active claims can be renewed."
            )

        now = self._clock.now()

        # Defensive expiry guard for direct library callers and race windows
        # between reaping and transactional renewal.
        if claim.lease_expires_at < now:
            raise ClaimError(
                f"Claim '{claim_id}' lease expired at "
                f"{claim.lease_expires_at.isoformat()} "
                f"(now: {now.isoformat()}). "
                "The lease has already expired; please re-claim the task."
            )

        # B46 — hard max-claim-age cutoff. A wedged agent that keeps heartbeating
        # must still lose its claim: once the claim is older than its max age,
        # renewal is refused regardless of progress, so the lease expires and the
        # stale reaper takes it. This bounds how long one stuck runner can hold a
        # task (and its conflict group) to max_claim_age, not forever.
        max_age_deadline = claim.created_at + datetime.timedelta(
            minutes=self._max_claim_age_minutes
        )
        if now >= max_age_deadline:
            raise ClaimError(
                f"Claim '{claim_id}' has exceeded its max age of "
                f"{self._max_claim_age_minutes:g} min "
                f"(created {claim.created_at.isoformat()}, now {now.isoformat()}); "
                "renewal refused. Release and re-claim to continue. This guard "
                "stops a stuck agent from holding a lease forever."
            )

        # Prefer a persisted external attestation. Its digest is carried on the
        # renewal event so SQLite can consume it in the same transaction that
        # extends the lease. If there is no attestation, retain the existing
        # hook-based file progress behavior (and legacy empty-scope behavior).
        pending = None
        if claim.attestation_context is not None:
            pending = self._backend.get_pending_progress_attestation(
                claim.id, claim.generation
            )

        if pending is not None:
            progress_source = "attestation"
        elif self._has_progress_since(claim):
            progress_source = (
                "legacy_unmeasurable" if not claim.expected_files else "file_changed"
            )
        else:
            return RenewResult(
                claim=claim,
                renewed=False,
                progress_source="none",
            )

        candidate_expires = now + datetime.timedelta(minutes=self._default_lease)
        new_expires = (
            max(claim.lease_expires_at, candidate_expires)
            if never_shorten
            else candidate_expires
        )

        # Emit claim.renewed event.
        # append() may return None for an idempotent no-op (already-renewed
        # with same expiry) — treat as success; the lease is already extended.
        payload: dict[str, object] = {
            "claim_id": claim_id,
            "renewed_by": self._actor,
            "last_heartbeat_at": now.isoformat(),
            "lease_expires_at": new_expires.isoformat(),
        }
        if pending is not None:
            payload.update(
                {
                    "attestation_digest": pending.semantic_digest,
                    "attestation_generation": pending.generation,
                    "attestation_trust_mode": pending.trust_mode,
                }
            )
        renew_draft = EventDraft(
            timestamp=now,
            actor=self._actor,
            action="claim.renewed",
            target_kind="claim",
            target_id=claim_id,
            payload_json=payload,
        )
        try:
            self._backend.append(renew_draft)
        except BackendError as exc:
            raise ClaimError(f"Cannot renew claim '{claim_id}': {exc}") from exc

        # Return the locally-updated Claim model so callers don't need an
        # extra get_claim() round-trip.
        updated = claim.model_copy(
            update={"last_heartbeat_at": now, "lease_expires_at": new_expires}
        )
        return RenewResult(
            claim=updated,
            renewed=True,
            progress_source=progress_source,
            attestation_digest=(
                pending.semantic_digest if pending is not None else None
            ),
            attestation_generation=(pending.generation if pending is not None else None),
            attestation_trust_mode=(pending.trust_mode if pending is not None else None),
        )

    def check_conflicts(
        self, task_id: str, expected_files: list[str]
    ) -> list[ConflictWarning]:
        """Pre-claim conflict check — returns warnings without mutating state.

        Used both by claim() internally and by the CLI to surface warnings
        before the user runs claim --force.

        A conflict exists when an active claim by a DIFFERENT actor has at
        least one file in common with expected_files.  The owning actor's own
        active claim is not a conflict (re-claiming is handled by the gate in
        claim() that checks task.status).

        Args:
            task_id:        ID of the task being considered for claiming.
            expected_files: Files the new claim intends to modify.

        Returns:
            List of ConflictWarning — one per conflicting active claim.
            Empty list means no conflicts detected.
        """
        if not expected_files:
            return []

        try:
            files_set = canonical_claim_file_scope(expected_files)
        except BundlePlanningError as exc:
            raise ClaimError(f"Invalid claim file scope: {exc}") from exc
        active_claims = self._backend.list_active_claims()
        warnings: list[ConflictWarning] = []

        for active_claim in active_claims:
            # Skip same-task re-claims (task status gate handles those).
            if active_claim.task_id == task_id:
                continue
            # Skip our own claims — we don't conflict with ourselves.
            if active_claim.claimed_by == self._actor:
                continue

            try:
                overlap = sorted(
                    files_set & canonical_claim_file_scope(active_claim.expected_files)
                )
            except BundlePlanningError as exc:
                raise ClaimError(f"Invalid claim file scope: {exc}") from exc
            if overlap:
                warnings.append(
                    ConflictWarning(
                        other_claim_id=active_claim.id,
                        other_actor=active_claim.claimed_by,
                        overlapping_files=overlap,
                    )
                )

        return warnings

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _generate_claim_id(self) -> str:
        """Generate a collision-safe claim ID: 'C' + 8 hex chars from UUID4.

        The original implementation tried to produce sequential C### IDs by
        incrementing the max of currently-ACTIVE claims. Greptile flagged
        the silent-collision risk: if a historical (released/stale) claim
        shares the same ID — possible when sequential allocation collides
        with previously-issued numbers the active-only scan can't see —
        the SQL handler's INSERT OR IGNORE would silently no-op, leaving
        the task associated with the OLD claim row while the user is
        told the new claim succeeded.

        Always using UUID-derived hex makes collision statistically
        impossible (32 bits, ~4 billion-to-one) and removes the
        scan-and-increment race entirely. We lose human-readable
        sequential numbering in exchange for correctness — fine for an
        internal identifier.
        """
        return "C" + uuid.uuid4().hex[:8].upper()

    def _build_claim_model(
        self,
        *,
        claim_id: str,
        task_id: str,
        expected_files: list[str],
        claim_type: ClaimType,
        now: datetime.datetime,
        branch: str | None = None,
        worktree_path: str | None = None,
        git_metadata: ClaimGitMetadata | None = None,
        root_set: RootSetClaimBinding | None = None,
        generation: int = 1,
        attestation_context: dict[str, object] | None = None,
    ) -> Claim:
        """Construct a Claim Pydantic model from the current timestamp and params."""
        lease_expires = now + datetime.timedelta(minutes=self._default_lease)
        return Claim(
            id=claim_id,
            task_id=task_id,
            claimed_by=self._actor,
            claim_type=claim_type,
            status=ClaimStatus.active,
            branch=branch,
            worktree_path=worktree_path,
            git_metadata=git_metadata,
            root_set=root_set,
            session_id=self._session_id,
            expected_files=expected_files,
            generation=generation,
            attestation_context=attestation_context,
            created_at=now,
            lease_expires_at=lease_expires,
            last_heartbeat_at=now,
            released_at=None,
            release_reason=None,
        )

    def _check_group_conflicts(
        self, task: Task
    ) -> list[tuple[str, str]]:
        """Return (task_id, actor) pairs for conflict_group members already claimed.

        Iterates all active claims, checks whether the claimed task shares any
        conflict_group ID with the given task. Returns at most one entry per
        claimed task (deduplication by task_id).

        PS-1: prefetch the full task table once and build a local
        ``{task_id: Task}`` map instead of calling ``backend.get_task`` per
        active claim. With N concurrent agents the old code did 1 +
        ``list_active_claims`` + N ``get_task`` round-trips; the new shape is
        2 round-trips total (``list_active_claims`` + ``list_tasks``).
        """
        if not task.conflict_groups:
            return []

        task_groups = set(task.conflict_groups)
        active_claims = self._backend.list_active_claims()
        if not active_claims:
            return []

        # Single bulk fetch of every task, then index in memory.  The previous
        # per-claim ``get_task`` call was an N+1 query (PS-1).
        all_tasks = self._backend.list_tasks()
        tasks_by_id: dict[str, Task] = {t.id: t for t in all_tasks}

        conflicts: list[tuple[str, str]] = []
        seen_task_ids: set[str] = set()

        for active_claim in active_claims:
            if active_claim.task_id == task.id:
                continue
            if active_claim.task_id in seen_task_ids:
                continue

            other_task = tasks_by_id.get(active_claim.task_id)
            if other_task is None:
                continue

            if task_groups & set(other_task.conflict_groups):
                conflicts.append((active_claim.task_id, active_claim.claimed_by))
                seen_task_ids.add(active_claim.task_id)

        return conflicts
