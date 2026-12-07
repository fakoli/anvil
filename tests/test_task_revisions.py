"""CAS task.revised specification revisions, custody guards, bounds, replay, and migration."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from anvil.attempt_view import read_attempt_view
from anvil.claims.manager import ClaimManager
from anvil.clock import SystemClock
from anvil.state.backend import EventRejected, TransactionAborted
from anvil.state.hashing import domain_separated_sha256
from anvil.state.models import (
    BundleStatus,
    EventDraft,
    ProofKind,
    ProofRequirement,
    RootSetClaimBinding,
    RootSetRootFact,
    TaskPriority,
    TaskStatus,
    Verification,
    VerificationProfileBinding,
    VerificationProfileReference,
    task_snapshot_revision,
)
from anvil.state.payloads import TaskRevisedPayload
from anvil.state.schema import SCHEMA_VERSION
from anvil.state.snapshot import serialize_state
from anvil.state.sqlite import SqliteBackend
from anvil.task_actions import revise_task, transition_task
from tests.test_attempt_view import _submit
from tests.test_bundle_state import _bundle_payload
from tests.test_project_snapshot import _event, _feature_payload, _task_payload


@pytest.fixture
def revision_backend(approved_backend: SqliteBackend, frozen_clock) -> SqliteBackend:
    approved_backend.append(
        _event(
            "feature.created",
            _feature_payload("F001", "default"),
            kind="feature",
            target="F001",
        )
    )
    approved_backend.append(
        _event(
            "task.created",
            _task_payload("T001", "F001", "default", dependencies=[]),
            kind="task",
            target="T001",
        )
    )
    return approved_backend


def _seed_task(
    backend: SqliteBackend, task_id: str, *, prd_id: str = "default", status: str = "ready"
) -> None:
    payload = _task_payload(task_id, "F001", prd_id, dependencies=[])
    payload["status"] = status
    backend.append(_event("task.created", payload, kind="task", target=task_id))


def test_revise_task_bumps_revision_preserves_proofs_and_digest(
    approved_backend: SqliteBackend,
) -> None:
    approved_backend.append(
        _event(
            "feature.created",
            _feature_payload("F001", "default"),
            kind="feature",
            target="F001",
        )
    )
    custom_verification = Verification(
        commands=["pytest tests/test_keep.py -q"],
        manual_steps=["MANUAL_SECRET"],
        required_proofs=[
            ProofRequirement(
                kind=ProofKind.link,
                link_contains="https://example.test/pr/1",
                label="Verify PR link",
            ),
            ProofRequirement(
                kind=ProofKind.command,
                command="pytest tests/test_keep.py -q",
                passing_exit_codes=[0, 2],
                label="Keep custom exit codes",
            ),
        ],
    )
    payload = _task_payload("T001", "F001", "default", dependencies=[])
    payload["verification"] = custom_verification.model_dump(mode="json")
    approved_backend.append(_event("task.created", payload, kind="task", target="T001"))

    initial = approved_backend.get_task("T001")
    assert initial is not None
    assert initial.revision == 1
    dumped_initial = initial.model_dump(mode="json")
    assert "revision" not in dumped_initial
    initial_digest = task_snapshot_revision(initial)
    assert initial.verification.manual_steps == ["MANUAL_SECRET"]

    updated_v2 = revise_task(
        approved_backend,
        "T001",
        "human",
        expected_revision=initial.revision,
        expected_status=initial.status,
        expected_updated_at=initial.updated_at,
        title="Refined task title",
        description="Updated specification body.",
        priority=TaskPriority.high,
        acceptance_criteria=["Criterion A", "Criterion B"],
        verification_commands=[
            "pytest tests/test_keep.py -q",
            "pytest tests/test_new.py -q",
        ],
        likely_files=["src/a.py", "src/b.py"],
        note="Clarified scope in word processor",
    )
    assert updated_v2.revision == 2
    assert updated_v2.title == "Refined task title"
    assert updated_v2.description == "Updated specification body."
    assert updated_v2.priority == TaskPriority.high
    assert updated_v2.acceptance_criteria == ["Criterion A", "Criterion B"]
    assert updated_v2.verification.commands == [
        "pytest tests/test_keep.py -q",
        "pytest tests/test_new.py -q",
    ]
    assert updated_v2.verification.manual_steps == ["MANUAL_SECRET"]
    proofs = updated_v2.verification.required_proofs
    assert len(proofs) == 3
    assert proofs[0].kind is ProofKind.link
    assert proofs[1].command == "pytest tests/test_keep.py -q"
    assert proofs[1].passing_exit_codes == [0, 2]
    assert proofs[1].label == "Keep custom exit codes"
    assert proofs[2].command == "pytest tests/test_new.py -q"
    assert proofs[2].passing_exit_codes == [0]
    assert updated_v2.likely_files == ["src/a.py", "src/b.py"]
    assert updated_v2.model_dump(mode="json")["revision"] == 2
    assert task_snapshot_revision(updated_v2) != initial_digest

    updated_v3 = revise_task(
        approved_backend,
        "T001",
        "human",
        expected_revision=updated_v2.revision,
        expected_status=updated_v2.status.value,
        expected_updated_at=updated_v2.updated_at,
        title="Refined task title v3",
    )
    assert updated_v3.revision == 3
    assert updated_v3.title == "Refined task title v3"
    assert updated_v3.description == "Updated specification body."
    assert updated_v3.acceptance_criteria == ["Criterion A", "Criterion B"]

    live_snapshot = serialize_state(approved_backend)
    approved_backend.replay_from_empty(approved_backend._events_path)  # noqa: SLF001
    replayed = approved_backend.get_task("T001")
    assert replayed == updated_v3
    assert serialize_state(approved_backend) == live_snapshot


def test_revise_task_cas_conflicts_and_offset_timestamps(
    revision_backend: SqliteBackend, frozen_clock
) -> None:
    t1 = revision_backend.get_task("T001")
    assert t1 is not None
    frozen_clock.advance(seconds=10)
    # Use non-UTC offset (+02:00) representing exact same UTC instant.
    plus_two = t1.updated_at.astimezone(timezone(timedelta(hours=2)))
    v2 = revise_task(
        revision_backend,
        "T001",
        "human",
        expected_revision=t1.revision,
        expected_status=t1.status,
        expected_updated_at=plus_two,
        title="Second revision",
    )
    assert v2.revision == 2
    before_bytes = Path(revision_backend._events_path).read_bytes()  # noqa: SLF001

    # Stale expected_revision, expected_updated_at, expected_status
    for kwargs in (
        {
            "expected_revision": t1.revision,
            "expected_status": v2.status,
            "expected_updated_at": v2.updated_at,
        },
        {
            "expected_revision": v2.revision,
            "expected_status": v2.status,
            "expected_updated_at": t1.updated_at,
        },
        {
            "expected_revision": v2.revision,
            "expected_status": TaskStatus.drafted,
            "expected_updated_at": v2.updated_at,
        },
    ):
        with pytest.raises(EventRejected, match="stale_task"):
            revise_task(revision_backend, "T001", "human", title="Stale", **kwargs)
    assert Path(revision_backend._events_path).read_bytes() == before_bytes  # noqa: SLF001
    assert revision_backend.get_task("T001") == v2

    # Transition bumps updated_at/status while revision stays 2 -> stale timestamp refuses.
    frozen_clock.advance(seconds=10)
    drafted = transition_task(
        revision_backend,
        "T001",
        "backlog",
        "human",
        expected_status=v2.status.value,
        expected_updated_at=v2.updated_at,
    )
    assert drafted.revision == 2
    with pytest.raises(EventRejected, match="stale_task"):
        revise_task(
            revision_backend,
            "T001",
            "human",
            expected_revision=v2.revision,
            expected_status=drafted.status,
            expected_updated_at=v2.updated_at,
            title="Stale after transition",
        )


    # Stale CAS takes precedence over status-refusal if task moved concurrently.
    _seed_task(revision_backend, "T009")
    t9_stale = revision_backend.get_task("T009")
    assert t9_stale is not None
    transition_task(
        revision_backend,
        "T009",
        "close",
        "human",
        expected_status=t9_stale.status.value,
        expected_updated_at=t9_stale.updated_at,
        resolution="cancelled",
        reason="Cancelled concurrently",
    )
    with pytest.raises(EventRejected, match="stale_task"):
        revise_task(
            revision_backend,
            "T009",
            "human",
            expected_revision=t9_stale.revision,
            expected_status=t9_stale.status,
            expected_updated_at=t9_stale.updated_at,
            title="Stale concurrent edit",
        )


def test_revise_task_payload_validation_bounds_and_unicode() -> None:
    now = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
    base = {
        "task_id": "T001",
        "expected_revision": 1,
        "expected_status": "ready",
        "expected_updated_at": now,
        "revision": 2,
    }
    with pytest.raises(ValidationError, match="modify at least one"):
        TaskRevisedPayload.model_validate(base)
    with pytest.raises(ValidationError, match="expected_revision \\+ 1"):
        TaskRevisedPayload.model_validate({**base, "revision": 3, "title": "Ok"})
    with pytest.raises(ValidationError, match="timezone-aware"):
        TaskRevisedPayload.model_validate(
            {**base, "expected_updated_at": datetime(2026, 12, 7, 10, 0), "title": "Ok"}
        )
    with pytest.raises(ValidationError):
        TaskRevisedPayload.model_validate({**base, "expected_revision": 2**63, "title": "Ok"})
    with pytest.raises(ValidationError, match="duplicate"):
        TaskRevisedPayload.model_validate(
            {**base, "verification_commands": ["pytest -q", "pytest -q"]}
        )

    for bad_title in (
        "   ",
        "Bad\nTitle",
        "Bad\x1bTitle",
        "Bad\x85Title",
        "Bad\u202eTitle",
        "Bad\ud800Title",
        "🚀" * 200,  # <= 200 chars, > 512 UTF-8 bytes
    ):
        with pytest.raises(ValidationError):
            TaskRevisedPayload.model_validate({**base, "title": bad_title})

    with pytest.raises(ValidationError, match="UTF-8 bytes"):
        TaskRevisedPayload.model_validate(
            {**base, "verification_commands": ["x" * 4001]}
        )
    with pytest.raises(ValidationError, match="UTF-8 bytes"):
        TaskRevisedPayload.model_validate(
            {**base, "acceptance_criteria": ["y" * 4097]}
        )
    with pytest.raises(ValidationError, match="65536 UTF-8 bytes"):
        TaskRevisedPayload.model_validate(
            {**base, "acceptance_criteria": ["z" * 4000 for _ in range(17)]}
        )
    with pytest.raises(ValidationError):
        TaskRevisedPayload.model_validate(
            {**base, "description": "Valid line\n\twith newline\x1bansi"}
        )


def test_revise_task_custody_and_lifecycle_guards(
    revision_backend: SqliteBackend, frozen_clock
) -> None:
    manager = ClaimManager(
        revision_backend, frozen_clock, actor="agent-alpha", default_lease_minutes=5
    )
    claim = manager.claim("T001")
    claimed = revision_backend.get_task("T001")
    assert claimed is not None

    # Active claim blocks BOTH other actors AND the claim owner.
    for actor in ("other-actor", "agent-alpha"):
        with pytest.raises(EventRejected, match="cannot revise task while claimed"):
            revise_task(
                revision_backend,
                "T001",
                actor,
                expected_revision=claimed.revision,
                expected_status=claimed.status,
                expected_updated_at=claimed.updated_at,
                title="Blocked while claimed",
            )

    # Expired-but-unreaped active claim ALSO remains blocked for all actors.
    frozen_clock.advance(minutes=10)
    for actor in ("other-actor", "agent-alpha"):
        with pytest.raises(EventRejected, match="cannot revise task while claimed"):
            revise_task(
                revision_backend,
                "T001",
                actor,
                expected_revision=claimed.revision,
                expected_status=claimed.status,
                expected_updated_at=claimed.updated_at,
                title="Blocked while expired active claim",
            )

    # Releasing claim returns task to ready and permits revision again.
    manager.release(claim.claim.id, reason="Revising spec first")
    released = revision_backend.get_task("T001")
    assert released is not None and released.status == TaskStatus.ready
    revised = revise_task(
        revision_backend,
        "T001",
        "human",
        expected_revision=released.revision,
        expected_status=released.status,
        expected_updated_at=released.updated_at,
        title="Revised after release",
    )
    assert revised.revision == 2

    # Claim + submit -> needs_review refuses revision.
    claim2 = manager.claim("T001")
    _submit(revision_backend, claim_id=claim2.claim.id)
    under_review = revision_backend.get_task("T001")
    assert under_review is not None and under_review.status == TaskStatus.needs_review
    with pytest.raises(EventRejected, match="under review, or terminal"):
        revise_task(
            revision_backend,
            "T001",
            "human",
            expected_revision=under_review.revision,
            expected_status=under_review.status,
            expected_updated_at=under_review.updated_at,
            title="Edit under review",
        )

    # Terminal closed & done tasks refuse revision.
    _seed_task(revision_backend, "T002")
    t2 = revision_backend.get_task("T002")
    assert t2 is not None
    closed = transition_task(
        revision_backend,
        "T002",
        "close",
        "human",
        expected_status=t2.status.value,
        expected_updated_at=t2.updated_at,
        resolution="cancelled",
        reason="No longer needed",
    )
    with pytest.raises(EventRejected, match="under review, or terminal"):
        revise_task(
            revision_backend,
            "T002",
            "human",
            expected_revision=closed.revision,
            expected_status=closed.status,
            expected_updated_at=closed.updated_at,
            title="Edit closed",
        )

    _seed_task(revision_backend, "T003", status="done")
    t3 = revision_backend.get_task("T003")
    assert t3 is not None
    with pytest.raises(EventRejected, match="under review, or terminal"):
        revise_task(
            revision_backend,
            "T003",
            "human",
            expected_revision=t3.revision,
            expected_status=t3.status,
            expected_updated_at=t3.updated_at,
            title="Edit done",
        )

    # Bundle-owned task refuses inline revision.
    _seed_task(revision_backend, "T004")
    _seed_task(revision_backend, "T005")
    revision_backend.append(
        EventDraft(
            timestamp=frozen_clock.now(),
            actor="human",
            action="bundle.created",
            target_kind="bundle",
            target_id="B001",
            payload_json={
                **_bundle_payload("B001", ["T004"]),
                "prd_id": "default",
                "status": BundleStatus.planned.value,
                "created_at": frozen_clock.now().isoformat(),
                "updated_at": frozen_clock.now().isoformat(),
            },
        )
    )
    t4 = revision_backend.get_task("T004")
    assert t4 is not None
    with pytest.raises(EventRejected, match="non-terminal execution bundle"):
        revise_task(
            revision_backend,
            "T004",
            "human",
            expected_revision=t4.revision,
            expected_status=t4.status,
            expected_updated_at=t4.updated_at,
            title="Edit bundle member",
        )

    # Root-set task refuses inline revision even after release.
    t5 = revision_backend.get_task("T005")
    assert t5 is not None
    fact = RootSetRootFact(
        root_id="app",
        repository_id="app",
        baseline_sha="a" * 40,
        canonical_root="/workspace/app",
        claim_worktree="/workspace/wt-app",
        branch="agent/t005",
        verification_commands=(),
    )
    root_set = RootSetClaimBinding(
        request_id="req-1",
        primary_root_id="app",
        request_digest="b" * 64,
        root_set_digest=hashlib.sha256(
            json.dumps(
                {"primary_root_id": "app", "roots": [fact.model_dump(mode="json")]},
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest(),
        reservation_id="R" + "d" * 32,
        root_facts=(fact,),
    )
    revision_backend._require_conn().execute(  # noqa: SLF001
        """
        INSERT INTO claims
            (id, task_id, claimed_by, claim_type, status, root_set, generation,
             created_at, lease_expires_at, last_heartbeat_at, released_at, release_reason)
        VALUES (?, ?, ?, 'task', 'released', ?, 1, ?, ?, ?, ?, ?)
        """,
        (
            "C-ROOT",
            "T005",
            "root-owner",
            root_set.model_dump_json(),
            frozen_clock.now().isoformat(),
            (frozen_clock.now() + timedelta(hours=1)).isoformat(),
            frozen_clock.now().isoformat(),
            frozen_clock.now().isoformat(),
            "done",
        ),
    )
    revision_backend._require_conn().commit()  # noqa: SLF001
    t5_after = revision_backend.get_task("T005")
    assert t5_after is not None
    with pytest.raises(EventRejected, match="root-set tasks"):
        revise_task(
            revision_backend,
            "T005",
            "human",
            expected_revision=t5_after.revision,
            expected_status=t5_after.status,
            expected_updated_at=t5_after.updated_at,
            title="Edit root-set task",
        )


def test_revise_task_readiness_profile_and_claim_bound_proof_guards(
    revision_backend: SqliteBackend, frozen_clock
) -> None:
    t1 = revision_backend.get_task("T001")
    assert t1 is not None

    # Ready task refuses clearing acceptance_criteria or verification_commands.
    with pytest.raises(EventRejected, match="cannot clear acceptance_criteria"):
        revise_task(
            revision_backend,
            "T001",
            "human",
            expected_revision=t1.revision,
            expected_status=t1.status,
            expected_updated_at=t1.updated_at,
            acceptance_criteria=[],
        )
    with pytest.raises(EventRejected, match="cannot clear verification_commands"):
        revise_task(
            revision_backend,
            "T001",
            "human",
            expected_revision=t1.revision,
            expected_status=t1.status,
            expected_updated_at=t1.updated_at,
            verification_commands=[],
        )

    # Drafted task CAN clear acceptance_criteria / verification_commands.
    frozen_clock.advance(seconds=5)
    drafted = transition_task(
        revision_backend,
        "T001",
        "backlog",
        "human",
        expected_status=t1.status.value,
        expected_updated_at=t1.updated_at,
    )
    cleared = revise_task(
        revision_backend,
        "T001",
        "human",
        expected_revision=drafted.revision,
        expected_status=drafted.status,
        expected_updated_at=drafted.updated_at,
        acceptance_criteria=[],
        verification_commands=[],
    )
    assert cleared.acceptance_criteria == []
    assert cleared.verification.commands == []

    # Profile reference WITHOUT profile_binding still refuses command rewrites.
    _seed_task(revision_backend, "T002")
    ref = VerificationProfileReference(
        name="python-ci", platform="linux", source_sha256="a" * 64
    )
    unmaterialized_profile = Verification(commands=["pytest -q"], profile=ref)
    revision_backend._require_conn().execute(  # noqa: SLF001
        "UPDATE tasks SET verification = ? WHERE id = ?",
        (unmaterialized_profile.model_dump_json(), "T002"),
    )
    revision_backend._require_conn().commit()  # noqa: SLF001
    t2 = revision_backend.get_task("T002")
    assert t2 is not None
    with pytest.raises(EventRejected, match="bound to a profile"):
        revise_task(
            revision_backend,
            "T002",
            "human",
            expected_revision=t2.revision,
            expected_status=t2.status,
            expected_updated_at=t2.updated_at,
            verification_commands=["pytest tests/other.py"],
        )

    # Profile WITH profile_binding also refuses command rewrites.
    _seed_task(revision_backend, "T003")
    contract_sha256 = domain_separated_sha256(
        b"anvil.verification-profile.v1\0",
        {
            "reference": ref.model_dump(mode="json"),
            "source_file_digests": [["pyproject.toml", "c" * 64]],
            "commands": ["pytest -q"],
            "preflight_commands": [],
        },
    )
    bound_verification = Verification(
        commands=["pytest -q"],
        required_proofs=[
            ProofRequirement(
                kind=ProofKind.command,
                command="pytest -q",
                passing_exit_codes=[0],
                label="`pytest -q` exits 0",
            )
        ],
        profile=ref,
        profile_binding=VerificationProfileBinding(
            reference=ref,
            source_file_digests=(("pyproject.toml", "c" * 64),),
            commands=("pytest -q",),
            contract_sha256=contract_sha256,
        ),
    )
    revision_backend._require_conn().execute(  # noqa: SLF001
        "UPDATE tasks SET verification = ? WHERE id = ?",
        (bound_verification.model_dump_json(), "T003"),
    )
    revision_backend._require_conn().commit()  # noqa: SLF001
    t3 = revision_backend.get_task("T003")
    assert t3 is not None
    with pytest.raises(EventRejected, match="bound to a profile"):
        revise_task(
            revision_backend,
            "T003",
            "human",
            expected_revision=t3.revision,
            expected_status=t3.status,
            expected_updated_at=t3.updated_at,
            verification_commands=["pytest tests/other.py"],
        )

    # Claim-bound ProofRequirement cannot be dropped even when an unbound proof shares the command.
    _seed_task(revision_backend, "T004")
    claim_bound = Verification(
        commands=["pytest -q"],
        required_proofs=[
            ProofRequirement(
                kind=ProofKind.command,
                command="pytest -q",
                passing_exit_codes=[0],
                label="`pytest -q` exits 0",
                claim="core-tests",
            ),
            ProofRequirement(
                kind=ProofKind.command,
                command="pytest -q",
                passing_exit_codes=[0, 5],
                label="Duplicate unbound proof",
            ),
        ],
    )
    revision_backend._require_conn().execute(  # noqa: SLF001
        "UPDATE tasks SET verification = ? WHERE id = ?",
        (claim_bound.model_dump_json(), "T004"),
    )
    revision_backend._require_conn().commit()  # noqa: SLF001
    t4 = revision_backend.get_task("T004")
    assert t4 is not None
    with pytest.raises(EventRejected, match="bound to a task claim"):
        revise_task(
            revision_backend,
            "T004",
            "human",
            expected_revision=t4.revision,
            expected_status=t4.status,
            expected_updated_at=t4.updated_at,
            verification_commands=["pytest tests/other.py"],
        )

    # Keeping the command preserves BOTH ProofRequirement entries rather than overwriting.
    t4_revised = revise_task(
        revision_backend,
        "T004",
        "human",
        expected_revision=t4.revision,
        expected_status=t4.status,
        expected_updated_at=t4.updated_at,
        verification_commands=["pytest -q", "pytest tests/other.py"],
    )
    kept_pytest = [
        p for p in t4_revised.verification.required_proofs if p.command == "pytest -q"
    ]
    assert len(kept_pytest) == 2
    assert kept_pytest[0].claim == "core-tests"
    assert kept_pytest[1].passing_exit_codes == [0, 5]

    # Revising task past MAX_CLAIM_COMMAND_PROOF_ARTIFACT_BYTES fails closed.
    oversized_files = [f"src/module_{i:03d}/{'x' * 2900}.py" for i in range(100)]
    with pytest.raises(EventRejected, match="snapshot limit"):
        revise_task(
            revision_backend,
            "T004",
            "human",
            expected_revision=t4_revised.revision,
            expected_status=t4_revised.status,
            expected_updated_at=t4_revised.updated_at,
            likely_files=oversized_files,
        )


def test_revise_task_actor_error_divergent_replay_and_post_append_abort(
    revision_backend: SqliteBackend, frozen_clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    t1 = revision_backend.get_task("T001")
    assert t1 is not None

    # Invalid / non-canonical actor converts to EventRejected instead of ActorIdentityError.
    with pytest.raises(EventRejected, match="actor"):
        revision_backend.append(
            EventDraft(
                timestamp=frozen_clock.now(),
                actor="bad\u202eactor",
                action="task.revised",
                target_kind="task",
                target_id="T001",
                payload_json={
                    "task_id": "T001",
                    "expected_revision": t1.revision,
                    "expected_status": t1.status.value,
                    "expected_updated_at": t1.updated_at.isoformat(),
                    "revision": 2,
                    "title": "Bad actor",
                },
            )
        )

    # revise_task helper normalizes bad actor, payload errors, and invalid revision types.
    with pytest.raises(EventRejected, match="task revision invalid"):
        revise_task(
            revision_backend,
            "T001",
            "bad\u202eactor",
            expected_revision=t1.revision,
            expected_status=t1.status,
            expected_updated_at=t1.updated_at,
            title="Bad helper actor",
        )
    with pytest.raises(EventRejected, match="task revision invalid"):
        revise_task(
            revision_backend,
            "T001",
            "human",
            expected_revision=None,  # type: ignore[arg-type]
            expected_status=t1.status,
            expected_updated_at=t1.updated_at,
            title="Bad revision type",
        )

    # New task via task.created with revision > 1 is rejected.
    new_task = _task_payload("T099", "F001", "default", dependencies=[])
    new_task["revision"] = 2
    with pytest.raises(EventRejected, match="invalid initial or mismatched task revision"):
        revision_backend.append(
            _event("task.created", new_task, kind="task", target="T099")
        )

    # Divergent replay: append a stale/refused task.revised directly to events.jsonl
    # and verify replay skips it without failing or mutating T001.
    v2 = revise_task(
        revision_backend,
        "T001",
        "human",
        expected_revision=t1.revision,
        expected_status=t1.status,
        expected_updated_at=t1.updated_at,
        title="Winning revision",
    )
    events_path = Path(revision_backend._events_path)  # noqa: SLF001
    divergent_event = {
        "id": "E999999",
        "timestamp": (frozen_clock.now() + timedelta(seconds=1)).isoformat(),
        "actor": "human",
        "action": "task.revised",
        "target_kind": "task",
        "target_id": "T001",
        "payload_json": {
            "task_id": "T001",
            "expected_revision": 1,
            "expected_status": "ready",
            "expected_updated_at": t1.updated_at.isoformat(),
            "revision": 2,
            "title": "Stale divergent revision",
        },
    }
    with events_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(divergent_event) + "\n")
    revision_backend.replay_from_empty(events_path)
    assert revision_backend.get_task("T001") == v2

    # Post-append missing task reports TransactionAborted.
    monkeypatch.setattr(revision_backend, "get_task", lambda _tid: None)
    with pytest.raises(TransactionAborted, match="may already be durable"):
        revise_task(
            revision_backend,
            "T001",
            "human",
            expected_revision=v2.revision,
            expected_status=v2.status,
            expected_updated_at=v2.updated_at,
            title="Post append disappear",
        )


def test_attempt_view_and_cross_prd_plan_preserve_task_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from anvil.cli._helpers import _open_backend, _resolve_state_dir
    from tests.test_schema_version import _invoke

    monkeypatch.chdir(tmp_path)
    assert _invoke(tmp_path, ["init", "--name", "CrossPRD"]).exit_code == 0
    state_dir = _resolve_state_dir(tmp_path)
    (state_dir / "prds").mkdir(exist_ok=True)
    (state_dir / "prds" / "alpha.md").write_text(
        "# Project: Alpha\n\n## Summary\n\nAlpha.\n\n## Goals\n\n- G1.\n\n"
        "## Requirements\n\n- R001: Alpha req.\n\n"
        "## Features\n\n### F001: Alpha F1\n\n**Requirements:** R001\n\n"
        "## Tasks\n\n### T001: Alpha task\n\n**Feature:** F001\n**Likely files:** src/shared.py\n\n"
        "Body.\n\n**Acceptance criteria:**\n\n- Ok.\n\n**Verification:**\n\n- `echo ok`\n",
        encoding="utf-8",
    )
    (state_dir / "prds" / "beta.md").write_text(
        "# Project: Beta\n\n## Summary\n\nBeta.\n\n## Goals\n\n- G1.\n\n"
        "## Requirements\n\n- R001: Beta req.\n\n"
        "## Features\n\n### F001: Beta F1\n\n**Requirements:** R001\n\n"
        "## Tasks\n\n### T001: Beta task\n\n**Feature:** F001\n**Likely files:** src/shared.py\n\n"
        "Body.\n\n**Acceptance criteria:**\n\n- Ok.\n\n**Verification:**\n\n- `echo ok`\n",
        encoding="utf-8",
    )
    for cmd in (
        ["prd", "parse", "--prd", "alpha"],
        ["prd", "review", "--prd", "alpha"],
        ["prd", "review", "--prd", "alpha", "--approve"],
        ["plan", "--prd", "alpha", "--no-llm"],
        ["review", "tasks", "--prd", "alpha"],
    ):
        assert _invoke(tmp_path, cmd).exit_code == 0, cmd

    backend = _open_backend(state_dir, project_root=tmp_path)
    try:
        alpha_t1 = backend.get_task("alpha:T001")
        assert alpha_t1 is not None
        revised = revise_task(
            backend,
            "alpha:T001",
            "human",
            expected_revision=alpha_t1.revision,
            expected_status=alpha_t1.status,
            expected_updated_at=alpha_t1.updated_at,
            title="Alpha revised v2",
        )
        assert revised.revision == 2
    finally:
        backend.close()

    # Claim alpha:T001 (non-git) without attestation_context so attempt_view computes
    # proof_attribution.task_revision directly from hydrated typed_task.
    assert _invoke(tmp_path, ["claim", "alpha:T001", "--prd", "alpha", "--actor", "human"]).exit_code == 0

    backend = _open_backend(state_dir, project_root=tmp_path)
    try:
        claimed_alpha_t1 = backend.get_task("alpha:T001")
        assert claimed_alpha_t1 is not None
        expected_digest = task_snapshot_revision(claimed_alpha_t1)
    finally:
        backend.close()

    # Attempt view must hydrate revision == 2 and compute identical snapshot digest.
    attempt = read_attempt_view(state_dir, "alpha:T001", prd_id="alpha")
    assert attempt["task"]["revision"] == 2
    assert attempt["current"]["claim"]["proof_attribution"]["task_revision"] == expected_digest

    # Planning Beta touches alpha:T001 via conflict_groups cross-PRD upsert; must not crash
    # and must preserve alpha:T001's revision == 2.
    for cmd in (
        ["prd", "parse", "--prd", "beta"],
        ["prd", "review", "--prd", "beta"],
        ["prd", "review", "--prd", "beta", "--approve"],
        ["plan", "--prd", "beta", "--no-llm"],
    ):
        res = _invoke(tmp_path, cmd)
        assert res.exit_code == 0, f"{cmd}: {res.output}"

    backend = _open_backend(state_dir, project_root=tmp_path)
    try:
        after = backend.get_task("alpha:T001")
        assert after is not None and after.revision == 2
    finally:
        backend.close()


def test_v27_migration_multi_task_backfill_and_idempotent_column(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    events_path = tmp_path / "events.jsonl"
    backend = SqliteBackend(
        db_path=str(db_path),
        events_path=str(events_path),
        clock=SystemClock(),
        project_root=str(tmp_path),
    )
    backend.initialize()
    backend.append(
        _event(
            "project.created",
            {
                "id": "p1",
                "name": "P1",
                "description": "",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
            },
            kind="project",
            target="p1",
        )
    )
    backend.append(
        _event("feature.created", _feature_payload("F001", "default"), kind="feature", target="F001")
    )
    _seed_task(backend, "T001")
    _seed_task(backend, "T002")
    backend.close()

    # Simulate v27 database with missing column first.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("ALTER TABLE tasks DROP COLUMN revision")
        conn.execute("PRAGMA user_version = 27")
        conn.commit()
    finally:
        conn.close()

    migrated = SqliteBackend(
        db_path=str(db_path),
        events_path=str(events_path),
        clock=SystemClock(),
        project_root=str(tmp_path),
    )
    migrated.initialize()
    try:
        assert migrated.get_schema_version() == SCHEMA_VERSION == 28
        for tid in ("T001", "T002"):
            t = migrated.get_task(tid)
            assert t is not None and t.revision == 1
        # CHECK (revision >= 1) rejects 0.
        with pytest.raises(sqlite3.IntegrityError):
            migrated._require_conn().execute(  # noqa: SLF001
                "UPDATE tasks SET revision = 0 WHERE id = 'T001'"
            )
    finally:
        migrated.close()

    # Simulate crashed migration where column exists while user_version is still 27.
    conn2 = sqlite3.connect(db_path)
    try:
        conn2.execute("PRAGMA user_version = 27")
        conn2.commit()
    finally:
        conn2.close()
    idempotent = SqliteBackend(
        db_path=str(db_path),
        events_path=str(events_path),
        clock=SystemClock(),
        project_root=str(tmp_path),
    )
    idempotent.initialize()
    try:
        assert idempotent.get_schema_version() == SCHEMA_VERSION == 28
        t1 = idempotent.get_task("T001")
        assert t1 is not None and t1.revision == 1
        revised = revise_task(
            idempotent,
            "T001",
            "human",
            expected_revision=t1.revision,
            expected_status=t1.status,
            expected_updated_at=t1.updated_at,
            title="Migrated and revised",
        )
        assert revised.revision == 2
    finally:
        idempotent.close()
