"""CAS task.revised specification revisions, custody guards, migration, and replay."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from anvil.claims.manager import ClaimManager
from anvil.clock import SystemClock
from anvil.state.backend import EventRejected
from anvil.state.hashing import domain_separated_sha256
from anvil.state.models import (
    ProofKind,
    ProofRequirement,
    TaskPriority,
    TaskStatus,
    Verification,
    VerificationProfileBinding,
    VerificationProfileReference,
    task_snapshot_revision,
)
from anvil.state.schema import SCHEMA_VERSION
from anvil.state.sqlite import SqliteBackend
from anvil.task_actions import revise_task, transition_task
from tests.test_attempt_view import _submit
from tests.test_project_snapshot import _event, _feature_payload, _task_payload


@pytest.fixture
def revision_backend(approved_backend, frozen_clock):
    frozen_clock.advance(seconds=(datetime.now(UTC) - frozen_clock.now()).total_seconds())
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


def test_revise_task_bumps_revision_and_preserves_backward_compat_digest(
    revision_backend: SqliteBackend,
) -> None:
    initial = revision_backend.get_task("T001")
    assert initial is not None
    assert initial.revision == 1
    dumped_initial = initial.model_dump(mode="json")
    assert "revision" not in dumped_initial
    initial_digest = task_snapshot_revision(initial)

    # Confirm existing manual_steps survives verification_commands edits.
    assert initial.verification.manual_steps == ["MANUAL_SECRET"]
    updated_v2 = revise_task(
        revision_backend,
        "T001",
        "human",
        expected_revision=initial.revision,
        expected_status=initial.status.value,
        expected_updated_at=initial.updated_at,
        title="Refined task title",
        description="Updated specification body.",
        priority=TaskPriority.high,
        acceptance_criteria=["Criterion A", "Criterion B"],
        verification_commands=["pytest tests/test_a.py -q"],
        likely_files=["src/a.py", "src/b.py"],
        note="Clarified scope in word processor",
    )
    assert updated_v2.revision == 2
    assert updated_v2.title == "Refined task title"
    assert updated_v2.description == "Updated specification body."
    assert updated_v2.priority == TaskPriority.high
    assert updated_v2.acceptance_criteria == ["Criterion A", "Criterion B"]
    assert updated_v2.verification.commands == ["pytest tests/test_a.py -q"]
    assert updated_v2.verification.manual_steps == ["MANUAL_SECRET"]
    assert len(updated_v2.verification.required_proofs) == 1
    assert updated_v2.verification.required_proofs[0].kind is ProofKind.command
    assert updated_v2.verification.required_proofs[0].command == "pytest tests/test_a.py -q"
    assert updated_v2.likely_files == ["src/a.py", "src/b.py"]
    assert updated_v2.model_dump(mode="json")["revision"] == 2
    assert task_snapshot_revision(updated_v2) != initial_digest

    # Subsequent revision updates only specified fields and bumps to revision 3.
    updated_v3 = revise_task(
        revision_backend,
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

    # Replay from empty reproduces identical revision and fields.
    revision_backend.replay_from_empty(revision_backend._events_path)  # noqa: SLF001
    replayed = revision_backend.get_task("T001")
    assert replayed == updated_v3
    assert initial_digest != task_snapshot_revision(replayed)


def test_revise_task_cas_conflicts_and_empty_payload_refuse(
    revision_backend: SqliteBackend,
) -> None:
    t1 = revision_backend.get_task("T001")
    assert t1 is not None
    v2 = revise_task(
        revision_backend,
        "T001",
        "human",
        expected_revision=t1.revision,
        expected_status=t1.status.value,
        expected_updated_at=t1.updated_at,
        title="Second revision",
    )
    before_bytes = Path(revision_backend._events_path).read_bytes()  # noqa: SLF001

    # Stale expected_revision
    with pytest.raises(EventRejected, match="stale_task"):
        revise_task(
            revision_backend,
            "T001",
            "human",
            expected_revision=t1.revision,
            expected_status=v2.status.value,
            expected_updated_at=v2.updated_at,
            title="Stale revision write",
        )
    # Stale expected_updated_at
    with pytest.raises(EventRejected, match="stale_task"):
        revise_task(
            revision_backend,
            "T001",
            "human",
            expected_revision=v2.revision,
            expected_status=v2.status.value,
            expected_updated_at=t1.updated_at,
            title="Stale timestamp write",
        )
    # Stale expected_status
    with pytest.raises(EventRejected, match="stale_task"):
        revise_task(
            revision_backend,
            "T001",
            "human",
            expected_revision=v2.revision,
            expected_status="drafted",
            expected_updated_at=v2.updated_at,
            title="Stale status write",
        )
    # No-op revision rejected
    with pytest.raises(ValidationError, match="modify at least one"):
        revise_task(
            revision_backend,
            "T001",
            "human",
            expected_revision=v2.revision,
            expected_status=v2.status.value,
            expected_updated_at=v2.updated_at,
        )
    assert Path(revision_backend._events_path).read_bytes() == before_bytes  # noqa: SLF001


def test_revise_task_respects_custody_and_review_terminal_gates(
    revision_backend: SqliteBackend, frozen_clock
) -> None:
    manager = ClaimManager(revision_backend, frozen_clock, actor="agent-alpha")
    claim = manager.claim("T001")
    claimed = revision_backend.get_task("T001")
    assert claimed is not None

    # Another actor cannot revise while actively claimed by agent-alpha.
    with pytest.raises(EventRejected, match="actively claimed"):
        revise_task(
            revision_backend,
            "T001",
            "other-actor",
            expected_revision=claimed.revision,
            expected_status=claimed.status.value,
            expected_updated_at=claimed.updated_at,
            title="Hijack attempt",
        )

    # Same claiming actor can revise while claimed.
    owner_revised = revise_task(
        revision_backend,
        "T001",
        "agent-alpha",
        expected_revision=claimed.revision,
        expected_status=claimed.status.value,
        expected_updated_at=claimed.updated_at,
        description="Refined by claim owner",
    )
    assert owner_revised.revision == 2

    # Once evidence is submitted (needs_review), inline revision is refused.
    _submit(revision_backend, claim_id=claim.claim.id)
    under_review = revision_backend.get_task("T001")
    assert under_review is not None
    assert under_review.status == TaskStatus.needs_review
    with pytest.raises(EventRejected, match="under review or terminal"):
        revise_task(
            revision_backend,
            "T001",
            "agent-alpha",
            expected_revision=under_review.revision,
            expected_status=under_review.status.value,
            expected_updated_at=under_review.updated_at,
            title="Post-submission spec edit",
        )

    # Terminal tasks (e.g. closed) refuse inline revision.
    revision_backend.append(
        _event(
            "task.created",
            _task_payload("T002", "F001", "default", dependencies=[]),
            kind="task",
            target="T002",
        )
    )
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
    with pytest.raises(EventRejected, match="under review or terminal"):
        revise_task(
            revision_backend,
            "T002",
            "human",
            expected_revision=closed.revision,
            expected_status=closed.status.value,
            expected_updated_at=closed.updated_at,
            title="Edit closed task",
        )


def test_revise_task_preserves_profile_binding_guard(
    revision_backend: SqliteBackend,
) -> None:
    # Bind a verification profile directly on a task row and verify commands cannot be rewritten.
    task = revision_backend.get_task("T001")
    assert task is not None
    ref = VerificationProfileReference(
        name="python-ci", platform="linux", source_sha256="a" * 64
    )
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
        (bound_verification.model_dump_json(), "T001"),
    )
    revision_backend._require_conn().commit()  # noqa: SLF001

    with pytest.raises(EventRejected, match="bound to a profile"):
        revise_task(
            revision_backend,
            "T001",
            "human",
            expected_revision=task.revision,
            expected_status=task.status.value,
            expected_updated_at=task.updated_at,
            verification_commands=["pytest tests/other.py"],
        )


def test_v27_migration_adds_task_revision_and_allows_revise(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    events_path = tmp_path / "events.jsonl"
    backend = SqliteBackend(
        db_path=str(db_path),
        events_path=str(events_path),
        clock=SystemClock(),
        project_root=str(tmp_path),
    )
    backend.initialize()
    backend.append(_event("project.created", {"id": "p1", "name": "P1", "description": "", "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"}, kind="project", target="p1"))
    backend.append(_event("feature.created", _feature_payload("F001", "default"), kind="feature", target="F001"))
    backend.append(_event("task.created", _task_payload("T001", "F001", "default", dependencies=[]), kind="task", target="T001"))
    backend.close()

    # Downgrade schema in-place to simulate v27 database before migration.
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
        columns = {
            row[1]
            for row in migrated._require_conn().execute("PRAGMA table_info(tasks)")  # noqa: SLF001
        }
        assert "revision" in columns
        t = migrated.get_task("T001")
        assert t is not None and t.revision == 1
        revised = revise_task(
            migrated,
            "T001",
            "human",
            expected_revision=t.revision,
            expected_status=t.status.value,
            expected_updated_at=t.updated_at,
            title="Migrated and revised",
        )
        assert revised.revision == 2
        assert revised.title == "Migrated and revised"
    finally:
        migrated.close()
