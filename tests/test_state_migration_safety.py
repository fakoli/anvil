"""Migration admission and recovery are shared by CLI and normal engine open."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from typer.testing import CliRunner

from anvil.cli import app
from anvil.clock import FrozenClock
from anvil.state.backend import SchemaMismatch, SchemaProbeFailed
from anvil.state.snapshot import serialize_state
from anvil.state.sqlite import SqliteBackend
from tests.test_bundle_scope_migration import _seed_claim
from tests.test_bundle_state import _T0, _backend, _create_bundle, _event, _seed


def _files(root: Path) -> dict[str, bytes]:
    from tests.test_cli import _recursive_file_manifest

    return {name: content for name, content in _recursive_file_manifest(root).items()
            if "/" not in name}


def _older_state(root: Path) -> Path:
    state = root / ".anvil"
    state.mkdir()
    backend = _backend(state)
    _seed(backend)
    backend.close()
    with closing(sqlite3.connect(state / "state.db")) as connection:
        connection.execute("PRAGMA user_version = 25")
        connection.commit()
    (state / "config.yaml").write_text("events_storage: local\n", encoding="utf-8")
    return state


def _invoke(root: Path, monkeypatch, arguments: list[str]):
    monkeypatch.chdir(root)
    monkeypatch.setenv("ANVIL_ROOT", str(root))
    monkeypatch.setenv("ANVIL_STATE_LAYOUT", "local")
    return CliRunner().invoke(app, arguments)


def test_private_snapshot_streams_and_detects_same_metadata_changes(tmp_path, monkeypatch):
    from anvil.state._file_inspection_worker import _copy_database

    database = tmp_path / "state.db"
    database.write_bytes(b"before")
    original_stat = database.stat()
    real_copy = shutil.copyfile
    copies = []

    def change_after_first_copy(source, destination):
        real_copy(source, destination)
        copies.append(source)
        if len(copies) == 1:
            database.write_bytes(b"after!")
            os.utime(database, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

    def reject_whole_file_read(path):
        pytest.fail("private snapshot must stream file content")

    monkeypatch.setattr(shutil, "copyfile", change_after_first_copy)
    monkeypatch.setattr(Path, "read_bytes", reject_whole_file_read)
    snapshot = tmp_path / "snapshot.db"
    _copy_database(database, snapshot)
    with snapshot.open("rb") as source:
        assert source.read() == b"after!"
    assert len(copies) == 2


@pytest.mark.parametrize("sidecar_suffix", ["-wal", "-journal"])
def test_private_snapshot_retries_changed_sidecar_set(tmp_path, monkeypatch, sidecar_suffix):
    from anvil.state._file_inspection_worker import _copy_database

    database = tmp_path / "state.db"
    database.write_bytes(b"database")
    sidecar = Path(f"{database}{sidecar_suffix}")
    sidecar.write_bytes(b"sidecar")
    real_copy = shutil.copyfile
    database_copies = []

    def remove_copied_sidecar(source, destination):
        real_copy(source, destination)
        if source == sidecar:
            sidecar.unlink()
        elif source == database:
            database_copies.append(source)

    monkeypatch.setattr(shutil, "copyfile", remove_copied_sidecar)
    snapshot = tmp_path / "snapshot.db"
    _copy_database(database, snapshot)
    assert snapshot.read_bytes() == b"database"
    assert not Path(f"{snapshot}{sidecar_suffix}").exists()
    assert len(database_copies) == 2


@pytest.mark.parametrize("only_bundle_custody", [False, True])
def test_normal_open_refuses_active_custody_without_live_mutation(tmp_path, only_bundle_custody):
    backend, _, _ = _seed_claim(tmp_path)
    backend.close()
    with closing(sqlite3.connect(tmp_path / "state.db")) as connection:
        connection.execute("PRAGMA user_version = 25")
        connection.commit()
        if only_bundle_custody:
            # A malformed legacy projection must not hide the public bundle lease.
            connection.execute("UPDATE claims SET status = 'released'")
            connection.commit()
    before = _files(tmp_path)
    with pytest.raises(SchemaProbeFailed, match="Active task or bundle custody"):
        _backend(tmp_path)
    assert _files(tmp_path) == before


@pytest.mark.parametrize("projection_is_active", [False, True])
def test_migration_refuses_custody_when_log_and_projection_disagree(
    tmp_path, monkeypatch, projection_is_active,
):
    """Either side of a claim/release crash blocks preview and every apply path."""
    from anvil.bundles.manager import BundleManager
    from anvil.roots.registry import RootSetRegistry

    state = tmp_path / ".anvil"
    state.mkdir()
    backend = _backend(state)
    _seed(backend)
    _create_bundle(backend)
    monkeypatch.setattr(
        "anvil.roots.registry.RootSetRegistry",
        lambda: RootSetRegistry(tmp_path / "native-home"),
    )
    manager = BundleManager(
        backend, FrozenClock(_T0), actor="codex-main", project_root=tmp_path,
    )
    if projection_is_active:
        manager.claim("B001")
    saved_projection = state / "before-crash.db"
    with closing(sqlite3.connect(saved_projection)) as saved:
        backend._require_conn().backup(saved)
        saved.execute("PRAGMA journal_mode=DELETE")
        saved.execute("PRAGMA user_version=25")
    if projection_is_active:
        manager.release("B001", reason="Release logged before projection crash")
    else:
        manager.claim("B001")
    backend.close()
    shutil.copyfile(saved_projection, state / "state.db")
    for suffix in ("-wal", "-shm"):
        (state / f"state.db{suffix}").unlink(missing_ok=True)
    (state / "config.yaml").write_text("events_storage: local\n", encoding="utf-8")
    before = _files(state)
    with pytest.raises(SchemaProbeFailed, match="Active task or bundle custody"):
        _backend(state)
    assert _files(state) == before
    for options in (["--json"], ["--yes", "--json"]):
        result = _invoke(tmp_path, monkeypatch, ["migrate", "state", *options])
        assert result.exit_code == 1, result.output
        assert json.loads(result.stdout)["error"]["code"] == "active_claims"
        assert _files(state) == before


@pytest.mark.parametrize("missing_projection", [False, True])
def test_empty_projection_refuses_custody_but_missing_projection_retains_bootstrap(
    tmp_path, monkeypatch, missing_projection,
):
    state = tmp_path / ".anvil"
    state.mkdir()
    backend, _, _ = _seed_claim(state)
    original_projection = serialize_state(backend)
    backend.close()
    if missing_projection:
        (state / "state.db").unlink()
    else:
        (state / "state.db").write_bytes(b"")
    for suffix in ("-wal", "-shm"):
        (state / f"state.db{suffix}").unlink(missing_ok=True)
    (state / "config.yaml").write_text("events_storage: local\n", encoding="utf-8")
    before = _files(state)
    for options in (["--json"], ["--yes", "--json"]):
        result = _invoke(tmp_path, monkeypatch, ["migrate", "state", *options])
        assert result.exit_code == 1, result.output
        if not missing_projection:
            assert json.loads(result.stdout)["error"]["code"] == "active_claims"
        assert _files(state) == before
    if missing_projection:
        # A fresh clone can reconstruct active shared claims from its authority;
        # no prior projection schema exists to upgrade.
        rebuilt = _backend(state)
        try:
            assert serialize_state(rebuilt) == original_projection
            assert (state / "events.jsonl").read_bytes() == before["events.jsonl"]
        finally:
            rebuilt.close()
    else:
        with pytest.raises(SchemaProbeFailed, match="Active task or bundle custody"):
            _backend(state)
        assert _files(state) == before



@pytest.mark.parametrize("empty_projection", [False, True])
def test_normal_open_refuses_missing_authority_without_creating_log(tmp_path, empty_projection):
    state = _older_state(tmp_path)
    if empty_projection:
        (state / "state.db").write_bytes(b"")
    (state / "events.jsonl").unlink()
    before = _files(state)
    backend = SqliteBackend(
        db_path=str(state / "state.db"), events_path=str(state / "events.jsonl"),
        clock=FrozenClock(_T0),
    )
    with pytest.raises(SchemaProbeFailed, match="authority log is unavailable"):
        backend.initialize()
    assert _files(state) == before


def test_current_migration_refuses_missing_authority(tmp_path, monkeypatch):
    state = _older_state(tmp_path)
    _backend(state).close()
    (state / "events.jsonl").unlink()
    before = _files(state)
    for options in (["--json"], ["--yes", "--json"]):
        result = _invoke(tmp_path, monkeypatch, ["migrate", "state", *options])
        assert result.exit_code == 1, result.output
        assert json.loads(result.stdout)["error"]["code"] == "schema_probe_failed"
        assert _files(state) == before


@pytest.mark.parametrize("apply_migration", [False, True])
def test_migration_rechecks_database_after_lock(tmp_path, monkeypatch, apply_migration):
    import anvil.state.sqlite as sqlite_module

    state = _older_state(tmp_path)
    real_lock = sqlite_module._schema_initialization_lock
    after_removal = {}

    @contextmanager
    def remove_database_at_lock_entry(*args, **kwargs):
        with real_lock(*args, **kwargs):
            (state / "state.db").unlink()
            after_removal.update(_files(state))
            yield

    monkeypatch.setattr(sqlite_module, "_schema_initialization_lock", remove_database_at_lock_entry)
    options = ["--yes"] if apply_migration else []
    result = _invoke(tmp_path, monkeypatch, ["migrate", "state", *options, "--json"])
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"]["code"] == "schema_probe_failed"
    assert _files(state) == after_removal


@pytest.mark.parametrize("migration_kind", [
    "state",
    pytest.param("events", marks=pytest.mark.skipif(
        os.name == "nt", reason="Windows event-format apply/resume refuses before State access",
    )),
])
@pytest.mark.parametrize("apply_migration", [False, True])
def test_explicit_migration_cannot_recreate_lost_authority(
    tmp_path, monkeypatch, migration_kind, apply_migration,
):
    import anvil.state.sqlite as sqlite_module

    if migration_kind == "events":
        from tests.test_git_events import _build_conversion_eligible_project

        _build_conversion_eligible_project(tmp_path)
        converted = _invoke(tmp_path, monkeypatch, ["migrate-events", "--to", "git", "--yes"])
        assert converted.exit_code == 0, converted.output
        state = tmp_path / ".anvil"
        arguments = ["migrate-events", "--to", "git"]
    else:
        state = _older_state(tmp_path)
        arguments = ["migrate", "state", "--json"]
    real_lock = sqlite_module._schema_initialization_lock
    after_removal = {}

    @contextmanager
    def remove_both_files_before_lock(*args, **kwargs):
        (state / "state.db").unlink()
        (state / "events.jsonl").unlink()
        after_removal.update(_files(state))
        with real_lock(*args, **kwargs):
            yield

    monkeypatch.setattr(sqlite_module, "_schema_initialization_lock", remove_both_files_before_lock)
    result = _invoke(tmp_path, monkeypatch, [*arguments, *(["--yes"] if apply_migration else [])])
    assert result.exit_code == 1, result.output
    assert "schema_probe_failed" in result.output
    assert _files(state) == after_removal


@pytest.mark.parametrize("events_storage", ["local", "git"])
@pytest.mark.parametrize("operation", ["reopen", "initialize", "append", "lock"])
def test_current_projection_refuses_missing_authority(tmp_path, events_storage, operation):
    from anvil.state.sqlite import _schema_initialization_lock

    events_path = tmp_path / "events.jsonl"
    backend = SqliteBackend(
        db_path=str(tmp_path / "state.db"), events_path=str(events_path),
        clock=FrozenClock(_T0), events_storage=events_storage,
    )
    backend.initialize()
    _seed(backend)
    if operation == "reopen":
        backend.close()
    events_path.unlink()
    before = _files(tmp_path)
    try:
        with pytest.raises(SchemaProbeFailed, match="authority log is unavailable"):
            if operation == "lock":
                with _schema_initialization_lock(str(tmp_path / "state.db"), str(events_path)):
                    pytest.fail("missing authority acquired an initialization lock")
            elif operation == "append":
                backend.append(_event(
                    "project.created", {}, target_kind="project", target_id="after",
                ))
            else:
                backend.initialize()
        assert _files(tmp_path) == before
    finally:
        backend.close()


def test_cli_status_and_migration_refuse_active_custody(tmp_path, monkeypatch):
    state = tmp_path / ".anvil"
    state.mkdir()
    backend, _, _ = _seed_claim(state)
    backend.close()
    with closing(sqlite3.connect(state / "state.db")) as connection:
        connection.execute("PRAGMA user_version = 25")
        connection.commit()
    (state / "config.yaml").write_text("events_storage: local\n", encoding="utf-8")
    before = _files(state)
    for arguments, error in (
        (["status", "--json"], "schema_probe_failed"),
        (["migrate", "state", "--yes", "--json"], "active_claims"),
    ):
        result = _invoke(tmp_path, monkeypatch, arguments)
        assert result.exit_code == 1, result.output
        assert json.loads(result.output)["error"]["code"] == error
        assert _files(state) == before


def test_active_custody_refusal_does_not_create_missing_event_log(tmp_path):
    backend, _, _ = _seed_claim(tmp_path)
    backend.close()
    with closing(sqlite3.connect(tmp_path / "state.db")) as connection:
        connection.execute("PRAGMA user_version = 25")
    (tmp_path / "events.jsonl").unlink()
    before = _files(tmp_path)
    backend = SqliteBackend(
        db_path=str(tmp_path / "state.db"), events_path=str(tmp_path / "events.jsonl"),
        clock=FrozenClock(_T0),
    )
    with pytest.raises(SchemaProbeFailed, match="authority log is unavailable"):
        backend.initialize()
    assert _files(tmp_path) == before


def test_preview_refuses_preexisting_backup_without_clobbering(tmp_path, monkeypatch):
    state = _older_state(tmp_path)
    (state / "state.db.pre-schema-migration.bak.events.jsonl").write_bytes(b"retained backup")
    before = _files(state)
    result = _invoke(tmp_path, monkeypatch, ["migrate", "state", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.output)["error"]["code"] == "backup_exists"
    assert _files(state) == before


def test_preview_apply_and_repeat_keep_exact_log_and_standalone_backup(tmp_path, monkeypatch):
    state = _older_state(tmp_path)
    before = _files(state)
    preview = _invoke(tmp_path, monkeypatch, ["migrate", "state", "--json"])
    assert preview.exit_code == 0, preview.output
    assert json.loads(preview.output)["data"]["applied"] is False
    assert _files(state) == before
    result = _invoke(tmp_path, monkeypatch, ["migrate", "state", "--yes", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)["data"]
    assert (data["from_version"], data["to_version"], data["applied"]) == (25, 27, True)
    assert (state / "events.jsonl").read_bytes() == before["events.jsonl"]
    assert Path(data["backup"] + ".events.jsonl").read_bytes() == before["events.jsonl"]
    assert Path(data["backup"] + ".config.yaml").read_bytes() == before["config.yaml"]
    with closing(sqlite3.connect(data["backup"])) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 25
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    if os.name != "nt":
        assert all(Path(path).stat().st_mode & 0o077 == 0 for path in data["backup_artifacts"])
    repeat = _invoke(tmp_path, monkeypatch, ["migrate", "state", "--yes", "--json"])
    assert repeat.exit_code == 0, repeat.output
    assert json.loads(repeat.output)["data"]["migrated"] is False


def test_database_backup_contains_committed_wal_without_touching_source(tmp_path):
    from anvil.cli.migrate import _backup_database

    database = tmp_path / "source.db"
    connection = sqlite3.connect(database)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE marker (value TEXT)")
        connection.execute("INSERT INTO marker VALUES ('committed in WAL')")
        connection.commit()
        before = _files(tmp_path)
        destination = tmp_path / "backup.db"
        _backup_database(database, destination)
        assert {name: (tmp_path / name).read_bytes() for name in before} == before
        with closing(sqlite3.connect(destination)) as restored:
            assert restored.execute("SELECT value FROM marker").fetchone()[0] == "committed in WAL"
    finally:
        connection.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX subprocess contention probe")
def test_migration_holds_event_lock_through_backup(tmp_path, monkeypatch):
    import anvil.cli.migrate as migration

    state = _older_state(tmp_path)
    original = migration._backup_database
    probes = []

    def backup_under_contention(database, destination):
        script = (
            "import fcntl,sys\n"
            "with open(sys.argv[1], 'rb') as log:\n"
            " try: fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            " except BlockingIOError: sys.exit(0)\n"
            "sys.exit(1)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(state / "events.jsonl")],
            capture_output=True, timeout=5,
        )
        probes.append(result.returncode)
        assert result.returncode == 0
        original(database, destination)

    monkeypatch.setattr(migration, "_backup_database", backup_under_contention)
    result = _invoke(tmp_path, monkeypatch, ["migrate", "state", "--yes", "--json"])
    assert result.exit_code == 0, result.output
    assert probes == [0]


def test_open_writer_refuses_changed_schema_before_event_append(tmp_path):
    from anvil.state.schema import SCHEMA_VERSION

    backend = _backend(tmp_path)
    try:
        with closing(sqlite3.connect(tmp_path / "state.db")) as connection:
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        before = (tmp_path / "events.jsonl").read_bytes()
        with pytest.raises(SchemaMismatch):
            backend.append(_event("state.initialized", {}, target_kind="project", target_id="proj"))
        assert (tmp_path / "events.jsonl").read_bytes() == before
    finally:
        backend.close()


def test_private_snapshot_failure_removes_partial_owned_files(tmp_path, monkeypatch):
    from anvil.state.file_inspection import BoundedFileInspection
    from anvil.state.sqlite import _stable_database_copy

    database = tmp_path / "state.db"
    database.write_bytes(b"unchanged")
    captured = []

    def fail_copy(self, source, destination):
        destination.write_bytes(b"partial")
        Path(f"{destination}-wal").write_bytes(b"partial-wal")
        captured.append(destination)
        raise SchemaProbeFailed("injected isolated copy failure")

    monkeypatch.setattr(BoundedFileInspection, "copy_database", fail_copy)
    with pytest.raises(SchemaProbeFailed):
        with _stable_database_copy(database):
            pytest.fail("partial snapshot must never be yielded")
    assert captured and all(not path.parent.exists() for path in captured)
    assert database.read_bytes() == b"unchanged"


def _seed_task_claim(root: Path):
    """Create a standalone active task claim on a valid seeded project."""
    from anvil.claims.manager import ClaimManager

    backend = _backend(root)
    _seed(backend)
    result = ClaimManager(
        backend, FrozenClock(_T0), actor="worker-1",
    ).claim("release:T001")
    return backend, result.claim


def _downgrade_schema_and_checkpoint(db_path: Path, version: int = 25) -> None:
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute(f"PRAGMA user_version = {version}")
        connection.commit()


def test_active_custody_schema_diagnostic_surfaces_remediation_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = tmp_path / ".anvil"
    state.mkdir()
    backend, claim = _seed_task_claim(state)
    backend.close()
    _downgrade_schema_and_checkpoint(state / "state.db", 25)
    (state / "config.yaml").write_text("events_storage: local\n", encoding="utf-8")

    result = _invoke(tmp_path, monkeypatch, ["status", "--json"])
    assert result.exit_code == 1, result.output
    error = json.loads(result.stdout)["error"]
    assert error["code"] == "schema_probe_failed"
    assert error["database_schema"] == 25
    assert error["direction"] == "older"
    assert error["remediation_code"] == "migrate_active_claims"
    assert "anvil migrate state --yes --allow-active-claims" in error["guidance"]

    default_migrate = _invoke(tmp_path, monkeypatch, ["migrate", "state", "--yes", "--json"])
    assert default_migrate.exit_code == 1, default_migrate.output
    migrate_error = json.loads(default_migrate.stdout)["error"]
    assert migrate_error["code"] == "active_claims"
    assert claim.id in migrate_error["message"]
    assert "--allow-active-claims" in migrate_error["message"]


def test_migrate_state_allow_active_claims_dry_run_preserves_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anvil.state.schema import SCHEMA_VERSION

    state = tmp_path / ".anvil"
    state.mkdir()
    backend, claim = _seed_task_claim(state)
    backend.close()
    _downgrade_schema_and_checkpoint(state / "state.db", 25)
    (state / "config.yaml").write_text("events_storage: local\n", encoding="utf-8")
    before = _files(state)

    result = _invoke(
        tmp_path, monkeypatch, ["migrate", "state", "--allow-active-claims", "--json"],
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)["data"]
    assert data["migrated"] is False
    assert data["applied"] is False
    assert data["from_version"] == 25
    assert data["to_version"] == SCHEMA_VERSION
    assert data["active_claims"] == [claim.id]
    assert _files(state) == before


@pytest.mark.parametrize("custody_kind", ["task", "bundle"])
def test_migrate_state_allow_active_claims_upgrades_and_preserves_custody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, custody_kind: str,
) -> None:
    from anvil.state.schema import SCHEMA_VERSION

    state = tmp_path / ".anvil"
    state.mkdir()
    if custody_kind == "task":
        backend, claim = _seed_task_claim(state)
        expected_ids = [claim.id]
    else:
        backend, claim, _ = _seed_claim(state)
        expected_ids = sorted({
            claim.id,
            *(c.id for c in backend.list_active_claims()),
        })
    before_claim = claim.model_dump(mode="json")
    backend.close()
    _downgrade_schema_and_checkpoint(state / "state.db", 25)
    (state / "config.yaml").write_text("events_storage: local\n", encoding="utf-8")
    before_log = (state / "events.jsonl").read_bytes()

    result = _invoke(
        tmp_path,
        monkeypatch,
        ["migrate", "state", "--yes", "--allow-active-claims", "--json"],
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)["data"]
    assert data["migrated"] is True
    assert data["applied"] is True
    assert (data["from_version"], data["to_version"]) == (25, SCHEMA_VERSION)
    assert data["active_claims"] == expected_ids
    assert (state / "events.jsonl").read_bytes() == before_log
    assert Path(data["backup"]).exists()
    assert Path(data["backup"] + ".events.jsonl").read_bytes() == before_log
    assert Path(data["backup"] + ".config.yaml").read_bytes() == (state / "config.yaml").read_bytes()
    with closing(sqlite3.connect(data["backup"])) as backup_conn:
        assert backup_conn.execute("PRAGMA user_version").fetchone()[0] == 25
        assert backup_conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    status_after = _invoke(tmp_path, monkeypatch, ["status", "--json"])
    assert status_after.exit_code == 0, status_after.output
    status_data = json.loads(status_after.stdout)["data"]
    assert status_data["db_schema_version"] == SCHEMA_VERSION

    reopened = _backend(state)
    try:
        if custody_kind == "task":
            active_task_claims = reopened.list_active_claims()
            assert [c.id for c in active_task_claims] == [claim.id]
            assert active_task_claims[0].status.value == "active"
            assert active_task_claims[0].model_dump(mode="json") == before_claim
        else:
            active_bundle_claims = reopened.list_bundle_claims(status="active")
            assert [c.id for c in active_bundle_claims] == [claim.id]
            assert active_bundle_claims[0].model_dump(mode="json") == before_claim
            assert sorted(c.id for c in reopened.list_active_claims()) == sorted(
                cid for cid in expected_ids if cid != claim.id
            )
    finally:
        reopened.close()


@pytest.mark.parametrize(
    ("failure_case", "expected_code"),
    [
        ("corrupt_authority", "schema_probe_failed"),
        ("missing_authority", "schema_probe_failed"),
        ("existing_backup", "backup_exists"),
        ("future_schema", "schema_mismatch"),
    ],
)
def test_migrate_state_allow_active_claims_still_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_case: str,
    expected_code: str,
) -> None:
    from anvil.state.schema import SCHEMA_VERSION

    state = tmp_path / ".anvil"
    state.mkdir()
    backend, _ = _seed_task_claim(state)
    backend.close()
    target_version = SCHEMA_VERSION + 1 if failure_case == "future_schema" else 25
    _downgrade_schema_and_checkpoint(state / "state.db", target_version)
    (state / "config.yaml").write_text("events_storage: local\n", encoding="utf-8")

    if failure_case == "corrupt_authority":
        lines = (state / "events.jsonl").read_text(encoding="utf-8").splitlines(keepends=True)
        (state / "events.jsonl").write_text(
            "{not valid json\n" + "".join(lines), encoding="utf-8",
        )
    elif failure_case == "missing_authority":
        (state / "events.jsonl").unlink()
    elif failure_case == "existing_backup":
        (state / "state.db.pre-schema-migration.bak").write_bytes(b"existing")

    before = _files(state)
    result = _invoke(
        tmp_path,
        monkeypatch,
        ["migrate", "state", "--yes", "--allow-active-claims", "--json"],
    )
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"]["code"] == expected_code
    assert _files(state) == before


def test_migrate_state_allow_active_claims_converges_log_projection_skew(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anvil.bundles.manager import BundleManager
    from anvil.roots.registry import RootSetRegistry
    from anvil.state.schema import SCHEMA_VERSION

    state = tmp_path / ".anvil"
    state.mkdir()
    backend = _backend(state)
    _seed(backend)
    _create_bundle(backend)
    monkeypatch.setattr(
        "anvil.roots.registry.RootSetRegistry",
        lambda: RootSetRegistry(tmp_path / "native-home"),
    )
    manager = BundleManager(
        backend, FrozenClock(_T0), actor="codex-main", project_root=tmp_path,
    )
    saved_projection = state / "before-crash.db"
    with closing(sqlite3.connect(saved_projection)) as saved:
        backend._require_conn().backup(saved)
        saved.execute("PRAGMA journal_mode=DELETE")
        saved.execute("PRAGMA user_version=25")
    claimed = manager.claim("B001").claim
    backend.close()
    shutil.copyfile(saved_projection, state / "state.db")
    for suffix in ("-wal", "-shm"):
        (state / f"state.db{suffix}").unlink(missing_ok=True)
    saved_projection.unlink()
    (state / "config.yaml").write_text("events_storage: local\n", encoding="utf-8")
    before_log = (state / "events.jsonl").read_bytes()

    result = _invoke(
        tmp_path,
        monkeypatch,
        ["migrate", "state", "--yes", "--allow-active-claims", "--json"],
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)["data"]
    assert data["migrated"] is True
    assert data["to_version"] == SCHEMA_VERSION
    assert claimed.id in data["active_claims"]
    assert (state / "events.jsonl").read_bytes() == before_log

    reopened = _backend(state)
    try:
        assert reopened.get_schema_version() == SCHEMA_VERSION
        active = reopened.list_bundle_claims(status="active")
        assert [c.id for c in active] == [claimed.id]
    finally:
        reopened.close()


def test_migrate_state_allow_active_claims_reverse_skew_does_not_report_released_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anvil.bundles.manager import BundleManager
    from anvil.roots.registry import RootSetRegistry
    from anvil.state.schema import SCHEMA_VERSION

    state = tmp_path / ".anvil"
    state.mkdir()
    backend = _backend(state)
    _seed(backend)
    _create_bundle(backend)
    monkeypatch.setattr(
        "anvil.roots.registry.RootSetRegistry",
        lambda: RootSetRegistry(tmp_path / "native-home"),
    )
    manager = BundleManager(
        backend, FrozenClock(_T0), actor="codex-main", project_root=tmp_path,
    )
    manager.claim("B001")
    saved_projection = state / "before-release-crash.db"
    with closing(sqlite3.connect(saved_projection)) as saved:
        backend._require_conn().backup(saved)
        saved.execute("PRAGMA journal_mode=DELETE")
        saved.execute("PRAGMA user_version=25")
    manager.release("B001", reason="Release logged before projection crash")
    backend.close()
    shutil.copyfile(saved_projection, state / "state.db")
    for suffix in ("-wal", "-shm"):
        (state / f"state.db{suffix}").unlink(missing_ok=True)
    saved_projection.unlink()
    (state / "config.yaml").write_text("events_storage: local\n", encoding="utf-8")
    before_log = (state / "events.jsonl").read_bytes()

    result = _invoke(
        tmp_path,
        monkeypatch,
        ["migrate", "state", "--yes", "--allow-active-claims", "--json"],
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)["data"]
    assert data["migrated"] is True
    assert data["to_version"] == SCHEMA_VERSION
    assert "active_claims" not in data
    assert (state / "events.jsonl").read_bytes() == before_log

    reopened = _backend(state)
    try:
        assert reopened.get_schema_version() == SCHEMA_VERSION
        assert reopened.list_bundle_claims(status="active") == []
        assert reopened.list_active_claims() == []
    finally:
        reopened.close()
