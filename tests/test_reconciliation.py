"""Tests for anvil.sync.reconciliation — Phase 8 Task 5.

Coverage strategy: real local git tmpdirs (no mocks for git), real
SqliteBackend (no in-memory stub), so every test exercises the actual
subprocess + SQLite paths the engine uses in production. Each mutating test
gets a physical copy of a committed session template, preserving isolation
without repeating Git initialization and commit setup.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from anvil.clock import FrozenClock
from anvil.state.models import EventDraft, SyncMapping
from anvil.state.sqlite import SqliteBackend
from anvil.sync.reconciliation import (
    LOCAL_DRIFT_KINDS,
    Discrepancy,
    DiscrepancyKind,
    FixAction,
    ReconciliationEngine,
    ReconciliationReport,
    Severity,
)

# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------

_T0 = datetime(2026, 5, 25, 12, 0, 0, tzinfo=UTC)
GitRepoFactory = Callable[[Path], Path]


def _make_clock(dt: datetime = _T0) -> FrozenClock:
    return FrozenClock(dt)


def _make_backend(state_dir: Path, clock: FrozenClock | None = None) -> SqliteBackend:
    if clock is None:
        clock = _make_clock()
    db_path = str(state_dir / "state.db")
    events_path = str(state_dir / "events.jsonl")
    Path(events_path).touch()
    b = SqliteBackend(db_path=db_path, events_path=events_path, clock=clock)
    b.initialize()
    return b


def _git(cwd: Path, *args: str) -> None:
    """Run a git command, raising on non-zero. Stderr captured for debug."""
    r = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=10,
    )
    if r.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed in {cwd}: {r.stderr or r.stdout}"
        )


def _make_event(
    action: str,
    payload: dict[str, Any],
    *,
    event_id: str = "unused",
    target_kind: str,
    target_id: str,
    now: datetime = _T0,
    actor: str = "test",
) -> EventDraft:
    """Return an EventDraft (SL1-RR-1: id is assigned by backend, event_id ignored)."""
    return EventDraft(
        timestamp=now,
        actor=actor,
        action=action,
        target_kind=target_kind,
        target_id=target_id,
        payload_json=payload,
    )


def _make_task_payload(
    *,
    task_id: str = "T001",
    feature_id: str = "F001",
    title: str = "Test Task",
    status: str = "ready",
    prd_id: str = "default",
    now: datetime = _T0,
) -> dict[str, Any]:
    return {
        "id": task_id,
        "feature_id": feature_id,
        "prd_id": prd_id,
        "title": title,
        "description": "",
        "status": status,
        "priority": "medium",
        "dependencies": [],
        "conflict_groups": [],
        "scores": {},
        "acceptance_criteria": ["ok"],
        "implementation_notes": [],
        "verification": {
            "commands": ["pytest"],
            "manual_steps": [],
            "required_evidence": [],
        },
        "likely_files": [],
        "parent_task_id": None,
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }


def _setup_project(b: SqliteBackend, now: datetime = _T0) -> None:
    """Seed project + state.initialized so FK constraints are satisfied."""
    b.append(_make_event(
        "project.created",
        {
            "id": "proj-1",
            "name": "Test",
            "description": "",
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        },
        event_id="E000001",
        target_kind="project",
        target_id="proj-1",
        now=now,
    ))
    b.append(_make_event(
        "state.initialized", {},
        event_id="E000002", target_kind="project", target_id="proj-1",
        now=now,
    ))


def _setup_task(
    b: SqliteBackend,
    *,
    task_id: str = "T001",
    feature_id: str = "F001",
    status: str = "ready",
    prd_id: str = "default",
    base_event_id: int = 3,
) -> None:
    """Create a feature + a task in the given status.

    ``prd_id`` (v0.3 multi-PRD) stamps BOTH the feature and the task with the
    owning PRD: a task's ``prd_id`` must match its feature's, so they are seeded
    together. Defaults to ``'default'`` for the single-PRD case.
    """
    b.append(_make_event(
        "feature.created",
        {
            "id": feature_id, "prd_id": prd_id, "title": "F", "description": "",
            "status": "proposed", "requirements": [], "tasks": [],
        },
        event_id=f"E{base_event_id:06d}",
        target_kind="feature", target_id=feature_id,
    ))
    b.append(_make_event(
        "task.created",
        _make_task_payload(
            task_id=task_id, feature_id=feature_id, status=status, prd_id=prd_id,
        ),
        event_id=f"E{base_event_id + 1:06d}",
        target_kind="task", target_id=task_id,
    ))


def _create_active_claim(
    b: SqliteBackend,
    *,
    claim_id: str = "C001",
    task_id: str = "T001",
    lease_expires_at: datetime | None = None,
    base_event_id: int = 5,
    now: datetime = _T0,
) -> None:
    """Insert a claim.created event whose task must be in 'ready' state."""
    if lease_expires_at is None:
        lease_expires_at = now + timedelta(hours=1)
    b.append(_make_event(
        "claim.created",
        {
            "id": claim_id,
            "task_id": task_id,
            "claimed_by": "agent-test",
            "claim_type": "task",
            "status": "active",
            "branch": None,
            "worktree_path": None,
            "expected_files": [],
            "created_at": now.isoformat(),
            "lease_expires_at": lease_expires_at.isoformat(),
            "last_heartbeat_at": now.isoformat(),
        },
        event_id=f"E{base_event_id:06d}",
        target_kind="claim", target_id=claim_id,
    ))


# ---------------------------------------------------------------------------
# Empty-project scan
# ---------------------------------------------------------------------------


class TestEmptyProject:
    """A fresh project with nothing in it produces an empty report."""

    @pytest.mark.slow
    def test_empty_project_returns_empty_report(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory
    ) -> None:
        git_repo_factory(tmp_path)
        b = _make_backend(tmp_path)
        try:
            engine = ReconciliationEngine(
                b, state_dir=tmp_path, clock=_make_clock(),
            )
            report = engine.scan()
            assert report.discrepancies == []
            assert report.summary == {}
            assert report.scanned_at == _T0
        finally:
            b.close()

    def test_no_git_no_packets_dir_still_works(self, tmp_path: Path) -> None:
        """Engine survives when there's no git repo and no packets dir."""
        # No _init_git_repo, no packets dir.
        b = _make_backend(tmp_path)
        try:
            engine = ReconciliationEngine(
                b, state_dir=tmp_path, clock=_make_clock(),
            )
            report = engine.scan()
            assert report.discrepancies == []
        finally:
            b.close()


# ---------------------------------------------------------------------------
# Check 1 — orphan_branch
# ---------------------------------------------------------------------------


@pytest.mark.slow
class TestOrphanBranch:
    """``agent/t*-*`` branches whose task id is not in the SQLite store."""

    def test_orphan_branch_detected_when_present(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory
    ) -> None:
        git_repo_factory(tmp_path)
        # Create an agent branch that does NOT correspond to any task.
        _git(tmp_path, "branch", "agent/t099-orphaned")
        b = _make_backend(tmp_path)
        try:
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            kinds = [d.kind for d in report.discrepancies]
            assert DiscrepancyKind.orphan_branch in kinds
            d = next(d for d in report.discrepancies
                     if d.kind == DiscrepancyKind.orphan_branch)
            assert d.target_id == "agent/t099-orphaned"
            assert d.severity == Severity.warning
            assert d.suggested_fix == "git branch -D agent/t099-orphaned"
            assert d.payload["task_id"] == "T099"
            assert d.target_kind == "branch"
        finally:
            b.close()

    def test_orphan_branch_not_detected_when_task_exists(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory,
    ) -> None:
        git_repo_factory(tmp_path)
        _git(tmp_path, "branch", "agent/t001-my-task")
        b = _make_backend(tmp_path)
        try:
            _setup_project(b)
            _setup_task(b, task_id="T001")
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            orphans = [d for d in report.discrepancies
                       if d.kind == DiscrepancyKind.orphan_branch]
            assert orphans == []
        finally:
            b.close()

    def test_non_agent_branches_ignored(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory
    ) -> None:
        """``main``, ``feature/foo``, ``release/v1`` are never orphan_branch."""
        git_repo_factory(tmp_path)
        _git(tmp_path, "branch", "feature/random")
        _git(tmp_path, "branch", "release/v1")
        b = _make_backend(tmp_path)
        try:
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.orphan_branch] == []
        finally:
            b.close()

    def test_orphan_branch_fix_remediates(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory
    ) -> None:
        git_repo_factory(tmp_path)
        _git(tmp_path, "branch", "agent/t099-bye")
        b = _make_backend(tmp_path)
        try:
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            assert any(d.kind == DiscrepancyKind.orphan_branch
                       for d in report.discrepancies)
            actions = engine.fix(report, dry_run=False)
            applied = [a for a in actions
                       if a.kind == DiscrepancyKind.orphan_branch]
            assert applied and all(a.result == "applied" for a in applied)
            # Second scan returns no orphan_branch.
            report2 = engine.scan()
            assert [d for d in report2.discrepancies
                    if d.kind == DiscrepancyKind.orphan_branch] == []
        finally:
            b.close()


# ---------------------------------------------------------------------------
# Check 2 — orphan_packet
# ---------------------------------------------------------------------------


class TestOrphanPacket:
    """``.anvil/packets/*.md`` for task ids not in SQLite."""

    def _packet_dir(self, root: Path) -> Path:
        d = root / ".anvil" / "packets"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def test_orphan_packet_detected_when_present(self, tmp_path: Path) -> None:
        pdir = self._packet_dir(tmp_path)
        (pdir / "T099.md").write_text("# Orphan packet\n")
        b = _make_backend(tmp_path)
        try:
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            orphans = [d for d in report.discrepancies
                       if d.kind == DiscrepancyKind.orphan_packet]
            assert len(orphans) == 1
            assert orphans[0].severity == Severity.info
            assert "T099" in orphans[0].payload["task_id"]
            assert orphans[0].suggested_fix.startswith("rm ")
        finally:
            b.close()

    def test_orphan_packet_not_detected_when_task_exists(
        self, tmp_path: Path,
    ) -> None:
        pdir = self._packet_dir(tmp_path)
        (pdir / "T001.md").write_text("# Hello\n")
        b = _make_backend(tmp_path)
        try:
            _setup_project(b)
            _setup_task(b, task_id="T001")
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.orphan_packet] == []
        finally:
            b.close()

    def test_sanitized_namespaced_packet_not_orphan(
        self, tmp_path: Path,
    ) -> None:
        """#105: a namespaced task's packet is written under its path-safe name
        (``advise-and-defer-T005.md``), so reconciliation must map the stem back
        to the raw id ``advise-and-defer:T005`` and NOT flag it for ``rm``."""
        pdir = self._packet_dir(tmp_path)
        (pdir / "advise-and-defer-T005.md").write_text("# packet\n")
        b = _make_backend(tmp_path)
        try:
            _setup_project(b)
            _setup_task(
                b, task_id="advise-and-defer:T005", prd_id="advise-and-defer",
            )
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.orphan_packet] == []
        finally:
            b.close()

    def test_non_md_files_ignored(self, tmp_path: Path) -> None:
        """README.txt and .DS_Store in packets/ are never orphans."""
        pdir = self._packet_dir(tmp_path)
        (pdir / "README.txt").write_text("notes\n")
        (pdir / ".DS_Store").write_bytes(b"\x00")
        b = _make_backend(tmp_path)
        try:
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.orphan_packet] == []
        finally:
            b.close()

    def test_orphan_packet_fix_remediates(self, tmp_path: Path) -> None:
        pdir = self._packet_dir(tmp_path)
        path = pdir / "T099.md"
        path.write_text("# bye\n")
        b = _make_backend(tmp_path)
        try:
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            actions = engine.fix(report, dry_run=False)
            assert any(a.result == "applied" for a in actions)
            assert not path.exists()
            assert [d for d in engine.scan().discrepancies
                    if d.kind == DiscrepancyKind.orphan_packet] == []
        finally:
            b.close()

    def test_orphan_packet_detected_when_state_dir_is_dot_fakoli(
        self, tmp_path: Path,
    ) -> None:
        """MUST-FIX 2: when ``state_dir`` IS the ``.anvil/`` dir (the
        CLI's convention), packets at ``.anvil/packets/*.md`` must still
        resolve. The old hardcoded ``state_dir / ".anvil" / "packets"``
        looked at ``.anvil/.anvil/packets`` and never fired."""
        state_dir = tmp_path / ".anvil"
        pdir = state_dir / "packets"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "T099.md").write_text("# Orphan packet\n")
        b = _make_backend(state_dir)
        try:
            engine = ReconciliationEngine(
                b, state_dir=state_dir, clock=_make_clock(),
            )
            report = engine.scan()
            orphans = [d for d in report.discrepancies
                       if d.kind == DiscrepancyKind.orphan_packet]
            assert len(orphans) == 1
            assert orphans[0].payload["task_id"] == "T099"
        finally:
            b.close()


# ---------------------------------------------------------------------------
# Check 3 — orphan_worktree
# ---------------------------------------------------------------------------


@pytest.mark.slow
class TestOrphanWorktree:
    """Worktrees pointing at ``agent/t*-*`` branches whose task/claim is gone."""

    def _add_worktree(self, repo: Path, branch: str, name: str) -> Path:
        """Create ``branch`` and add a worktree at ``repo.parent/name``."""
        _git(repo, "branch", branch)
        wt_path = repo.parent / name
        _git(repo, "worktree", "add", str(wt_path), branch)
        return wt_path

    def _record_released_isolated_claim(
        self,
        b: SqliteBackend,
        wt_path: Path,
        *,
        task_id: str = "T099",
        claim_id: str = "C099",
        branch: str = "agent/t099-bye",
        feature_id: str = "F099",
        base_event_id: int = 3,
    ) -> None:
        """Record a released isolated claim pointing at ``wt_path``."""
        _setup_project(b)
        _setup_task(
            b,
            task_id=task_id,
            feature_id=feature_id,
            status="ready",
            base_event_id=base_event_id,
        )
        b.append(_make_event(
            "claim.created",
            {
                "id": claim_id,
                "task_id": task_id,
                "claimed_by": "agent-test",
                "claim_type": "task",
                "status": "active",
                "branch": branch,
                "worktree_path": str(wt_path),
                "expected_files": [],
                "created_at": _T0.isoformat(),
                "lease_expires_at": (_T0 + timedelta(hours=1)).isoformat(),
                "last_heartbeat_at": _T0.isoformat(),
            },
            target_kind="claim",
            target_id=claim_id,
        ))
        b.append(_make_event(
            "claim.released",
            {
                "claim_id": claim_id,
                "released_by": "agent-test",
                "release_reason": "done",
            },
            target_kind="claim",
            target_id=claim_id,
            now=_T0 + timedelta(minutes=1),
            actor="agent-test",
        ))

    def test_orphan_worktree_detected_when_present(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory
    ) -> None:
        repo = tmp_path / "repo"
        git_repo_factory(repo)
        wt = self._add_worktree(repo, "agent/t099-bye", "wt-t099")
        b = _make_backend(repo)
        try:
            self._record_released_isolated_claim(b, wt)
            engine = ReconciliationEngine(b, state_dir=repo, clock=_make_clock())
            report = engine.scan()
            orphans = [d for d in report.discrepancies
                       if d.kind == DiscrepancyKind.orphan_worktree]
            assert orphans, "expected orphan_worktree to be detected"
            d = orphans[0]
            assert d.severity == Severity.warning
            assert Path(d.payload["path"]) == wt
            assert d.suggested_fix == f"git worktree remove {d.payload['path']}"
            assert d.payload["task_id"] == "T099"
        finally:
            b.close()

    def test_unrecorded_worktree_on_agent_branch_is_not_flagged_or_removed(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory
    ) -> None:
        """A linked worktree on an ``agent/t*`` branch not recorded in state is left alone."""
        repo = tmp_path / "repo"
        git_repo_factory(repo)
        wt = self._add_worktree(repo, "agent/t099-hand", "wt-hand")
        (wt / "notes.txt").write_text("manual work\n", encoding="utf-8")
        b = _make_backend(repo)
        try:
            engine = ReconciliationEngine(b, state_dir=repo, clock=_make_clock())
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.orphan_worktree] == []
            engine.fix(report, dry_run=False)
            assert wt.exists()
            assert (wt / "notes.txt").read_text(encoding="utf-8") == "manual work\n"
        finally:
            b.close()

    def test_worktree_with_active_claim_not_flagged(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory
    ) -> None:
        repo = tmp_path / "repo"
        git_repo_factory(repo)
        self._add_worktree(repo, "agent/t001-real", "wt-t001")
        b = _make_backend(repo)
        try:
            _setup_project(b)
            _setup_task(b, task_id="T001")
            _create_active_claim(b, claim_id="C001", task_id="T001")
            engine = ReconciliationEngine(b, state_dir=repo, clock=_make_clock())
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.orphan_worktree] == []
        finally:
            b.close()

    def test_main_worktree_never_flagged(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory
    ) -> None:
        """The main worktree on ``main`` is not an agent branch — never flagged."""
        git_repo_factory(tmp_path)
        b = _make_backend(tmp_path)
        try:
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.orphan_worktree] == []
        finally:
            b.close()

    def test_main_worktree_on_an_agent_branch_is_not_flagged(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory
    ) -> None:
        """A shared-tree claim leaves the main checkout on the task's branch
        after release. It is not a leftover, and git cannot remove it."""
        git_repo_factory(tmp_path)
        _git(tmp_path, "checkout", "-q", "-b", "agent/t001-real")
        b = _make_backend(tmp_path)
        try:
            _setup_project(b)
            _setup_task(b, task_id="T001")
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.orphan_worktree] == []
        finally:
            b.close()

    def test_branch_checked_out_in_the_main_worktree_is_not_an_orphan_branch(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory
    ) -> None:
        """Git refuses to delete the branch a working tree is on, so the fix
        failed on every run. A leftover branch nobody is on is still reported."""
        git_repo_factory(tmp_path)
        _git(tmp_path, "branch", "agent/t998-leftover")
        _git(tmp_path, "checkout", "-q", "-b", "agent/t999-gone")
        b = _make_backend(tmp_path)
        try:
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            flagged = [d.target_id for d in engine.scan().discrepancies
                       if d.kind == DiscrepancyKind.orphan_branch]
            assert flagged == ["agent/t998-leftover"]
        finally:
            b.close()

    def test_linked_checkout_of_a_shared_tree_claim_is_never_removed(
        self,
        tmp_path: Path,
        git_repo_factory: GitRepoFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A linked worktree the user made, in which a shared-tree claim was
        taken, stays on the task's branch after release. `sync --fix` used to
        report it as a leftover and remove it, uncommitted files included."""
        import json

        from typer.testing import CliRunner

        from anvil.cli import app

        repo = git_repo_factory(tmp_path / "repo")
        # The state is committed and checked out again below. Git for Windows
        # would rewrite the PRD's line endings on the way, and the claim gate
        # would then see a source that changed after approval.
        _git(repo, "config", "core.autocrlf", "false")

        monkeypatch.setenv("ANVIL_STATE_LAYOUT", "local")

        def run(cwd: Path, *args: str) -> Any:
            monkeypatch.chdir(cwd)
            return CliRunner().invoke(app, list(args))

        assert run(repo, "init", "--with-sample").exit_code == 0
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "state")
        own = tmp_path / "own-checkout"
        _git(repo, "worktree", "add", "-q", str(own), "-b", "feature")

        claimed = run(own, "claim", "T001", "--actor", "alice", "--shared-tree", "--json")
        assert claimed.exit_code == 0, claimed.output
        claim_id = json.loads(claimed.output)["data"]["claim"]["id"]
        assert run(own, "release", claim_id, "--actor", "alice").exit_code == 0
        branch = subprocess.run(
            ["git", "branch", "--show-current"], cwd=own, capture_output=True, text=True
        ).stdout.strip()
        assert branch.startswith("agent/t001"), branch
        (own / "uncommitted.txt").write_text("work in progress")

        fixed = run(own, "sync", "--fix", "--yes")
        assert fixed.exit_code == 0, fixed.output
        assert "orphan_worktree" not in fixed.output
        assert (own / "uncommitted.txt").read_text() == "work in progress"

    def test_orphan_worktree_fix_remediates(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory
    ) -> None:
        repo = tmp_path / "repo"
        git_repo_factory(repo)
        wt = self._add_worktree(repo, "agent/t099-bye", "wt-t099")
        b = _make_backend(repo)
        try:
            self._record_released_isolated_claim(b, wt)
            engine = ReconciliationEngine(b, state_dir=repo, clock=_make_clock())
            report = engine.scan()
            assert any(d.kind == DiscrepancyKind.orphan_worktree
                       for d in report.discrepancies)
            actions = engine.fix(report, dry_run=False)
            applied = [a for a in actions
                       if a.kind == DiscrepancyKind.orphan_worktree]
            assert applied and all(a.result == "applied" for a in applied), \
                f"got: {[(a.result, a.error) for a in actions]}"
            assert not wt.exists()
        finally:
            b.close()

    def test_dirty_orphan_worktree_is_refused_preserving_changes(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory
    ) -> None:
        """``sync --fix`` drops ``--force`` so dirty/untracked worktrees are preserved."""
        repo = tmp_path / "repo"
        git_repo_factory(repo)
        wt = self._add_worktree(repo, "agent/t099-dirty", "wt-t099-dirty")
        dirty_file = wt / "uncommitted.txt"
        dirty_file.write_text("keep me\n", encoding="utf-8")
        b = _make_backend(repo)
        try:
            self._record_released_isolated_claim(
                b, wt, branch="agent/t099-dirty",
            )
            engine = ReconciliationEngine(b, state_dir=repo, clock=_make_clock())
            report = engine.scan()
            wt_discrepancy = next(
                d for d in report.discrepancies if d.kind == DiscrepancyKind.orphan_worktree
            )
            assert Path(wt_discrepancy.payload["path"]) == wt
            actions = engine.fix(report, dry_run=False)
            wt_actions = [
                a for a in actions if a.kind == DiscrepancyKind.orphan_worktree
            ]
            assert len(wt_actions) == 1
            action = wt_actions[0]
            assert action.result == "failed"
            assert action.error is not None
            assert wt_discrepancy.payload["path"] in action.error
            assert "preserved" in action.error
            assert wt.exists()
            assert dirty_file.read_text(encoding="utf-8") == "keep me\n"
        finally:
            b.close()

    @pytest.mark.skipif(os.name == "nt", reason="needs a directory name ending in a space")
    def test_fix_removes_the_leftover_and_not_a_worktree_of_the_shorter_name(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory
    ) -> None:
        """The path is used as git prints it. Cut at the space, it names the
        worktree beside it, and the fix removes that one."""
        repo = tmp_path / "repo"
        git_repo_factory(repo)
        sibling = self._add_worktree(repo, "side", "own")
        (sibling / "wip.txt").write_text("wip\n", encoding="utf-8")
        leftover = self._add_worktree(repo, "agent/t099-bye", "own ")
        b = _make_backend(repo)
        try:
            self._record_released_isolated_claim(b, leftover)
            engine = ReconciliationEngine(b, state_dir=repo, clock=_make_clock())
            actions = engine.fix(engine.scan(), dry_run=False)
            assert [a.result for a in actions
                    if a.kind == DiscrepancyKind.orphan_worktree] == ["applied"]
            assert not leftover.exists()
            assert (sibling / "wip.txt").exists()
        finally:
            b.close()

    @pytest.mark.skipif(os.name == "nt", reason="needs a directory name ending in a space")
    def test_checkout_recorded_under_the_cut_name_is_still_the_users_own(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A shared-tree claim made before paths were read as git prints them
        recorded `own ` as `own`. Read exactly, that checkout matched no
        record, and the fix removed it with its uncommitted files."""
        from types import SimpleNamespace

        repo = tmp_path / "repo"
        git_repo_factory(repo)
        own = self._add_worktree(repo, "agent/t099-bye", "own ")
        (own / "wip.txt").write_text("wip\n", encoding="utf-8")
        b = _make_backend(repo)
        try:
            recorded = SimpleNamespace(
                git_metadata=SimpleNamespace(mode="shared", target_path=str(own).rstrip())
            )
            monkeypatch.setattr(b, "list_claims", lambda: [recorded])
            engine = ReconciliationEngine(b, state_dir=repo, clock=_make_clock())
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.orphan_worktree] == []
            engine.fix(report, dry_run=False)
            assert (own / "wip.txt").exists()
        finally:
            b.close()


# ---------------------------------------------------------------------------
# Check 4 — stale_claim
# ---------------------------------------------------------------------------


class TestStaleClaim:
    """Active claims whose ``lease_expires_at`` is in the past."""

    def test_stale_claim_detected_when_present(self, tmp_path: Path) -> None:
        clock = _make_clock()
        b = _make_backend(tmp_path, clock)
        try:
            _setup_project(b)
            _setup_task(b, task_id="T001")
            # Lease in the past relative to the current clock.
            _create_active_claim(
                b, claim_id="C001", task_id="T001",
                lease_expires_at=_T0 - timedelta(hours=2),
            )
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=clock)
            report = engine.scan()
            stales = [d for d in report.discrepancies
                      if d.kind == DiscrepancyKind.stale_claim]
            assert len(stales) == 1
            d = stales[0]
            assert d.severity == Severity.error
            assert d.target_id == "C001"
            assert d.target_kind == "claim"
            # `anvil release` takes the claim id, not the task id.
            assert d.suggested_fix == (
                'anvil release C001 --force --reason "stale lease"'
            )
        finally:
            b.close()

    def test_stale_claim_not_detected_when_lease_in_future(
        self, tmp_path: Path,
    ) -> None:
        clock = _make_clock()
        b = _make_backend(tmp_path, clock)
        try:
            _setup_project(b)
            _setup_task(b, task_id="T001")
            _create_active_claim(
                b, claim_id="C001", task_id="T001",
                lease_expires_at=_T0 + timedelta(hours=1),
            )
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=clock)
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.stale_claim] == []
        finally:
            b.close()

    def test_released_claim_not_flagged_even_if_lease_past(
        self, tmp_path: Path,
    ) -> None:
        """list_active_claims() excludes released claims — no false flag."""
        clock = _make_clock()
        b = _make_backend(tmp_path, clock)
        try:
            _setup_project(b)
            _setup_task(b, task_id="T001")
            _create_active_claim(
                b, claim_id="C001", task_id="T001",
                lease_expires_at=_T0 - timedelta(hours=1),
            )
            # Release the claim — now active_claims is empty.
            b.append(_make_event(
                "claim.released",
                {
                    "claim_id": "C001",
                    "released_by": "agent-test",
                    "release_reason": "manual",
                    "force": False,
                },
                actor="agent-test", event_id="E000006",
                target_kind="claim", target_id="C001",
            ))
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=clock)
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.stale_claim] == []
        finally:
            b.close()

    def test_stale_claim_fix_remediates(self, tmp_path: Path) -> None:
        clock = _make_clock()
        b = _make_backend(tmp_path, clock)
        try:
            _setup_project(b)
            _setup_task(b, task_id="T001")
            _create_active_claim(
                b, claim_id="C001", task_id="T001",
                lease_expires_at=_T0 - timedelta(hours=2),
            )
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=clock)
            report = engine.scan()
            actions = engine.fix(report, dry_run=False)
            applied = [a for a in actions
                       if a.kind == DiscrepancyKind.stale_claim]
            assert applied and all(a.result == "applied" for a in applied), \
                f"got: {[(a.result, a.error) for a in actions]}"
            # Active claims list is now empty.
            assert b.list_active_claims() == []
            # Re-scan: no stale_claim.
            report2 = engine.scan()
            assert [d for d in report2.discrepancies
                    if d.kind == DiscrepancyKind.stale_claim] == []
        finally:
            b.close()


# ---------------------------------------------------------------------------
# Check 5 — missing_expected_file (intent vs filesystem)
# ---------------------------------------------------------------------------


class TestMissingExpectedFile:
    """Terminal tasks whose plan-declared ``likely_files`` are absent on disk."""

    def _setup_terminal_task_with_files(
        self,
        b: SqliteBackend,
        *,
        task_id: str = "T001",
        likely_files: list[str],
        terminal: str = "done",
    ) -> None:
        """Seed a task with ``likely_files`` and walk it to a terminal status."""
        _setup_project(b)
        # task.created carries likely_files; reuse the payload helper + patch.
        payload = _make_task_payload(task_id=task_id, status="proposed")
        payload["likely_files"] = likely_files
        b.append(_make_event(
            "feature.created",
            {
                "id": "F001", "title": "F", "description": "",
                "status": "proposed", "requirements": [], "tasks": [],
            },
            target_kind="feature", target_id="F001",
        ))
        b.append(_make_event(
            "task.created", payload,
            target_kind="task", target_id=task_id,
        ))
        chain = [
            ("proposed", "drafted"), ("drafted", "reviewed"),
            ("reviewed", "ready"), ("ready", "claimed"),
            ("claimed", "in_progress"), ("in_progress", "needs_review"),
            ("needs_review", "accepted"), ("accepted", "done"),
        ]
        for frm, to in chain:
            b.append(_make_event(
                "task.status_changed",
                {"task_id": task_id, "from": frm, "to": to},
                target_kind="task", target_id=task_id,
            ))
            if to == terminal:
                break

    def test_missing_file_detected_for_done_task(self, tmp_path: Path) -> None:
        b = _make_backend(tmp_path)
        try:
            self._setup_terminal_task_with_files(
                b, likely_files=["src/widget.py"],
            )
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            missing = [d for d in report.discrepancies
                       if d.kind == DiscrepancyKind.missing_expected_file]
            assert len(missing) == 1
            d = missing[0]
            assert d.severity == Severity.warning
            assert d.target_kind == "task"
            assert d.payload["task_id"] == "T001"
            assert d.payload["expected_file"] == "src/widget.py"
        finally:
            b.close()

    def test_present_file_not_flagged(self, tmp_path: Path) -> None:
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "widget.py").write_text("ok\n")
        b = _make_backend(tmp_path)
        try:
            self._setup_terminal_task_with_files(
                b, likely_files=["src/widget.py"],
            )
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.missing_expected_file] == []
        finally:
            b.close()

    def test_non_terminal_task_missing_file_not_flagged(
        self, tmp_path: Path,
    ) -> None:
        """A 'ready' task whose files don't exist yet is normal mid-flight."""
        b = _make_backend(tmp_path)
        try:
            self._setup_terminal_task_with_files(
                b, likely_files=["src/widget.py"], terminal="ready",
            )
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.missing_expected_file] == []
        finally:
            b.close()

    def test_state_dir_named_anvil_resolves_to_project_root(
        self, tmp_path: Path,
    ) -> None:
        """When state_dir IS the .anvil/ dir (the CLI's view),
        likely_files resolve against its PARENT (the project root)."""
        project_root = tmp_path
        state_dir = project_root / ".anvil"
        state_dir.mkdir(parents=True, exist_ok=True)
        (project_root / "src").mkdir()
        (project_root / "src" / "widget.py").write_text("ok\n")
        b = _make_backend(state_dir)
        try:
            self._setup_terminal_task_with_files(
                b, likely_files=["src/widget.py"],
            )
            # Pass the .anvil/ dir, mirroring the CLI's _resolve_state_dir.
            engine = ReconciliationEngine(
                b, state_dir=state_dir, clock=_make_clock(),
            )
            report = engine.scan()
            # File exists at project_root/src/widget.py -> no drift.
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.missing_expected_file] == []
        finally:
            b.close()

    def test_workspace_layout_resolves_files_against_checkout_not_state_dir(
        self, tmp_path: Path,
    ) -> None:
        """HOME-workspace layout: the state dir is a SEPARATE shared directory,
        not the checkout. ``likely_files`` must resolve against the explicit
        ``project_root`` (the real checkout where the files live), NOT against the
        state dir's parent.

        Regression guard for the live Codex bug: ``anvil drift`` reported false
        ``missing_expected_file`` warnings because it probed
        ``~/.anvil/workspaces/<key>/`` (the workspace base) for files that exist
        in the actual checkout (``<repo>/bin/src/...``).
        """
        # State lives in a shared workspace dir, NOT under the checkout.
        workspace = tmp_path / "workspaces" / "proj-abcd1234"
        state_dir = workspace / ".anvil"
        state_dir.mkdir(parents=True, exist_ok=True)
        # The real checkout is somewhere else entirely; the file DOES exist there.
        checkout = tmp_path / "code" / "myrepo"
        (checkout / "bin" / "src").mkdir(parents=True)
        (checkout / "bin" / "src" / "widget.py").write_text("ok\n")
        b = _make_backend(state_dir)
        try:
            self._setup_terminal_task_with_files(
                b, likely_files=["bin/src/widget.py"],
            )
            # Without project_root, the legacy derivation strips ``.anvil`` and
            # probes the workspace base -> false positive (the old bug).
            legacy = ReconciliationEngine(
                b, state_dir=state_dir, clock=_make_clock(),
            )
            legacy_missing = [d for d in legacy.scan().discrepancies
                              if d.kind == DiscrepancyKind.missing_expected_file]
            assert [(d.payload["task_id"], d.payload["expected_file"])
                    for d in legacy_missing] == [("T001", "bin/src/widget.py")], (
                "expected the legacy state-dir derivation to false-flag exactly "
                "the seeded file"
            )
            # With the explicit checkout root, the file is found -> no drift.
            engine = ReconciliationEngine(
                b, state_dir=state_dir, clock=_make_clock(),
                project_root=checkout,
            )
            assert [d for d in engine.scan().discrepancies
                    if d.kind == DiscrepancyKind.missing_expected_file] == []
        finally:
            b.close()

    def test_missing_expected_file_fix_raises_not_implemented(
        self, tmp_path: Path,
    ) -> None:
        """No safe auto-fix exists; fix() reports result='failed' for it."""
        b = _make_backend(tmp_path)
        try:
            self._setup_terminal_task_with_files(
                b, likely_files=["src/widget.py"],
            )
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            actions = engine.fix(report, dry_run=False)
            mfa = [a for a in actions
                   if a.kind == DiscrepancyKind.missing_expected_file]
            assert mfa and mfa[0].result == "failed"
            assert "cannot auto-fix" in (mfa[0].error or "")
        finally:
            b.close()

    def test_package_root_fallback_handles_bin_src_layout(
        self, tmp_path: Path,
    ) -> None:
        """Anvil keeps docs/tests at checkout root but package code in bin/src."""
        workspace = tmp_path / "workspaces" / "proj-abcd1234"
        state_dir = workspace / ".anvil"
        state_dir.mkdir(parents=True, exist_ok=True)
        checkout = tmp_path / "code" / "anvil"
        (checkout / "bin" / "src" / "anvil").mkdir(parents=True)
        (checkout / "bin" / "pyproject.toml").write_text("[project]\nname='x'\n")
        (checkout / "bin" / "src" / "anvil" / "widget.py").write_text("ok\n")
        (checkout / "docs").mkdir()
        (checkout / "docs" / "design.md").write_text("ok\n")
        (checkout / "tests").mkdir()
        (checkout / "tests" / "test_widget.py").write_text("ok\n")

        b = _make_backend(state_dir)
        try:
            self._setup_terminal_task_with_files(
                b,
                likely_files=[
                    "src/anvil/widget.py",
                    "docs/design.md",
                    "tests/test_widget.py",
                ],
            )
            engine = ReconciliationEngine(
                b, state_dir=state_dir, clock=_make_clock(),
                project_root=checkout,
            )
            assert [d for d in engine.scan().discrepancies
                    if d.kind == DiscrepancyKind.missing_expected_file] == []
        finally:
            b.close()

    def test_bin_src_homonym_does_not_hide_missing_root_src(
        self, tmp_path: Path,
    ) -> None:
        """If a root src tree exists, likely_files remain strict to that root."""
        checkout = tmp_path / "anvil"
        (checkout / "src" / "anvil").mkdir(parents=True)
        (checkout / "bin" / "src" / "anvil").mkdir(parents=True)
        (checkout / "bin" / "pyproject.toml").write_text("[project]\nname='x'\n")
        (checkout / "bin" / "src" / "anvil" / "widget.py").write_text("ok\n")

        state_dir = tmp_path / "state" / ".anvil"
        state_dir.mkdir(parents=True)
        b = _make_backend(state_dir)
        try:
            self._setup_terminal_task_with_files(
                b, likely_files=["src/anvil/widget.py"],
            )
            engine = ReconciliationEngine(
                b, state_dir=state_dir, clock=_make_clock(),
                project_root=checkout,
            )
            missing = [d for d in engine.scan().discrepancies
                       if d.kind == DiscrepancyKind.missing_expected_file]
            assert [(d.payload["task_id"], d.payload["expected_file"])
                    for d in missing] == [("T001", "src/anvil/widget.py")]
            assert missing[0].payload["resolved_path"].endswith(
                "src/anvil/widget.py"
            )
            assert "/bin/src/" not in missing[0].payload["resolved_path"]
        finally:
            b.close()

    @pytest.mark.slow
    def test_bin_src_homonym_does_not_hide_deleted_tracked_root_src(
        self, tmp_path: Path,
    ) -> None:
        """A tracked root src tree deleted from disk still owns src/ intent."""
        checkout = tmp_path / "anvil"
        (checkout / "src" / "anvil").mkdir(parents=True)
        (checkout / "src" / "anvil" / "widget.py").write_text("old\n")
        (checkout / "bin" / "src" / "anvil").mkdir(parents=True)
        (checkout / "bin" / "pyproject.toml").write_text("[project]\nname='x'\n")
        (checkout / "bin" / "src" / "anvil" / "widget.py").write_text("ok\n")
        subprocess.run(["git", "init", "--quiet"], cwd=checkout, check=True)
        subprocess.run(["git", "add", "src/anvil/widget.py"], cwd=checkout, check=True)
        subprocess.run(
            [
                "git", "-c", "user.email=test@example.com",
                "-c", "user.name=test", "commit", "--quiet", "-m", "track-src",
            ],
            cwd=checkout,
            check=True,
        )
        (checkout / "src" / "anvil" / "widget.py").unlink()
        (checkout / "src" / "anvil").rmdir()
        (checkout / "src").rmdir()

        state_dir = tmp_path / "state" / ".anvil"
        state_dir.mkdir(parents=True)
        b = _make_backend(state_dir)
        try:
            self._setup_terminal_task_with_files(
                b, likely_files=["src/anvil/widget.py"],
            )
            engine = ReconciliationEngine(
                b, state_dir=state_dir, clock=_make_clock(),
                project_root=checkout,
            )
            missing = [d for d in engine.scan().discrepancies
                       if d.kind == DiscrepancyKind.missing_expected_file]
            assert [(d.payload["task_id"], d.payload["expected_file"])
                    for d in missing] == [("T001", "src/anvil/widget.py")]
            assert "/bin/src/" not in missing[0].payload["resolved_path"]
        finally:
            b.close()

    # -- MUST-FIX 1: dot-rooted paths must not be corrupted by lstrip("./") --

    @pytest.mark.parametrize(
        "rel",
        [
            ".env",
            ".github/workflows/ci.yml",
            "src/x.py",
            "./.env",  # leading ./ prefix on a dotfile must still resolve to .env
            "./src/x.py",
        ],
    )
    def test_dot_rooted_and_normal_paths_detected_when_absent(
        self, tmp_path: Path, rel: str,
    ) -> None:
        """An absent .env / .github/... / src/x.py each surfaces as missing.

        Regression for ``str.lstrip("./")`` stripping the {'.','/'} CHARACTER
        SET (``.env`` -> ``env``), which silently checked the wrong path and
        failed to detect missing dotfiles.
        """
        b = _make_backend(tmp_path)
        try:
            self._setup_terminal_task_with_files(b, likely_files=[rel])
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            missing = [d for d in report.discrepancies
                       if d.kind == DiscrepancyKind.missing_expected_file]
            assert len(missing) == 1, report.discrepancies
            d = missing[0]
            # payload echoes the original (uncorrupted) declaration ...
            assert d.payload["expected_file"] == rel
            # ... and the resolved path keeps the dotfile's leading dot and is
            # NOT pointed at a sibling like ``env`` / ``github``.
            # resolved_path is normalized to forward slashes (as_posix), so
            # compare the string directly — re-wrapping in Path() would render
            # backslashes on Windows and re-break these separator-sensitive checks.
            resolved = d.payload["resolved_path"]
            expected_leaf = rel.removeprefix("./")
            assert resolved.endswith(expected_leaf), resolved
            assert "/env" not in resolved
            assert "/github/" not in resolved
        finally:
            b.close()

    @pytest.mark.parametrize(
        "rel",
        [".env", ".github/workflows/ci.yml", "src/x.py"],
    )
    def test_dot_rooted_and_normal_paths_not_flagged_when_present(
        self, tmp_path: Path, rel: str,
    ) -> None:
        """The SAME paths, present on disk at their TRUE location, are clean."""
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("ok\n")
        b = _make_backend(tmp_path)
        try:
            self._setup_terminal_task_with_files(b, likely_files=[rel])
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.missing_expected_file] == []
        finally:
            b.close()

    def test_parent_escape_is_clamped_into_project_root(
        self, tmp_path: Path,
    ) -> None:
        """A ``../escape.py`` likely_file must not probe outside the root.

        Defence in depth: even though the planner should never emit ``..``,
        the resolved path must stay in-tree (clamped under the project root),
        never silently checking an arbitrary filesystem location.
        """
        b = _make_backend(tmp_path)
        try:
            self._setup_terminal_task_with_files(b, likely_files=["../escape.py"])
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            missing = [d for d in report.discrepancies
                       if d.kind == DiscrepancyKind.missing_expected_file]
            assert len(missing) == 1
            resolved = Path(missing[0].payload["resolved_path"]).resolve()
            root = tmp_path.resolve()
            # Resolved path stays within the project root (no parent escape).
            assert root == resolved or root in resolved.parents, resolved
        finally:
            b.close()


# ---------------------------------------------------------------------------
# Check 6 — missing_sync_mapping
# ---------------------------------------------------------------------------


class TestMissingSyncMapping:
    """Done tasks without a SyncMapping when at least one provider configured."""

    def _make_done_task(
        self, b: SqliteBackend, task_id: str = "T001", prd_id: str = "default",
    ) -> None:
        """Walk the full status chain proposed → ... → done for ``task_id``.

        The only realistic shortcut: emit task.status_changed events. We
        bypass the claim flow because that requires a 'ready' precursor;
        what reconciliation cares about is just the final status. ``prd_id``
        stamps the owning PRD (feature + task) so multi-PRD attribution can be
        asserted.
        """
        _setup_project(b)
        _setup_task(b, task_id=task_id, status="proposed", prd_id=prd_id)
        # Walk through the legal transitions to land on 'done'.
        chain = [
            ("proposed", "drafted"),
            ("drafted", "reviewed"),
            ("reviewed", "ready"),
            ("ready", "claimed"),
            ("claimed", "in_progress"),
            ("in_progress", "needs_review"),
            ("needs_review", "accepted"),
            ("accepted", "done"),
        ]
        next_eid = 5
        for frm, to in chain:
            b.append(_make_event(
                "task.status_changed",
                {"task_id": task_id, "from": frm, "to": to},
                event_id=f"E{next_eid:06d}",
                target_kind="task", target_id=task_id,
            ))
            next_eid += 1

    def test_missing_sync_mapping_detected_when_done_task_no_mapping(
        self, tmp_path: Path,
    ) -> None:
        b = _make_backend(tmp_path)
        try:
            self._make_done_task(b, task_id="T001")
            engine = ReconciliationEngine(
                b, state_dir=tmp_path, clock=_make_clock(),
                configured_providers=["github_issues"],
            )
            report = engine.scan()
            missing = [d for d in report.discrepancies
                       if d.kind == DiscrepancyKind.missing_sync_mapping]
            assert len(missing) == 1
            assert missing[0].target_id == "T001"
            assert missing[0].severity == Severity.warning
            assert "github_issues" in missing[0].suggested_fix
        finally:
            b.close()

    def test_missing_sync_mapping_not_detected_when_no_provider_configured(
        self, tmp_path: Path,
    ) -> None:
        b = _make_backend(tmp_path)
        try:
            self._make_done_task(b, task_id="T001")
            engine = ReconciliationEngine(
                b, state_dir=tmp_path, clock=_make_clock(),
                configured_providers=[],  # explicitly empty
            )
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.missing_sync_mapping] == []
        finally:
            b.close()

    def test_missing_sync_mapping_not_detected_for_non_done_task(
        self, tmp_path: Path,
    ) -> None:
        b = _make_backend(tmp_path)
        try:
            _setup_project(b)
            _setup_task(b, task_id="T001", status="ready")
            engine = ReconciliationEngine(
                b, state_dir=tmp_path, clock=_make_clock(),
                configured_providers=["github_issues"],
            )
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.missing_sync_mapping] == []
        finally:
            b.close()

    def test_missing_sync_mapping_not_detected_when_mapping_exists(
        self, tmp_path: Path,
    ) -> None:
        b = _make_backend(tmp_path)
        try:
            self._make_done_task(b, task_id="T001")
            mapping = SyncMapping(
                task_id="T001",
                external_system="github_issues",
                external_id="gh-1",
                last_synced_at=_T0,
            )
            b.apply_sync_mapping(mapping)
            engine = ReconciliationEngine(
                b, state_dir=tmp_path, clock=_make_clock(),
                configured_providers=["github_issues"],
            )
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.missing_sync_mapping] == []
        finally:
            b.close()

    def test_missing_sync_mapping_payload_carries_default_prd_id(
        self, tmp_path: Path,
    ) -> None:
        """T028: the discrepancy payload attributes the gap to the task's
        owning PRD — the default partition for a single-PRD project."""
        b = _make_backend(tmp_path)
        try:
            self._make_done_task(b, task_id="T001")
            engine = ReconciliationEngine(
                b, state_dir=tmp_path, clock=_make_clock(),
                configured_providers=["github_issues"],
            )
            report = engine.scan()
            missing = [d for d in report.discrepancies
                       if d.kind == DiscrepancyKind.missing_sync_mapping]
            assert len(missing) == 1
            assert missing[0].payload["prd_id"] == "default"
        finally:
            b.close()

    def test_missing_sync_mapping_payload_carries_owning_prd_id(
        self, tmp_path: Path,
    ) -> None:
        """T028: a done task owned by a non-default PRD attributes the missing
        mapping to THAT PRD, so an operator can scope the gap to one release."""
        b = _make_backend(tmp_path)
        try:
            self._make_done_task(b, task_id="T001", prd_id="v0.2")
            engine = ReconciliationEngine(
                b, state_dir=tmp_path, clock=_make_clock(),
                configured_providers=["github_issues"],
            )
            report = engine.scan()
            missing = [d for d in report.discrepancies
                       if d.kind == DiscrepancyKind.missing_sync_mapping]
            assert len(missing) == 1
            assert missing[0].payload["prd_id"] == "v0.2"
        finally:
            b.close()


# ---------------------------------------------------------------------------
# Check 6 — drift_sync_state
# ---------------------------------------------------------------------------


class TestDriftSyncState:
    """SyncMappings in conflict OR stale beyond the drift threshold."""

    def test_drift_detected_when_state_conflict(self, tmp_path: Path) -> None:
        clock = _make_clock()
        b = _make_backend(tmp_path, clock)
        try:
            _setup_project(b)
            _setup_task(b, task_id="T001")
            mapping = SyncMapping(
                task_id="T001",
                external_system="github_issues",
                external_id="gh-1",
                last_synced_at=_T0,
                sync_state="conflict",
            )
            b.apply_sync_mapping(mapping)
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=clock)
            report = engine.scan()
            drifts = [d for d in report.discrepancies
                      if d.kind == DiscrepancyKind.drift_sync_state]
            assert len(drifts) == 1
            assert drifts[0].payload["reason"] == "conflict"
            assert drifts[0].target_id == "T001"
            assert drifts[0].severity == Severity.warning
        finally:
            b.close()

    def test_drift_detected_when_stale_beyond_threshold(
        self, tmp_path: Path,
    ) -> None:
        # Mapping says last_synced_at = T0; clock says T0 + 8 days.
        synced_at = _T0
        now = _T0 + timedelta(days=8)
        clock = _make_clock(now)
        b = _make_backend(tmp_path, clock)
        try:
            _setup_project(b)
            _setup_task(b, task_id="T001")
            mapping = SyncMapping(
                task_id="T001",
                external_system="github_issues",
                external_id="gh-1",
                last_synced_at=synced_at,
            )
            b.apply_sync_mapping(mapping)
            engine = ReconciliationEngine(
                b, state_dir=tmp_path, clock=clock,
                drift_threshold_days=7,
            )
            report = engine.scan()
            drifts = [d for d in report.discrepancies
                      if d.kind == DiscrepancyKind.drift_sync_state]
            assert len(drifts) == 1
            assert drifts[0].payload["reason"] == "stale"
        finally:
            b.close()

    def test_drift_not_detected_when_in_sync_and_recent(
        self, tmp_path: Path,
    ) -> None:
        clock = _make_clock()
        b = _make_backend(tmp_path, clock)
        try:
            _setup_project(b)
            _setup_task(b, task_id="T001")
            mapping = SyncMapping(
                task_id="T001",
                external_system="github_issues",
                external_id="gh-1",
                last_synced_at=_T0,
            )
            b.apply_sync_mapping(mapping)
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=clock)
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.drift_sync_state] == []
        finally:
            b.close()

    def test_drift_fix_raises_not_implemented(self, tmp_path: Path) -> None:
        """drift_sync_state cannot be auto-fixed by reconciliation —
        the fix returns result='failed' for it with NotImplementedError."""
        clock = _make_clock()
        b = _make_backend(tmp_path, clock)
        try:
            _setup_project(b)
            _setup_task(b, task_id="T001")
            mapping = SyncMapping(
                task_id="T001",
                external_system="github_issues",
                external_id="gh-1",
                last_synced_at=_T0,
                sync_state="conflict",
            )
            b.apply_sync_mapping(mapping)
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=clock)
            report = engine.scan()
            actions = engine.fix(report, dry_run=False)
            drift_actions = [a for a in actions
                             if a.kind == DiscrepancyKind.drift_sync_state]
            assert drift_actions and drift_actions[0].result == "failed"
            # Operator-facing message: tells the user what to run, not which
            # internal wave/phase owns the feature.
            err = drift_actions[0].error or ""
            assert "cannot auto-fix" in err
            assert "drift_sync_state" in err
            assert "suggested command" in err
        finally:
            b.close()

    def test_drift_payload_carries_owning_prd_id(self, tmp_path: Path) -> None:
        """T028: the drift payload attributes the mapping to its owning PRD.

        The task/feature/mapping are seeded into a non-default PRD; the conflict
        drift must surface ``payload['prd_id']`` so an operator can scope it.
        """
        clock = _make_clock()
        b = _make_backend(tmp_path, clock)
        try:
            _setup_project(b)
            _setup_task(b, task_id="T001", prd_id="v0.2")
            mapping = SyncMapping(
                task_id="T001",
                prd_id="v0.2",
                external_system="github_issues",
                external_id="gh-1",
                last_synced_at=_T0,
                sync_state="conflict",
            )
            b.apply_sync_mapping(mapping)
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=clock)
            report = engine.scan()
            drifts = [d for d in report.discrepancies
                      if d.kind == DiscrepancyKind.drift_sync_state]
            assert len(drifts) == 1
            assert drifts[0].payload["prd_id"] == "v0.2"
        finally:
            b.close()

    def test_drift_skips_prd_kind_milestone_mapping(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """T028: an ``entity_kind='prd'`` (milestone) mapping is NOT reported as
        task-shaped drift, even when it is in conflict.

        A milestone mapping carries a null ``task_id`` and is owned by a PRD, not
        a task — there is no task-scoped remediation for it (milestone drift is a
        deferred, separate reconciliation kind, T029). Such rows cannot yet be
        persisted (``sync_mappings.task_id`` is still NOT NULL), so the mapping is
        injected via ``list_sync_mappings`` to exercise the scan's skip branch
        the way a future milestone phase would surface it.
        """
        clock = _make_clock()
        b = _make_backend(tmp_path, clock)
        try:
            _setup_project(b)
            _setup_task(b, task_id="T001", prd_id="v0.2")
            milestone = SyncMapping(
                entity_kind="prd",
                prd_id="v0.2",
                task_id=None,
                external_system="github_issues",
                external_id="ms-1",
                last_synced_at=_T0,
                sync_state="conflict",  # would drift if it were task-shaped
            )
            monkeypatch.setattr(
                b, "list_sync_mappings", lambda *a, **k: [milestone],
            )
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=clock)
            report = engine.scan()
            assert [d for d in report.discrepancies
                    if d.kind == DiscrepancyKind.drift_sync_state] == []
        finally:
            b.close()


# ---------------------------------------------------------------------------
# ReconciliationReport — Pydantic round-trip + summary invariant
# ---------------------------------------------------------------------------


class TestReconciliationReport:
    """Pydantic round-trip + summary counts match discrepancy list."""

    def test_report_roundtrip_json(self) -> None:
        d = Discrepancy(
            kind=DiscrepancyKind.orphan_branch,
            severity=Severity.warning,
            target_id="agent/t001-foo",
            target_kind="branch",
            description="bye",
            suggested_fix="git branch -D agent/t001-foo",
            payload={"task_id": "T001"},
        )
        report = ReconciliationReport(
            scanned_at=_T0,
            discrepancies=[d],
            summary={"orphan_branch": 1},
        )
        as_json = report.model_dump_json()
        rebuilt = ReconciliationReport.model_validate_json(as_json)
        assert rebuilt.scanned_at == _T0
        assert rebuilt.discrepancies[0].target_id == "agent/t001-foo"
        assert rebuilt.summary == {"orphan_branch": 1}

    @pytest.mark.slow
    def test_summary_counts_match_discrepancy_histogram(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory,
    ) -> None:
        git_repo_factory(tmp_path)
        _git(tmp_path, "branch", "agent/t101-a")
        _git(tmp_path, "branch", "agent/t102-b")
        pdir = tmp_path / ".anvil" / "packets"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "T201.md").write_text("x")
        b = _make_backend(tmp_path)
        try:
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            # Both branches + the packet should surface.
            assert report.summary.get("orphan_branch") == 2
            assert report.summary.get("orphan_packet") == 1
            # The invariant validator should pass.
            report.validate_summary()
        finally:
            b.close()

    def test_summary_validate_raises_on_mismatch(self) -> None:
        d = Discrepancy(
            kind=DiscrepancyKind.orphan_branch,
            severity=Severity.warning,
            target_id="agent/t001-foo",
            target_kind="branch",
            description="bye",
            suggested_fix="git branch -D agent/t001-foo",
        )
        report = ReconciliationReport(
            scanned_at=_T0,
            discrepancies=[d],
            summary={"orphan_branch": 99},  # wrong on purpose
        )
        with pytest.raises(ValueError, match="does not match"):
            report.validate_summary()

    def test_discrepancy_extra_forbid(self) -> None:
        """Discrepancy rejects unknown fields (extra='forbid')."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            Discrepancy(
                kind=DiscrepancyKind.orphan_branch,
                severity=Severity.warning,
                target_id="x",
                target_kind="branch",
                description="bye",
                suggested_fix="rm -rf /",
                surprise="boom",  # type: ignore[call-arg]
            )

    def test_fix_action_extra_forbid(self) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            FixAction(
                kind=DiscrepancyKind.orphan_branch,
                target_id="x",
                command="git branch -D x",
                result="applied",
                surprise="boom",  # type: ignore[call-arg]
            )

    @pytest.mark.slow
    def test_discrepancies_sorted_deterministically(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory,
    ) -> None:
        git_repo_factory(tmp_path)
        # Create branches out of alphabetical order.
        _git(tmp_path, "branch", "agent/t202-z")
        _git(tmp_path, "branch", "agent/t101-a")
        b = _make_backend(tmp_path)
        try:
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            branches = [d.target_id for d in report.discrepancies
                        if d.kind == DiscrepancyKind.orphan_branch]
            assert branches == sorted(branches)
        finally:
            b.close()


# ---------------------------------------------------------------------------
# Dry-run semantics
# ---------------------------------------------------------------------------


@pytest.mark.slow
class TestDryRun:
    """``fix(dry_run=True)`` returns the action list without mutating."""

    def test_dry_run_skips_all_actions(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory
    ) -> None:
        git_repo_factory(tmp_path)
        _git(tmp_path, "branch", "agent/t099-bye")
        pdir = tmp_path / ".anvil" / "packets"
        pdir.mkdir(parents=True, exist_ok=True)
        packet = pdir / "T201.md"
        packet.write_text("x")
        b = _make_backend(tmp_path)
        try:
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            actions = engine.fix(report, dry_run=True)

            # Every action is skipped, none applied.
            assert actions, "dry-run still returns one action per discrepancy"
            assert all(a.result == "skipped" for a in actions)
            assert all(a.error is None for a in actions)

            # Nothing happened on disk: branch and packet still there.
            assert packet.exists()
            r = subprocess.run(
                ["git", "rev-parse", "--verify", "agent/t099-bye"],
                cwd=str(tmp_path),
                capture_output=True,
                timeout=5,
            )
            assert r.returncode == 0
        finally:
            b.close()

    def test_dry_run_returns_same_action_kinds_as_real_run(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory,
    ) -> None:
        git_repo_factory(tmp_path)
        _git(tmp_path, "branch", "agent/t099-bye")
        b = _make_backend(tmp_path)
        try:
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            dry = engine.fix(report, dry_run=True)
            # Re-run as real — the kinds + targets must match the dry run.
            real = engine.fix(report, dry_run=False)
            assert [(a.kind, a.target_id) for a in dry] == \
                   [(a.kind, a.target_id) for a in real]
        finally:
            b.close()


# ---------------------------------------------------------------------------
# Best-effort fix loop — one bad action does not break the others
# ---------------------------------------------------------------------------


@pytest.mark.slow
class TestBestEffortFixLoop:
    """A single fix failure must not skip subsequent discrepancies."""

    def test_one_failed_fix_does_not_abort_others(
        self, tmp_path: Path, git_repo_factory: GitRepoFactory,
    ) -> None:
        # Set up two orphan branches; manually delete one before fix()
        # runs so the first git-branch-D fails (branch missing), but the
        # second still succeeds.
        git_repo_factory(tmp_path)
        _git(tmp_path, "branch", "agent/t101-a")
        _git(tmp_path, "branch", "agent/t102-b")
        b = _make_backend(tmp_path)
        try:
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=_make_clock())
            report = engine.scan()
            # Delete agent/t101-a out-of-band so the engine's fix fails.
            _git(tmp_path, "branch", "-D", "agent/t101-a")
            actions = engine.fix(report, dry_run=False)
            results = {a.target_id: a.result for a in actions
                       if a.kind == DiscrepancyKind.orphan_branch}
            # The deleted branch fails, the other succeeds.
            assert results.get("agent/t101-a") == "failed"
            assert results.get("agent/t102-b") == "applied"
        finally:
            b.close()


# ---------------------------------------------------------------------------
# DiscrepancyKind / Severity StrEnum coverage
# ---------------------------------------------------------------------------


class TestEnumValues:
    """The public StrEnums are exactly the six kinds and three severities."""

    def test_discrepancy_kind_values(self) -> None:
        assert {k.value for k in DiscrepancyKind} == {
            "orphan_branch",
            "orphan_packet",
            "orphan_worktree",
            "stale_claim",
            "missing_expected_file",
            "missing_sync_mapping",
            "drift_sync_state",
        }

    def test_severity_values(self) -> None:
        assert {s.value for s in Severity} == {"info", "warning", "error"}


class TestLocalDriftKindsContract:
    """Pin the `drift` contract: which DiscrepancyKinds are LOCAL drift.

    LOCAL_DRIFT_KINDS is the exact set the read-only `anvil drift` view
    reports — local intent/state/fs/git drift that needs no external sync
    provider. The two provider-dependent kinds (``missing_sync_mapping``,
    ``drift_sync_state``) are deliberately EXCLUDED. Changing this set changes
    the user-facing drift contract, so it is pinned here.
    """

    def test_local_drift_kinds_membership(self) -> None:
        assert LOCAL_DRIFT_KINDS == frozenset({
            DiscrepancyKind.orphan_branch,
            DiscrepancyKind.orphan_packet,
            DiscrepancyKind.orphan_worktree,
            DiscrepancyKind.stale_claim,
            DiscrepancyKind.missing_expected_file,
        })

    def test_orphan_packet_is_in_local_drift(self) -> None:
        """MUST-FIX 2: orphan_packet is advertised AND reachable — keep it in."""
        assert DiscrepancyKind.orphan_packet in LOCAL_DRIFT_KINDS

    def test_provider_kinds_excluded_from_local_drift(self) -> None:
        assert DiscrepancyKind.missing_sync_mapping not in LOCAL_DRIFT_KINDS
        assert DiscrepancyKind.drift_sync_state not in LOCAL_DRIFT_KINDS


# ---------------------------------------------------------------------------
# Wave 3 P2-5 — suggested_fix strings must parse against the real CLI
# ---------------------------------------------------------------------------


class TestSuggestedFixMatchesCliSyntax:
    """The CLI hints the reconciliation engine emits must actually be
    parseable by ``anvil sync``. Old strings used positional task
    ids (``--push T001``) which Typer rejects with "Got unexpected extra
    argument" — making the hint useless."""

    def test_missing_sync_mapping_fix_string_is_parseable(
        self, tmp_path: Path,
    ) -> None:
        """The hint for missing_sync_mapping must use `--task <id>`, not
        positional id, and `sync provider <id>` not `sync <id>`."""
        from typer.testing import CliRunner

        from anvil.cli import app

        b = _make_backend(tmp_path)
        try:
            # Walk T001 to done.
            _setup_project(b)
            _setup_task(b, task_id="T001", status="proposed")
            chain = [
                ("proposed", "drafted"), ("drafted", "reviewed"),
                ("reviewed", "ready"), ("ready", "claimed"),
                ("claimed", "in_progress"), ("in_progress", "needs_review"),
                ("needs_review", "accepted"), ("accepted", "done"),
            ]
            next_eid = 5
            for frm, to in chain:
                b.append(_make_event(
                    "task.status_changed",
                    {"task_id": "T001", "from": frm, "to": to},
                    event_id=f"E{next_eid:06d}",
                    target_kind="task", target_id="T001",
                ))
                next_eid += 1

            engine = ReconciliationEngine(
                b, state_dir=tmp_path, clock=_make_clock(),
                configured_providers=["github_issues"],
            )
            report = engine.scan()
            missing = [d for d in report.discrepancies
                       if d.kind == DiscrepancyKind.missing_sync_mapping]
            assert len(missing) == 1
            hint = missing[0].suggested_fix

            # The hint must contain --task (not positional id).
            assert "--task" in hint, f"hint missing --task: {hint!r}"
            assert "T001" in hint
            # Must use the `provider` subcommand for non-aliased providers.
            assert "sync provider" in hint, (
                f"hint must say `sync provider <id>`, not `sync <id>`: {hint!r}"
            )

            # Smoke test: split the hint and feed the CLI runner. We expect
            # NOT to see "Got unexpected extra argument" / "no such option";
            # the actual exit code can be non-zero for unrelated reasons
            # (uninitialised tmpdir, etc.), but the parser must succeed.
            parts = hint.split()
            assert parts[0] == "anvil"
            runner = CliRunner()
            r = runner.invoke(app, parts[1:], catch_exceptions=False)
            # Parser-success contract: no "unexpected extra argument" /
            # "no such option" in stderr+stdout combined.
            combined = (r.output or "")
            assert "unexpected extra argument" not in combined.lower(), (
                f"hint failed to parse: {combined}"
            )
            assert "no such option" not in combined.lower(), (
                f"hint failed to parse: {combined}"
            )
        finally:
            b.close()

    def test_drift_sync_state_fix_string_is_parseable(
        self, tmp_path: Path,
    ) -> None:
        """Same contract for the drift_sync_state hint."""
        from typer.testing import CliRunner

        from anvil.cli import app

        clock = _make_clock()
        b = _make_backend(tmp_path, clock)
        try:
            _setup_project(b)
            _setup_task(b, task_id="T001")
            mapping = SyncMapping(
                task_id="T001",
                external_system="github_issues",
                external_id="gh-1",
                last_synced_at=_T0,
                sync_state="conflict",
            )
            b.apply_sync_mapping(mapping)
            engine = ReconciliationEngine(b, state_dir=tmp_path, clock=clock)
            report = engine.scan()
            drifts = [d for d in report.discrepancies
                      if d.kind == DiscrepancyKind.drift_sync_state]
            assert len(drifts) == 1
            hint = drifts[0].suggested_fix

            assert "--task" in hint, f"hint missing --task: {hint!r}"
            assert "T001" in hint
            assert "sync provider" in hint, (
                f"hint must say `sync provider <id>`, not `sync <id>`: {hint!r}"
            )

            parts = hint.split()
            assert parts[0] == "anvil"
            runner = CliRunner()
            r = runner.invoke(app, parts[1:], catch_exceptions=False)
            combined = (r.output or "")
            assert "unexpected extra argument" not in combined.lower(), (
                f"hint failed to parse: {combined}"
            )
            assert "no such option" not in combined.lower(), (
                f"hint failed to parse: {combined}"
            )
        finally:
            b.close()
