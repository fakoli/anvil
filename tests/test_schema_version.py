"""schema_version exposure tests (T007/B11).

The current SCHEMA_VERSION is surfaced to tooling through:
- a public accessor ``schema.get_schema_version()``;
- a backend accessor ``SqliteBackend.get_schema_version()`` (the DB's stamped
  ``PRAGMA user_version``);
- the ``status`` command output (human line + ``--json`` data).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from anvil.cli import app
from anvil.state.schema import SCHEMA_VERSION, get_schema_version

runner = CliRunner()


def _invoke(tmp_path: Path, cmd: list[str]):  # type: ignore[no-untyped-def]
    original_cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        return runner.invoke(app, cmd, catch_exceptions=False)
    finally:
        os.chdir(original_cwd)


def _init(tmp_path: Path) -> None:
    res = _invoke(tmp_path, ["init", "--name", "Schema Version Project"])
    assert res.exit_code == 0, res.output


# ---------------------------------------------------------------------------
# Accessors
# ---------------------------------------------------------------------------


def test_get_schema_version_matches_constant() -> None:
    """The public accessor returns the current SCHEMA_VERSION constant."""
    assert get_schema_version() == SCHEMA_VERSION
    assert get_schema_version() == 28


def test_backend_get_schema_version_matches_constant(tmp_path: Path) -> None:
    """A freshly initialized DB stamps user_version == SCHEMA_VERSION."""
    from anvil.clock import SystemClock
    from anvil.state.sqlite import SqliteBackend

    state_dir = tmp_path / ".anvil"
    state_dir.mkdir()
    (state_dir / "events.jsonl").touch()
    backend = SqliteBackend(
        db_path=str(state_dir / "state.db"),
        events_path=str(state_dir / "events.jsonl"),
        clock=SystemClock(),
    )
    backend.initialize()
    try:
        assert backend.get_schema_version() == SCHEMA_VERSION
    finally:
        backend.close()


def test_v19_migration_adds_nullable_task_and_bundle_git_metadata(
    tmp_path: Path,
) -> None:
    import sqlite3

    from anvil.clock import SystemClock
    from anvil.state.sqlite import SqliteBackend

    state_dir = tmp_path / ".anvil"
    state_dir.mkdir()
    events_path = state_dir / "events.jsonl"
    events_path.touch()
    db_path = state_dir / "state.db"
    initial = SqliteBackend(
        db_path=str(db_path),
        events_path=str(events_path),
        clock=SystemClock(),
    )
    initial.initialize()
    initial.close()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("ALTER TABLE claims DROP COLUMN git_metadata")
        conn.execute("ALTER TABLE bundle_claims DROP COLUMN git_metadata")
        conn.execute("PRAGMA user_version = 19")
        conn.commit()
    finally:
        conn.close()

    migrated = SqliteBackend(
        db_path=str(db_path),
        events_path=str(events_path),
        clock=SystemClock(),
    )
    migrated.initialize()
    try:
        assert migrated.get_schema_version() == 28
        conn = migrated._require_conn()  # noqa: SLF001
        for table in ("claims", "bundle_claims"):
            columns = {
                row[1] for row in conn.execute(f"PRAGMA table_info({table})")
            }
            assert "git_metadata" in columns
    finally:
        migrated.close()


def test_v21_migration_adds_nullable_root_set_claim_binding(
    tmp_path: Path,
) -> None:
    """The additive v21->v22 step preserves legacy claim projections."""
    import sqlite3

    from anvil.clock import SystemClock
    from anvil.state.sqlite import SqliteBackend

    state_dir = tmp_path / ".anvil"
    state_dir.mkdir()
    events_path = state_dir / "events.jsonl"
    events_path.touch()
    db_path = state_dir / "state.db"
    initial = SqliteBackend(
        db_path=str(db_path),
        events_path=str(events_path),
        clock=SystemClock(),
    )
    initial.initialize()
    initial.close()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("ALTER TABLE claims DROP COLUMN root_set")
        conn.execute("PRAGMA user_version = 21")
        conn.commit()
    finally:
        conn.close()

    migrated = SqliteBackend(
        db_path=str(db_path),
        events_path=str(events_path),
        clock=SystemClock(),
    )
    migrated.initialize()
    try:
        assert migrated.get_schema_version() == SCHEMA_VERSION == 28
        columns = {
            row[1]
            for row in migrated._require_conn().execute("PRAGMA table_info(claims)")  # noqa: SLF001
        }
        assert "root_set" in columns
    finally:
        migrated.close()


def _setup_cli_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, num_tasks: int = 1
) -> Path:
    """Initialize a project via CLI with an approved PRD and ready task(s)."""
    from anvil.cli._helpers import _resolve_state_dir

    monkeypatch.chdir(tmp_path)
    _init(tmp_path)
    state_dir = _resolve_state_dir(tmp_path)
    tasks_md = []
    for idx in range(1, num_tasks + 1):
        tid = f"T{idx:03d}"
        tasks_md.append(
            f"### {tid}: Task {tid}\n\n"
            "**Feature:** F001\n\n"
            "Body.\n\n"
            "**Acceptance criteria:**\n\n- Ok.\n\n"
            "**Verification:**\n\n- `echo ok`\n"
        )
    (state_dir / "prd.md").write_text(
        "# PRD\n\n## Summary\n\nMigration and replay fixture.\n\n"
        "## Goals\n\n- Verify schema v27.\n\n"
        "## Requirements\n\n- R001: Persist observed files.\n\n"
        "## Features\n\n### F001: Core\n\n**Requirements:** R001\n\n"
        "## Tasks\n\n" + "\n".join(tasks_md),
        encoding="utf-8",
    )
    for cmd in (
        ["prd", "parse"],
        ["prd", "review"],
        ["prd", "review", "--approve"],
        ["plan", "--no-llm"],
        ["score"],
        ["review", "tasks"],
    ):
        res = _invoke(tmp_path, cmd)
        assert res.exit_code == 0, f"{cmd}: {res.output}"
    return state_dir


def test_v26_migration_adds_nullable_observed_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The additive v26->v27 migration adds evidence.observed_files and
    preserves historical evidence projections and their review digests."""
    import sqlite3

    from anvil.cli._helpers import _resolve_project_dir
    from anvil.clock import SystemClock
    from anvil.state.hashing import domain_separated_sha256
    from anvil.state.models import supporting_evidence_digest
    from anvil.state.sqlite import SqliteBackend

    state_dir = _setup_cli_project(tmp_path, monkeypatch, num_tasks=1)
    assert _invoke(tmp_path, ["claim", "T001", "--actor", "agent-a"]).exit_code == 0
    sub_res = _invoke(
        tmp_path,
        ["submit", "T001", "--actor", "agent-a", "--commands", "echo ok", "--files-changed", "src/a.py"],
    )
    assert sub_res.exit_code == 0, sub_res.output

    events_path = state_dir / "events.jsonl"
    db_path = state_dir / "state.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("ALTER TABLE evidence DROP COLUMN observed_files")
        conn.execute("PRAGMA user_version = 26")
        conn.commit()
    finally:
        conn.close()

    migrated = SqliteBackend(
        db_path=str(db_path),
        events_path=str(events_path),
        clock=SystemClock(),
        project_root=_resolve_project_dir(tmp_path),
    )
    migrated.initialize()
    try:
        assert migrated.get_schema_version() == SCHEMA_VERSION == 28
        columns = {
            row[1]
            for row in migrated._require_conn().execute("PRAGMA table_info(evidence)")  # noqa: SLF001
        }
        assert "observed_files" in columns
        ev = migrated.get_latest_evidence("T001")
        assert ev is not None
        assert ev.observed_files is None
        pre_v27_payload = ev.model_dump(mode="json")
        pre_v27_payload.pop("observed_files", None)
        assert supporting_evidence_digest(ev) == domain_separated_sha256(
            b"anvil.task-review-evidence.v1\0", pre_v27_payload
        )
    finally:
        migrated.close()


def test_v27_migration_adds_task_revision_and_preserves_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The additive v27->v28 migration adds tasks.revision and preserves unrevised digests."""
    import sqlite3

    from anvil.cli._helpers import _resolve_project_dir
    from anvil.clock import SystemClock
    from anvil.state.models import task_snapshot_revision
    from anvil.state.sqlite import SqliteBackend

    state_dir = _setup_cli_project(tmp_path, monkeypatch, num_tasks=1)
    db_path = state_dir / "state.db"
    events_path = state_dir / "events.jsonl"
    before_backend = SqliteBackend(
        db_path=str(db_path),
        events_path=str(events_path),
        clock=SystemClock(),
        project_root=_resolve_project_dir(tmp_path),
    )
    before_backend.initialize()
    try:
        before_task = before_backend.get_task("T001")
        assert before_task is not None
        expected_digest = task_snapshot_revision(before_task)
    finally:
        before_backend.close()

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
        project_root=_resolve_project_dir(tmp_path),
    )
    migrated.initialize()
    try:
        assert migrated.get_schema_version() == SCHEMA_VERSION == 28
        columns = {
            row[1]
            for row in migrated._require_conn().execute("PRAGMA table_info(tasks)")  # noqa: SLF001
        }
        assert "revision" in columns
        task = migrated.get_task("T001")
        assert task is not None
        assert task.revision == 1
        assert "revision" not in task.model_dump(mode="json")
        assert task_snapshot_revision(task) == expected_digest
    finally:
        migrated.close()


def test_v27_observed_files_replay_equivalence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replay rebuild matches live state across omitted/pre-v27 observed_files
    and v27 persisted observed_files evidence submissions (#299)."""
    import subprocess

    from anvil.cli._helpers import _open_backend, _resolve_project_dir
    from anvil.clock import SystemClock
    from anvil.state.snapshot import serialize_state
    from anvil.state.sqlite import SqliteBackend

    subprocess.run(["git", "init", "-b", "main", str(tmp_path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "tests@example.invalid"], cwd=tmp_path, check=True
    )
    subprocess.run(
        ["git", "config", "user.name", "Anvil Tests"], cwd=tmp_path, check=True
    )
    (tmp_path / "README.md").write_text("init\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text(".anvil/\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md", ".gitignore"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=tmp_path, check=True)

    state_dir = _setup_cli_project(tmp_path, monkeypatch, num_tasks=2)

    # T001: claimed on main with no committed diff -> observed_files omitted/None,
    # then accepted so supporting_evidence_digest binds pre-v27 evidence shape.
    assert _invoke(tmp_path, ["claim", "T001", "--actor", "agent-a"]).exit_code == 0
    sub1 = _invoke(
        tmp_path,
        ["submit", "T001", "--actor", "agent-a", "--commands", "echo ok", "--files-changed", "src/a.py"],
    )
    assert sub1.exit_code == 0, sub1.output
    app1 = _invoke(tmp_path, ["apply", "T001", "--approve", "--reviewer", "human"])
    assert app1.exit_code == 0, app1.output

    # T002: branch with real committed changes -> observed_files persisted.
    subprocess.run(["git", "checkout", "-b", "agent/t002"], cwd=tmp_path, check=True, capture_output=True)
    assert _invoke(tmp_path, ["claim", "T002", "--actor", "agent-b"]).exit_code == 0
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_b.py").write_text("def test_b(): pass\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/b.py", "tests/test_b.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "t002 work"], cwd=tmp_path, check=True)
    sub2 = _invoke(
        tmp_path,
        ["submit", "T002", "--actor", "agent-b", "--commands", "echo ok", "--files-changed", "src/b.py"],
    )
    assert sub2.exit_code == 0, sub2.output

    events_path = state_dir / "events.jsonl"
    live = _open_backend(state_dir, project_root=_resolve_project_dir(tmp_path))
    try:
        ev1 = live.get_latest_evidence("T001")
        ev2 = live.get_latest_evidence("T002")
        assert ev1 is not None and ev1.observed_files is None
        assert ev2 is not None and ev2.observed_files == ["src/b.py", "tests/test_b.py"]
        live_snapshot = serialize_state(live)
    finally:
        live.close()

    rebuilt = SqliteBackend(
        db_path=str(state_dir / "rebuilt.db"),
        events_path=str(events_path),
        clock=SystemClock(),
        project_root=_resolve_project_dir(tmp_path),
    )
    try:
        rebuilt.replay_from_empty(str(events_path))
        assert serialize_state(rebuilt) == live_snapshot
        rebuilt_ev1 = rebuilt.get_latest_evidence("T001")
        rebuilt_ev2 = rebuilt.get_latest_evidence("T002")
        assert rebuilt_ev1 is not None and rebuilt_ev1.observed_files is None
        assert rebuilt_ev2 is not None and rebuilt_ev2.observed_files == [
            "src/b.py",
            "tests/test_b.py",
        ]
    finally:
        rebuilt.close()


def test_v27_omits_null_observed_files_and_preserves_invalidation_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Evidence.model_dump omits observed_files when None, preserving pre-v27
    acceptance-invalidation binding digests across live apply and replay."""
    from datetime import UTC, datetime

    from anvil.cli._helpers import _open_backend, _resolve_project_dir
    from anvil.clock import SystemClock
    from anvil.state.models import Evidence
    from anvil.state.payloads import AcceptedAttemptInvalidation
    from anvil.state.snapshot import serialize_state
    from anvil.state.sqlite import SqliteBackend

    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    legacy_ev = Evidence(
        id="EV0001",
        task_id="T001",
        claim_id="C001",
        submitted_at=now,
        submitted_by="agent-a",
    )
    assert "observed_files" not in legacy_ev.model_dump(mode="json")
    v27_ev = legacy_ev.model_copy(update={"observed_files": ["src/a.py"]})
    assert v27_ev.model_dump(mode="json")["observed_files"] == ["src/a.py"]

    state_dir = _setup_cli_project(tmp_path, monkeypatch, num_tasks=1)
    assert _invoke(tmp_path, ["claim", "T001", "--actor", "agent-a"]).exit_code == 0
    sub_res = _invoke(
        tmp_path,
        ["submit", "T001", "--actor", "agent-a", "--commands", "echo ok", "--files-changed", "src/a.py"],
    )
    assert sub_res.exit_code == 0, sub_res.output
    app_res = _invoke(tmp_path, ["apply", "T001", "--approve", "--reviewer", "human"])
    assert app_res.exit_code == 0, app_res.output

    events_path = state_dir / "events.jsonl"
    live = _open_backend(state_dir, project_root=_resolve_project_dir(tmp_path))
    try:
        binding = live.acceptance_invalidation_binding("T001")
        reference = AcceptedAttemptInvalidation(
            accepted_event_id=binding["accepted_event_id"],
            binding_digest=binding["binding_digest"],
            decision_id="invalidation-v27-regression",
            reason="Preserve pre-v27 acceptance invalidation binding replay.",
            evidence_gap_reference="review/gap.json",
            evidence_gap_sha256="a" * 64,
            evidence_gap_reviewed_by="human",
            confirmed=True,
        )
        live.invalidate_task_acceptance(
            task_id="T001",
            reviewer="human",
            reference=reference,
            timestamp=now,
        )
        live_snapshot = serialize_state(live)
    finally:
        live.close()

    rebuilt = SqliteBackend(
        db_path=str(state_dir / "rebuilt.db"),
        events_path=str(events_path),
        clock=SystemClock(),
        project_root=_resolve_project_dir(tmp_path),
    )
    try:
        rebuilt.replay_from_empty(str(events_path))
        assert serialize_state(rebuilt) == live_snapshot
    finally:
        rebuilt.close()


# ---------------------------------------------------------------------------
# status surfaces schema_version
# ---------------------------------------------------------------------------


def test_status_json_includes_schema_version(tmp_path: Path) -> None:
    """status --json data carries schema_version == SCHEMA_VERSION."""
    _init(tmp_path)
    res = _invoke(tmp_path, ["status", "--json"])
    assert res.exit_code == 0, res.output
    env = json.loads(res.stdout.strip())
    assert env["ok"] is True
    assert env["command"] == "status"
    assert env["data"]["schema_version"] == SCHEMA_VERSION
    # The DB-stamped version is surfaced too and matches on a healthy project.
    assert env["data"]["db_schema_version"] == SCHEMA_VERSION


def test_status_human_includes_schema_version(tmp_path: Path) -> None:
    """Human status output shows the Schema line with the version number."""
    _init(tmp_path)
    res = _invoke(tmp_path, ["status"])
    assert res.exit_code == 0, res.output
    assert "Schema:" in res.output
    assert str(SCHEMA_VERSION) in res.output


# ---------------------------------------------------------------------------
# read_db_schema_version reads the TRUE on-disk version without migrating
# ---------------------------------------------------------------------------


def _stamp_user_version(state_dir: Path, version: int) -> None:
    """Force PRAGMA user_version on the project's state.db (out of band)."""
    import sqlite3

    conn = sqlite3.connect(str(state_dir / "state.db"))
    try:
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
    finally:
        conn.close()


def test_read_db_schema_version_returns_zero_for_missing_db(
    tmp_path: Path,
) -> None:
    """A non-existent db reports user_version 0 (SQLite's default)."""
    from anvil.state.sqlite import read_db_schema_version

    assert read_db_schema_version(str(tmp_path / "nope.db")) == 0


def test_read_db_schema_version_does_not_migrate(tmp_path: Path) -> None:
    """The standalone read reports the TRUE on-disk version, unmigrated."""
    from anvil.state.sqlite import read_db_schema_version

    _init(tmp_path)
    state_dir = tmp_path / ".anvil"
    _stamp_user_version(state_dir, 3)

    # Reads v3 (pre-migration) — NOT the code SCHEMA_VERSION.
    assert read_db_schema_version(str(state_dir / "state.db")) == 3
    # And the read is read-only: the on-disk version is untouched afterward.
    assert read_db_schema_version(str(state_dir / "state.db")) == 3


def _state_manifest(root: Path) -> dict[str, tuple[int, str]]:
    """Observe byte identity without opening raw DB files beside retained SQLite."""
    import hashlib

    from tests.test_cli import _recursive_file_manifest

    return {name: (len(content), hashlib.sha256(content).hexdigest())
            for name, content in _recursive_file_manifest(root).items()}


def _copy_live_wal_fixture(
    tmp_path: Path, *, version: int, include_shm: bool
) -> Path:
    """Copy an uncheckpointed WAL database while its writer remains open."""
    import sqlite3

    from anvil.state.file_inspection import BoundedFileInspection

    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    seed_db = seed_dir / "state.db"
    conn = sqlite3.connect(seed_db)
    try:
        assert conn.execute("PRAGMA journal_mode = WAL").fetchone()[0] == "wal"
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        conn.execute("CREATE TABLE sentinel (value TEXT NOT NULL)")
        conn.execute("INSERT INTO sentinel VALUES ('uncheckpointed')")
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()

        state_dir = tmp_path / "state"
        with BoundedFileInspection() as inspection:
            inspection.copy_tree(seed_dir, state_dir)
        if not include_shm:
            (state_dir / "state.db-shm").unlink(missing_ok=True)
        (state_dir / "events.jsonl").write_text("sentinel-event\n", encoding="utf-8")
        return state_dir
    finally:
        conn.close()


@pytest.mark.parametrize("committed_version", [SCHEMA_VERSION, SCHEMA_VERSION + 1])
@pytest.mark.parametrize("checkpoint_window", ["before_exists", "after_exists"])
def test_schema_probe_retries_checkpoint_removed_wal_and_rereads_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed_version: int,
    checkpoint_window: str,
) -> None:
    """Last-close checkpoint can remove WAL before or after its existence check."""
    import sqlite3

    from anvil.state._schema_file_reader import _read_db_schema_version_in_worker
    from tests.test_cli import _recursive_file_manifest

    database = tmp_path / "state.db"
    wal_path = Path(f"{database}-wal")
    writer = sqlite3.connect(database)
    writer.execute("PRAGMA journal_mode = WAL")
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute("CREATE TABLE sentinel (value INTEGER NOT NULL)")
    writer.execute(f"PRAGMA user_version = {committed_version - 1}")
    writer.commit()
    writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    writer.execute(f"PRAGMA user_version = {committed_version}")
    writer.commit()
    initial_bytes = _recursive_file_manifest(tmp_path)
    assert int.from_bytes(initial_bytes["state.db"][60:64], "big") == committed_version - 1
    writer.close()
    checkpointed_database = database.read_bytes()
    # Replay the actual checkpoint byte transition against private files. The
    # worker algorithm is tested here without retaining any SQLite descriptor.
    database.write_bytes(initial_bytes["state.db"])
    wal_path.write_bytes(initial_bytes["state.db-wal"])

    original_exists = Path.exists
    wal_observations = []
    checkpoint_manifest = {}

    def close_writer_after_wal_exists(path: Path) -> bool:
        existed = original_exists(path)
        if path == wal_path:
            wal_observations.append(existed)
            if len(wal_observations) == 1:
                assert existed
                database.write_bytes(checkpointed_database)
                wal_path.unlink()
                assert not original_exists(wal_path)
                checkpoint_manifest.update(_state_manifest(tmp_path))
                if checkpoint_window == "before_exists":
                    return original_exists(path)
        return existed

    monkeypatch.setattr(Path, "exists", close_writer_after_wal_exists)
    assert _read_db_schema_version_in_worker(database) == committed_version
    assert wal_observations == [True, False]
    assert _state_manifest(tmp_path) == checkpoint_manifest


@pytest.mark.parametrize("error_type", [FileNotFoundError, PermissionError])
def test_schema_probe_exhausts_bounded_io_retries_without_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_type: type[OSError],
) -> None:
    from anvil.state._schema_file_reader import _read_db_schema_version_in_worker
    from anvil.state.backend import SchemaProbeFailed

    state_dir = _copy_live_wal_fixture(
        tmp_path, version=SCHEMA_VERSION + 1, include_shm=False,
    )
    database = state_dir / "state.db"
    wal_path = Path(f"{database}-wal")
    before = _state_manifest(state_dir)
    original_open = Path.open
    wal_open_attempts = []

    def refuse_wal_open(path: Path, *args, **kwargs):
        if path == wal_path:
            wal_open_attempts.append(path)
            raise error_type("injected unavailable WAL")
        return original_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", refuse_wal_open)
        with pytest.raises(SchemaProbeFailed) as raised:
            _read_db_schema_version_in_worker(database)
    assert isinstance(raised.value.__cause__, error_type)
    assert len(wal_open_attempts) == 3
    assert _state_manifest(state_dir) == before


def _create_hot_rollback_journal(tmp_path: Path, *, version: int) -> Path:
    """Crash a subprocess mid-transaction, leaving a genuine hot journal."""
    import sqlite3
    import subprocess
    import sys

    state_dir = tmp_path / "hot-journal-state"
    state_dir.mkdir()
    db_path = state_dir / "state.db"
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA journal_mode = DELETE").fetchone()[0] == "delete"
        conn.execute("CREATE TABLE payload (value BLOB NOT NULL)")
        conn.execute("INSERT INTO payload VALUES (zeroblob(1048576))")
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()

    script = (
        "import os, sqlite3, sys; "
        "c=sqlite3.connect(sys.argv[1]); "
        "c.execute('PRAGMA journal_mode=DELETE'); "
        "c.execute('PRAGMA synchronous=FULL'); "
        "c.execute('PRAGMA cache_size=1'); "
        "c.execute('BEGIN IMMEDIATE'); "
        "c.execute(\"UPDATE payload SET value=randomblob(1048576)\"); "
        "os._exit(0)"
    )
    completed = subprocess.run([sys.executable, "-c", script, str(db_path)], check=False)
    assert completed.returncode == 0
    journal_path = Path(f"{db_path}-journal")
    assert journal_path.exists()
    assert journal_path.stat().st_size > 512
    (state_dir / "events.jsonl").write_text("sentinel-event\n", encoding="utf-8")
    return state_dir


def test_future_delete_schema_refuses_before_mutation(tmp_path: Path) -> None:
    """A future rollback-mode database is byte-identical after initialize refusal."""
    import sqlite3

    from anvil.clock import SystemClock
    from anvil.state.backend import SchemaMismatch
    from anvil.state.sqlite import SqliteBackend

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "state.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    (state_dir / "events.jsonl").write_text("sentinel-event\n", encoding="utf-8")
    before = _state_manifest(state_dir)

    backend = SqliteBackend(
        db_path=str(db_path),
        events_path=str(state_dir / "events.jsonl"),
        clock=SystemClock(),
    )
    with pytest.raises(SchemaMismatch) as raised:
        backend.initialize()

    assert raised.value.actual == SCHEMA_VERSION + 1
    assert raised.value.expected == SCHEMA_VERSION
    assert raised.value.direction == "newer"
    assert "delete state.db to start fresh" not in str(raised.value).lower()
    assert "do not delete state" in str(raised.value).lower()
    assert backend._conn is None  # noqa: SLF001
    assert _state_manifest(state_dir) == before


def test_future_hot_rollback_journal_refuses_without_live_recovery(tmp_path: Path) -> None:
    """Hot-journal recovery happens only on a disposable byte-stable copy."""
    from anvil.clock import SystemClock
    from anvil.state.backend import SchemaMismatch
    from anvil.state.sqlite import SqliteBackend, read_db_schema_version

    state_dir = _create_hot_rollback_journal(
        tmp_path,
        version=SCHEMA_VERSION + 1,
    )
    before = _state_manifest(state_dir)
    assert read_db_schema_version(state_dir / "state.db") == SCHEMA_VERSION + 1
    assert _state_manifest(state_dir) == before

    backend = SqliteBackend(
        db_path=str(state_dir / "state.db"),
        events_path=str(state_dir / "events.jsonl"),
        clock=SystemClock(),
    )
    with pytest.raises(SchemaMismatch, match="newer"):
        backend.initialize()

    assert backend._conn is None  # noqa: SLF001
    assert _state_manifest(state_dir) == before


@pytest.mark.parametrize("include_shm", [False, True])
def test_future_wal_schema_refuses_without_touching_live_sidecars(
    tmp_path: Path, include_shm: bool
) -> None:
    """Uncheckpointed WAL user_version is read from a disposable stable copy."""
    from anvil.clock import SystemClock
    from anvil.state.backend import SchemaMismatch
    from anvil.state.sqlite import SqliteBackend, read_db_schema_version

    state_dir = _copy_live_wal_fixture(
        tmp_path,
        version=SCHEMA_VERSION + 1,
        include_shm=include_shm,
    )
    before = _state_manifest(state_dir)
    assert read_db_schema_version(state_dir / "state.db") == SCHEMA_VERSION + 1

    backend = SqliteBackend(
        db_path=str(state_dir / "state.db"),
        events_path=str(state_dir / "events.jsonl"),
        clock=SystemClock(),
    )
    with pytest.raises(SchemaMismatch, match="newer"):
        backend.initialize()

    assert backend._conn is None  # noqa: SLF001
    assert _state_manifest(state_dir) == before


def test_future_wal_appearing_between_probes_never_reaches_live_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The serialized confirmation catches a WAL that races the first probe."""
    import sqlite3

    import anvil.state.sqlite as sqlite_backend
    from anvil.clock import SystemClock
    from anvil.state.backend import SchemaProbeFailed
    from anvil.state.sqlite import SqliteBackend

    state_dir = tmp_path / "racing-wal"
    state_dir.mkdir()
    db_path = state_dir / "state.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("CREATE TABLE sentinel (value INTEGER NOT NULL)")
        conn.execute("INSERT INTO sentinel VALUES (1)")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    (state_dir / "events.jsonl").write_text("sentinel-event\n", encoding="utf-8")

    original_probe = sqlite_backend.read_db_schema_version
    calls = 0
    writer: sqlite3.Connection | None = None
    raced_manifest: dict[str, tuple[int, str]] = {}

    def race_once(path: str | os.PathLike[str]) -> int:
        nonlocal calls, writer, raced_manifest
        calls += 1
        if calls == 1:
            writer = sqlite3.connect(db_path)
            writer.execute("PRAGMA journal_mode = WAL")
            writer.execute("PRAGMA wal_autocheckpoint = 0")
            if hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE"):
                writer.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            writer.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
            writer.execute("UPDATE sentinel SET value = 2")
            writer.commit()
            raced_manifest = _state_manifest(state_dir)
            return SCHEMA_VERSION
        return original_probe(path)

    backend = SqliteBackend(
        db_path=str(db_path),
        events_path=str(state_dir / "events.jsonl"),
        clock=SystemClock(),
        schema_probe_fn=race_once,
    )
    try:
        with pytest.raises(SchemaProbeFailed, match="changed during"):
            backend.initialize()
        assert calls == 2
        assert backend._conn is None  # noqa: SLF001
        assert _state_manifest(state_dir) == raced_manifest
    finally:
        if writer is not None:
            writer.close()


def test_unreadable_wal_probe_fails_closed_without_live_fallback(
    tmp_path: Path,
) -> None:
    """A corrupt WAL fails closed without retrying through live SQLite state."""
    from anvil.clock import SystemClock
    from anvil.state.backend import SchemaProbeFailed
    from anvil.state.sqlite import SqliteBackend

    state_dir = _copy_live_wal_fixture(
        tmp_path,
        version=SCHEMA_VERSION,
        include_shm=False,
    )
    wal_path = state_dir / "state.db-wal"
    wal = bytearray(wal_path.read_bytes())
    wal[24] ^= 0xFF
    wal_path.write_bytes(wal)
    before = _state_manifest(state_dir)
    backend = SqliteBackend(
        db_path=str(state_dir / "state.db"),
        events_path=str(state_dir / "events.jsonl"),
        clock=SystemClock(),
    )
    with pytest.raises(SchemaProbeFailed, match="inspection failed"):
        backend.initialize()

    assert backend._conn is None  # noqa: SLF001
    assert _state_manifest(state_dir) == before


def test_schema_initialize_lock_is_reentrant_across_nested_paths(
    tmp_path: Path,
) -> None:
    """A nested A-to-B-to-A replay reuses A's existing OS-lock ownership."""
    from anvil.state.sqlite import _schema_initialization_lock

    a_db = str(tmp_path / "a.db")
    a_events = str(tmp_path / "a.events.jsonl")
    b_db = str(tmp_path / "b.db")
    b_events = str(tmp_path / "b.events.jsonl")
    with _schema_initialization_lock(a_db, a_events):
        with _schema_initialization_lock(b_db, b_events):
            with _schema_initialization_lock(a_db, a_events):
                pass


def test_schema_initialize_lock_keeps_one_cross_process_token(
    tmp_path: Path,
) -> None:
    """Creating state.db mid-initialize cannot move a contender to another lock."""
    import subprocess
    import sys
    import time

    db_path = tmp_path / "state.db"
    events_path = tmp_path / "events.jsonl"
    locked = tmp_path / "locked"
    release = tmp_path / "release"
    acquired = tmp_path / "acquired"
    first_script = f"""
import time
from pathlib import Path
from anvil.state.sqlite import _schema_initialization_lock
with _schema_initialization_lock({str(db_path)!r}, {str(events_path)!r}):
    Path({str(db_path)!r}).touch()
    Path({str(locked)!r}).touch()
    deadline = time.monotonic() + 10
    while not Path({str(release)!r}).exists():
        if time.monotonic() > deadline:
            raise SystemExit('release timeout')
        time.sleep(0.01)
"""
    second_script = f"""
from pathlib import Path
from anvil.state.sqlite import _schema_initialization_lock
with _schema_initialization_lock({str(db_path)!r}, {str(events_path)!r}):
    Path({str(acquired)!r}).touch()
"""
    first = subprocess.Popen(
        [sys.executable, "-c", first_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    second: subprocess.Popen[bytes] | None = None
    try:
        deadline = time.monotonic() + 10
        while not locked.exists():
            if first.poll() is not None:
                _, stderr = first.communicate()
                pytest.fail(f"first initializer exited early: {stderr.decode()}")
            if time.monotonic() > deadline:
                pytest.fail("first initializer did not acquire schema lock")
            time.sleep(0.01)

        second = subprocess.Popen(
            [sys.executable, "-c", second_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        time.sleep(0.25)
        assert not acquired.exists()
        release.touch()
        first.communicate(timeout=10)
        second.communicate(timeout=10)
        assert first.returncode == 0
        assert second.returncode == 0
        assert acquired.exists()
    finally:
        release.touch(exist_ok=True)
        for process in (first, second):
            if process is not None and process.poll() is None:
                process.kill()
                process.communicate()


# ---------------------------------------------------------------------------
# MUST-FIX 2: status reports an un-migratable schema cleanly (no traceback)
# ---------------------------------------------------------------------------


def test_status_unknown_schema_version_clean_error_human(tmp_path: Path) -> None:
    """user_version=99 -> status exits 1 with a clean 'Error:' line, no traceback."""
    _init(tmp_path)
    _stamp_user_version(tmp_path / ".anvil", 99)

    # catch_exceptions defaults True here so an UNCAUGHT exception would surface
    # as res.exception (a traceback) rather than a clean exit — we assert none.
    res = _invoke(tmp_path, ["status"])
    assert res.exit_code == 1, res.output
    assert res.exception is None or isinstance(res.exception, SystemExit), (
        f"status raised a traceback: {res.exception!r}"
    )
    combined = res.output + (getattr(res, "stderr", "") or "")
    assert "Error:" in combined
    assert "99" in combined


def test_status_unknown_schema_version_clean_error_json(tmp_path: Path) -> None:
    """user_version=99 -> status --json returns a schema_mismatch envelope, exit 1."""
    _init(tmp_path)
    _stamp_user_version(tmp_path / ".anvil", 99)

    res = _invoke(tmp_path, ["status", "--json"])
    assert res.exit_code == 1, res.output
    assert res.exception is None or isinstance(res.exception, SystemExit), (
        f"status --json raised a traceback: {res.exception!r}"
    )
    env = json.loads(res.stdout.strip())
    assert env["ok"] is False
    assert env["command"] == "status"
    assert env["error"]["code"] == "schema_mismatch"
    assert env["error"]["message"]


def test_status_hook_format_unknown_schema_version_exits_zero(
    tmp_path: Path,
) -> None:
    """Hook safety: a bad schema must not fail the SessionStart hook."""
    _init(tmp_path)
    _stamp_user_version(tmp_path / ".anvil", 99)

    res = _invoke(tmp_path, ["status", "--hook-format"])
    assert res.exit_code == 0, res.output
    line = res.output.strip()
    assert line.startswith("schema_mismatch ")
    assert f"supported-schema:{SCHEMA_VERSION}" in line
    assert "database-schema:99" in line
    assert "prd-status:" not in line


@pytest.mark.parametrize(
    ("arguments", "expected_code", "expected_output"),
    [
        (["status", "--json"], 1, "schema_probe_failed"),
        (["status", "--hook-format"], 0, "schema_probe_failed"),
    ],
)
def test_status_translates_schema_probe_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
    expected_code: int,
    expected_output: str,
) -> None:
    """Probe refusal remains typed for JSON and non-blocking for SessionStart."""
    from anvil.state.backend import SchemaProbeFailed

    _init(tmp_path)

    def fail_probe(
        _probe: object, _path: str | os.PathLike[str]
    ) -> int:
        raise SchemaProbeFailed("Database schema probe refused safely.")

    monkeypatch.setattr("anvil.cli._helpers.BoundedSchemaProbe.__call__", fail_probe)
    result = _invoke(tmp_path, arguments)

    assert result.exit_code == expected_code, result.output
    if "--json" in arguments:
        envelope = json.loads(result.stdout)
        assert envelope["error"]["code"] == expected_output
    else:
        assert result.output.strip().startswith(expected_output + " ")
