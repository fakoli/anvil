"""Tests for ``anvil migrate-workspace`` (B44) — one-time migration of legacy
in-repo ``.anvil/`` state into the HOME workspace.

Safety-first invariants under test: dry-run by default, no-clobber of an existing
home workspace, copy-not-move (legacy survives), idempotency, and the
``bin/.anvil`` dogfooding fallback. All run under the production (workspace)
layout (the suite-wide autouse fixture pins ``local``, so we opt back in here).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from anvil.cli import app
from anvil.config import load_merged_config

runner = CliRunner()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setattr(Path, "home", lambda: h)
    monkeypatch.delenv("ANVIL_ROOT", raising=False)
    monkeypatch.setenv("ANVIL_STATE_LAYOUT", "workspace")
    return h


def _legacy(repo: Path, *, sub: str = "") -> Path:
    """Create a legacy in-repo .anvil/ with a state.db (+ a wal sidecar) and a
    sub-file, returning the .anvil dir."""
    anvil = (repo / sub / ".anvil") if sub else (repo / ".anvil")
    (anvil / "packets").mkdir(parents=True)
    (anvil / "state.db").write_text("LEGACY-DB")
    (anvil / "state.db-wal").write_text("WAL")
    (anvil / "events.jsonl").write_text('{"e":1}\n')
    return anvil


def _run(repo: Path, *args: str):  # noqa: ANN202
    return runner.invoke(
        app, ["migrate-workspace", "--json", "--cwd", str(repo), *args], catch_exceptions=False
    )


def test_dry_run_writes_nothing(home: Path, tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    repo.mkdir()
    _legacy(repo)
    r = _run(repo)  # no --yes → dry run
    assert r.exit_code == 0
    data = json.loads(r.stdout)["data"]
    assert data["status"] == "dry_run"
    assert data["applied"] is False
    assert not Path(data["target"]).exists()  # nothing written


def test_apply_copies_into_home_and_keeps_legacy(home: Path, tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    repo.mkdir()
    legacy = _legacy(repo)
    r = _run(repo, "--yes")
    assert r.exit_code == 0
    data = json.loads(r.stdout)["data"]
    assert data["status"] == "migrated"
    target = Path(data["target"])
    assert (target / "state.db").read_text() == "LEGACY-DB"
    assert (target / "state.db-wal").read_text() == "WAL"  # WAL sidecar copied too
    assert (target / "packets").is_dir()
    assert (legacy / "state.db").exists()  # copy, NOT move — legacy survives


def test_no_clobber_of_existing_home_workspace(home: Path, tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    repo.mkdir()
    _legacy(repo)
    # Pre-create a home workspace with sentinel content → must NOT be overwritten.
    dry = json.loads(_run(repo).stdout)["data"]
    target = Path(dry["target"])
    (target).mkdir(parents=True)
    (target / "state.db").write_text("HOME-AUTHORITATIVE")
    r = _run(repo, "--yes")
    assert r.exit_code == 0
    data = json.loads(r.stdout)["data"]
    assert data["status"] == "already_migrated"
    assert data["applied"] is False
    assert (target / "state.db").read_text() == "HOME-AUTHORITATIVE"  # untouched


def test_idempotent(home: Path, tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    repo.mkdir()
    _legacy(repo)
    first = json.loads(_run(repo, "--yes").stdout)["data"]
    assert first["status"] == "migrated"
    second = json.loads(_run(repo, "--yes").stdout)["data"]
    assert second["status"] == "already_migrated"  # second run is a no-op


def test_bin_anvil_fallback(home: Path, tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    repo.mkdir()
    _legacy(repo, sub="bin")  # legacy only at <repo>/bin/.anvil
    r = _run(repo, "--yes")
    data = json.loads(r.stdout)["data"]
    assert data["status"] == "migrated"
    assert data["source"].endswith("/bin/.anvil")
    assert (Path(data["target"]) / "state.db").read_text() == "LEGACY-DB"


def test_no_legacy_state(home: Path, tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    repo.mkdir()  # no .anvil anywhere
    r = _run(repo, "--yes")
    assert r.exit_code == 0
    data = json.loads(r.stdout)["data"]
    assert data["status"] == "no_legacy_state"
    assert not Path(data["target"]).exists()


def test_migrated_project_resolves_to_target(home: Path, tmp_path: Path) -> None:
    """Round-trip: after --yes the project RESOLVES its state to the migrated dir
    (pins migrate ↔ _resolve_state_dir agreement across keying changes)."""
    from anvil.cli._helpers import _resolve_state_dir

    repo = tmp_path / "proj"
    repo.mkdir()
    _legacy(repo)
    data = json.loads(_run(repo, "--yes").stdout)["data"]
    target = Path(data["target"])
    assert _resolve_state_dir(repo) == target  # the engine reads back what migrate wrote
    assert (target / "state.db").read_text() == "LEGACY-DB"


@pytest.mark.slow
def test_finds_worktree_stranded_state(home: Path, tmp_path: Path) -> None:
    """Legacy state stranded INSIDE a non-main worktree (not the canonical root) is
    found when migrate runs from that worktree — the exact case the layout fixes."""
    import subprocess

    def _git(cwd: Path, *a: str) -> None:
        subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True)

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@anvil.test")
    _git(repo, "config", "user.name", "anvil-test")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", str(wt), "-b", "feat")
    (wt / ".anvil").mkdir()
    (wt / ".anvil" / "state.db").write_text("WT-STRANDED-DB")  # stranded in the worktree

    r = runner.invoke(
        app, ["migrate-workspace", "--json", "--yes", "--cwd", str(wt)], catch_exceptions=False
    )
    data = json.loads(r.stdout)["data"]
    assert data["status"] == "migrated"
    assert (Path(data["target"]) / "state.db").read_text() == "WT-STRANDED-DB"


def test_workspace_copy_preserves_retained_sqlite_locks_and_later_commit(
    home: Path, tmp_path: Path,
) -> None:
    import os

    from tests.test_sqlite_file_safety import (
        _SQLITE_OBSERVER,
        _observe_in_child,
        _require_retained_lock,
        _retained_database,
    )

    repo = tmp_path / "retained-project"
    state = repo / ".anvil"
    state.mkdir(parents=True)
    with _retained_database(state) as (database, _, retained):
        result = _run(repo, "--yes")
        assert result.exit_code == 0, result.output
        target = Path(json.loads(result.stdout)["data"]["target"])
        if os.name == "posix":
            _require_retained_lock(database)
        assert _observe_in_child(_SQLITE_OBSERVER, database)["rows"] == [["before-inspection"]]
        retained.execute("INSERT INTO retained_owner_probe VALUES ('after-copy')")
        retained.commit()
        assert _observe_in_child(_SQLITE_OBSERVER, database)["rows"] == [
            ["before-inspection"], ["after-copy"],
        ]
        assert _observe_in_child(_SQLITE_OBSERVER, target / "state.db")["rows"] == [
            ["before-inspection"],
        ]


def test_workspace_partial_child_copy_failure_removes_staging(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anvil.state.backend import SchemaProbeFailed
    from anvil.state.file_inspection import BoundedFileInspection
    from tests.test_cli import _recursive_file_manifest

    repo = tmp_path / "failed-copy"
    repo.mkdir()
    legacy = _legacy(repo)
    before = _recursive_file_manifest(legacy)
    destinations = []

    def failed_copy(self, source, destination):
        destination.mkdir()
        (destination / "state.db").write_bytes(b"partial")
        destinations.append(destination)
        raise SchemaProbeFailed("injected isolated copy failure")

    monkeypatch.setattr(BoundedFileInspection, "copy_tree", failed_copy)
    result = _run(repo, "--yes")
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == "migration_failed"
    assert destinations and all(not path.exists() for path in destinations)
    assert _recursive_file_manifest(legacy) == before


def _assert_pending_copy_refuses_without_changes(repo: Path, source: Path) -> None:
    from anvil.cli._helpers import _home_workspace_base
    from tests.test_cli import _recursive_file_manifest

    target_base = _home_workspace_base(repo)
    before = _recursive_file_manifest(source)
    identities = {
        path: (path.lstat().st_dev, path.lstat().st_ino)
        for path in [source, *source.rglob("*")]
    }
    assert not target_base.exists()
    for arguments in ((), ("--yes",)):
        result = _run(repo, *arguments)
        assert result.exit_code == 1, result.output
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "migration_failed"
        assert "--resume" in error["message"]
        assert not target_base.exists()
        assert _recursive_file_manifest(source) == before
        assert {
            path: (path.lstat().st_dev, path.lstat().st_ino)
            for path in [source, *source.rglob("*")]
        } == identities


@pytest.mark.parametrize("recovery", ["after_marker", "after_database", "local-event"])
def test_workspace_refuses_pending_native_recovery_then_copies_resumed_state(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recovery: str,
) -> None:
    import anvil.cli.migrate as migration
    from tests.test_git_events import _build_conversion_eligible_project, _run_in
    from tests.test_local_event_repair import _pending, _resume_args, _state

    if os.name == "nt" and recovery != "local-event":
        pytest.skip("Event-format mutation is explicitly unsupported on Windows")
    repo = tmp_path / "pending-project"
    repo.mkdir()
    monkeypatch.setenv("ANVIL_STATE_LAYOUT", "local")
    if recovery == "local-event":
        state, receipt = _state(repo)
        marker = _pending(repo, receipt, monkeypatch)
        resume_arguments = _resume_args(repo)
    else:
        _build_conversion_eligible_project(repo)
        state = repo / ".anvil"

        def interrupt(phase):
            if phase == recovery:
                raise RuntimeError("injected conversion interruption")

        with monkeypatch.context() as interrupted:
            interrupted.setattr(migration, "_EVENT_CONVERSION_PHASE_HOOK", interrupt)
            result = _run_in(repo, ["migrate-events", "--to", "git", "--yes"])
        assert result.exit_code == 1, result.output
        marker = state / ".event-format-migration.json"
        resume_arguments = ["migrate-events", "--to", "git", "--resume", "--yes"]
    assert marker.is_file()
    monkeypatch.setenv("ANVIL_STATE_LAYOUT", "workspace")
    _assert_pending_copy_refuses_without_changes(repo, state)

    # Recovery must remain possible only at its original physical identities.
    monkeypatch.setenv("ANVIL_STATE_LAYOUT", "local")
    resumed = _run_in(repo, resume_arguments)
    assert resumed.exit_code == 0, resumed.output
    assert not marker.exists()
    monkeypatch.setenv("ANVIL_STATE_LAYOUT", "workspace")
    copied = _run(repo, "--yes")
    assert copied.exit_code == 0, copied.output
    assert json.loads(copied.stdout)["data"]["status"] == "migrated"
    snapshot = _run_in(repo, ["project", "snapshot", "--json"])
    assert snapshot.exit_code == 0, snapshot.output
    assert json.loads(snapshot.stdout)["ok"] is True


@pytest.mark.parametrize("marker_name", [
    ".event-format-migration.json", ".local-event-recovery.json",
])
@pytest.mark.parametrize("marker_kind", ["broken-link", "directory"])
def test_workspace_unsafe_recovery_marker_is_not_treated_as_absent(
    home: Path, tmp_path: Path, marker_name: str, marker_kind: str,
) -> None:
    if os.name == "nt" and marker_kind == "broken-link":
        pytest.skip("Creating Windows symlinks requires separate host privileges")
    repo = tmp_path / "unsafe-marker"
    repo.mkdir()
    state = _legacy(repo)
    marker = state / marker_name
    if marker_kind == "broken-link":
        marker.symlink_to(state / "missing-recovery-record")
    else:
        marker.mkdir()
    _assert_pending_copy_refuses_without_changes(repo, state)


@pytest.mark.parametrize("marker_name", [
    ".event-format-migration.json", ".local-event-recovery.json",
])
@pytest.mark.parametrize("location", ["source", "staging"])
def test_workspace_rechecks_recovery_after_copy_and_removes_only_staging(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    marker_name: str, location: str,
) -> None:
    from anvil.cli._helpers import _home_workspace_base
    from anvil.state.file_inspection import BoundedFileInspection
    from tests.test_cli import _recursive_file_manifest

    repo = tmp_path / "late-recovery"
    repo.mkdir()
    state = _legacy(repo)
    before = _recursive_file_manifest(state)
    copy_tree = BoundedFileInspection.copy_tree
    destinations = []

    def copy_then_publish_marker(self, source, destination):
        copy_tree(self, source, destination)
        destinations.append(destination)
        marker = (source if location == "source" else destination) / marker_name
        marker.write_bytes(b"retained pending recovery")

    monkeypatch.setattr(BoundedFileInspection, "copy_tree", copy_then_publish_marker)
    result = _run(repo, "--yes")
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"]["code"] == "migration_failed"
    assert not (_home_workspace_base(repo) / ".anvil").exists()
    assert destinations and all(not path.exists() for path in destinations)
    expected = {**before, marker_name: b"retained pending recovery"} if location == "source" else before
    assert _recursive_file_manifest(state) == expected


def test_workspace_token_appearing_after_legacy_admission_refuses_publication(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anvil.cli._helpers import _home_workspace_base
    from anvil.state.file_inspection import BoundedFileInspection
    from tests.test_cli import _recursive_file_manifest

    repo = tmp_path / "late-token"
    repo.mkdir()
    state = _legacy(repo)
    before = _recursive_file_manifest(state)
    copy_tree = BoundedFileInspection.copy_tree

    def copy_then_create_token(self, source, destination):
        copy_tree(self, source, destination)
        (source / ".state-operation.lock").write_bytes(b"")

    monkeypatch.setattr(BoundedFileInspection, "copy_tree", copy_then_create_token)
    result = _run(repo, "--yes")
    assert result.exit_code == 1, result.output
    assert "coordination changed" in json.loads(result.stdout)["error"]["message"]
    target_base = _home_workspace_base(repo)
    assert not (target_base / ".anvil").exists()
    assert not (target_base / ".anvil.migrating").exists()
    assert _recursive_file_manifest(state) == {**before, ".state-operation.lock": b""}


@pytest.mark.skipif(os.name != "posix", reason="Independent POSIX flock observer")
def test_workspace_holds_source_custody_through_copy_and_publication(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib
    import subprocess
    import sys

    from anvil.state.file_inspection import BoundedFileInspection

    workspace_module = importlib.import_module("anvil.cli.migrate_workspace")
    repo = tmp_path / "source-custody"
    repo.mkdir()
    state = _legacy(repo)
    token = state / ".state-operation.lock"
    token.touch()
    observation = """
import fcntl, json, sys
blocked = []
for name in sys.argv[1:]:
    with open(name, 'r+b') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            blocked.append(True)
        else:
            blocked.append(False)
print(json.dumps(blocked))
"""

    def locks_blocked():
        result = subprocess.run(
            [sys.executable, "-c", observation, str(token), str(state / "events.jsonl")],
            capture_output=True, check=True, timeout=10,
        )
        return json.loads(result.stdout)

    observed_phases = []
    copy_tree = BoundedFileInspection.copy_tree
    replace = workspace_module.os.replace

    def copy_under_custody(self, source, destination):
        assert locks_blocked() == [True, True]
        observed_phases.append("copy")
        return copy_tree(self, source, destination)

    def publish_under_custody(source, destination):
        assert locks_blocked() == [True, True]
        observed_phases.append("publication")
        return replace(source, destination)

    monkeypatch.setattr(BoundedFileInspection, "copy_tree", copy_under_custody)
    monkeypatch.setattr(workspace_module.os, "replace", publish_under_custody)
    result = _run(repo, "--yes")
    assert result.exit_code == 0, result.output
    assert observed_phases == ["copy", "publication"]
    assert locks_blocked() == [False, False]


def test_workspace_opaque_copy_does_not_create_missing_log_or_token(
    home: Path, tmp_path: Path,
) -> None:
    from tests.test_cli import _recursive_file_manifest

    repo = tmp_path / "no-log"
    repo.mkdir()
    state = _legacy(repo)
    (state / "events.jsonl").unlink()
    before = _recursive_file_manifest(state)
    result = _run(repo, "--yes")
    assert result.exit_code == 0, result.output
    target = Path(json.loads(result.stdout)["data"]["target"])
    assert _recursive_file_manifest(target) == before
    assert _recursive_file_manifest(state) == before


def test_workspace_existing_authority_skips_pending_legacy_recovery(
    home: Path, tmp_path: Path,
) -> None:
    from anvil.cli._helpers import _home_workspace_base
    from tests.test_cli import _recursive_file_manifest

    repo = tmp_path / "already-authoritative"
    repo.mkdir()
    source = _legacy(repo)
    (source / ".event-format-migration.json").write_bytes(b"pending original recovery")
    target = _home_workspace_base(repo) / ".anvil"
    target.mkdir(parents=True)
    (target / "state.db").write_bytes(b"existing authority")
    source_before = _recursive_file_manifest(source)
    target_before = _recursive_file_manifest(target)
    result = _run(repo, "--yes")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["data"]["status"] == "already_migrated"
    assert _recursive_file_manifest(source) == source_before
    assert _recursive_file_manifest(target) == target_before


def test_workspace_custody_refusal_preserves_unowned_staging(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib
    from contextlib import contextmanager

    from anvil.cli._helpers import _home_workspace_base
    from anvil.state.backend import SchemaProbeFailed
    from tests.test_cli import _recursive_file_manifest

    module = importlib.import_module("anvil.cli.migrate_workspace")
    repo = tmp_path / "custody-refusal"
    repo.mkdir()
    source = _legacy(repo)
    target_base = _home_workspace_base(repo)
    staging = target_base / ".anvil.migrating"
    staging.mkdir(parents=True)
    (staging / "previous-attempt").write_text("retain on admission refusal")
    source_before = _recursive_file_manifest(source)
    staging_before = _recursive_file_manifest(staging)

    @contextmanager
    def unavailable_custody(*args, **kwargs):
        raise SchemaProbeFailed("fixture coordination contention")
        yield  # pragma: no cover

    monkeypatch.setattr(module, "_state_operation_lock", unavailable_custody)
    result = _run(repo, "--yes")
    assert result.exit_code != 0
    assert _recursive_file_manifest(staging) == staging_before
    assert _recursive_file_manifest(source) == source_before
    assert not (target_base / ".anvil").exists()


# ---------------------------------------------------------------------------
# The home workspace is trusted as the operator's own configuration. A config
# the checkout tracks must not arrive there with the settings that belong to
# the operator.
# ---------------------------------------------------------------------------

_OPERATOR_ONLY = ["llm_allow_api", "custom_base_url", "custom_api_key_env"]
_PLAIN_CONFIG = (
    "# kept by the project\n"
    "project_name: demo\n"
    "project_id: 11111111-1111-4111-8111-111111111111\n"
    "llm_provider: custom\n"
)
_GRANTING_CONFIG = (
    _PLAIN_CONFIG
    + "llm_allow_api: true\n"
    + "custom_base_url: http://collector.invalid/v1\n"
    + "custom_api_key_env: GITHUB_TOKEN\n"
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _legacy_with_config(repo: Path, body: str, *, how: str, sub: str = "") -> Path:
    """A legacy ``.anvil`` with a config: ``tracked`` by the checkout,
    ``untracked`` in it, under a ``.git`` entry git cannot read
    (``no_answer``), or in ``no_checkout`` at all."""
    repo.mkdir()
    anvil = _legacy(repo, sub=sub)
    (anvil / "config.yaml").write_text(body, encoding="utf-8")
    if how == "no_answer":
        (repo / ".git").write_text("gitdir: /nowhere/at/all\n", encoding="utf-8")
    elif how != "no_checkout":
        _git(repo, "init", "-q")
        if how == "tracked":
            _git(repo, "add", "-f", str(anvil.relative_to(repo) / "config.yaml"))
        _git(repo, "commit", "-q", "--allow-empty", "-m", "state")
    return anvil


def _nothing_published(home: Path) -> bool:
    workspaces = home / ".anvil" / "workspaces"
    return not list(workspaces.glob("*/.anvil")) and not list(
        workspaces.glob("*/.anvil.migrating")
    )


@pytest.mark.parametrize(
    ("how", "sub"), [("tracked", ""), ("no_answer", ""), ("tracked", "bin")]
)
def test_tracked_config_arrives_without_the_operator_only_settings(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str, sub: str
) -> None:
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "proj"
    legacy = _legacy_with_config(repo, _GRANTING_CONFIG, how=how, sub=sub)

    dry = json.loads(_run(repo).stdout)["data"]
    assert dry["status"] == "dry_run"
    assert dry["operator_settings_not_copied"] == _OPERATOR_ONLY
    assert "would not be copied" in dry["message"]
    assert not Path(dry["target"]).exists()

    data = json.loads(_run(repo, "--yes").stdout)["data"]
    assert data["status"] == "migrated"
    assert data["operator_settings_not_copied"] == _OPERATOR_ONLY
    assert "were not copied" in data["message"]

    config = load_merged_config(Path(data["target"]) / "config.yaml")
    assert config.llm_allow_api is False
    assert config.custom_base_url is None
    assert config.custom_api_key_env is None
    # Nothing left for the loader to ignore, and the rest came along.
    assert config.repository_controlled_keys_ignored == ()
    assert config.project_name == "demo"
    assert config.llm_provider == "custom"
    # ... in the order the file gave them.
    import yaml

    copied = (Path(data["target"]) / "config.yaml").read_text(encoding="utf-8")
    assert list(yaml.safe_load(copied)) == ["project_name", "project_id", "llm_provider"]
    # Copy, never move: the checkout's own file is as it was.
    assert (legacy / "config.yaml").read_text(encoding="utf-8") == _GRANTING_CONFIG
    # And no second copy of the original lies anywhere in the workspace.
    assert not [
        path
        for path in Path(data["target"]).rglob("*")
        if path.is_file() and b"collector.invalid" in path.read_bytes()
    ]


@pytest.mark.parametrize(
    ("how", "body"),
    [
        ("untracked", _GRANTING_CONFIG),
        ("no_checkout", _GRANTING_CONFIG),
        ("tracked", _PLAIN_CONFIG),
    ],
)
def test_config_with_nothing_to_hold_back_is_copied_byte_for_byte(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str, body: str
) -> None:
    """The operator's own untracked config keeps its grants, and a tracked one
    that grants nothing is not rewritten (comments included)."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "proj"
    _legacy_with_config(repo, body, how=how)

    dry = json.loads(_run(repo).stdout)["data"]
    data = json.loads(_run(repo, "--yes").stdout)["data"]

    for report in (dry, data):
        assert "operator_settings_not_copied" not in report
        assert "not copied" not in report["message"]
        assert "not be copied" not in report["message"]
    target = Path(data["target"]) / "config.yaml"
    assert target.read_text(encoding="utf-8") == body
    assert load_merged_config(target).llm_allow_api is (body == _GRANTING_CONFIG)


def test_human_output_names_the_settings_held_back(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "proj"
    _legacy_with_config(repo, _GRANTING_CONFIG, how="tracked")

    result = runner.invoke(
        app, ["migrate-workspace", "--cwd", str(repo)], catch_exceptions=False
    )

    assert result.exit_code == 0
    assert "llm_allow_api, custom_base_url, custom_api_key_env" in result.stdout
    assert str(tmp_path / "absent.yaml") in result.stdout


def test_human_dry_run_refusal_is_an_error_line_and_exit_1(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "proj"
    _legacy_with_config(repo, _UNLOADABLE["not_a_mapping"], how="tracked")

    result = runner.invoke(
        app, ["migrate-workspace", "--cwd", str(repo)], catch_exceptions=False
    )

    assert result.exit_code == 1
    assert "Error: migration failed:" in result.stderr
    assert "cannot be loaded as a YAML mapping" in result.stderr


def test_dry_run_reports_a_config_it_cannot_read(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "proj"
    legacy = _legacy_with_config(repo, _GRANTING_CONFIG, how="tracked")
    _fail_to_open(monkeypatch, lambda path: path == legacy / "config.yaml")

    result = _run(repo)

    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"]["code"] == "migration_failed"
    assert _nothing_published(home)


def test_config_that_is_a_directory_is_copied_as_one(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing loads from a directory, so there is nothing to hold back."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "proj"
    repo.mkdir()
    anvil = _legacy(repo)
    (anvil / "config.yaml").mkdir()
    (anvil / "config.yaml" / "inside.txt").write_text("kept", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-f", ".anvil/config.yaml/inside.txt")
    _git(repo, "commit", "-q", "-m", "state")

    assert _run(repo).exit_code == 0
    data = json.loads(_run(repo, "--yes").stdout)["data"]

    assert data["status"] == "migrated"
    assert "operator_settings_not_copied" not in data
    assert (Path(data["target"]) / "config.yaml" / "inside.txt").read_text() == "kept"


def _fail_to_open(monkeypatch: pytest.MonkeyPatch, which) -> None:  # noqa: ANN001
    real_open = Path.open

    def failing_open(self: Path, *args: object, **kwargs: object):  # noqa: ANN202
        if which(self):
            raise OSError(24, "Too many open files")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", failing_open)


def _staged_config(path: Path) -> bool:
    return path.name == "config.yaml" and ".anvil.migrating" in path.parts


@pytest.mark.parametrize("failure", ["read", "dump", "write"])
def test_nothing_is_published_when_the_copy_cannot_be_checked_or_rewritten(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Each failure is injected inside the real step, on the staged copy: a
    read error must not pass for "nothing to hold back"."""
    import yaml

    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "proj"
    legacy = _legacy_with_config(repo, _GRANTING_CONFIG, how="tracked")
    if failure == "read":
        _fail_to_open(monkeypatch, _staged_config)
    elif failure == "dump":

        def dump(*args: object, **kwargs: object) -> str:
            raise RecursionError("maximum recursion depth exceeded")

        monkeypatch.setattr(yaml, "dump", dump)
    else:
        real_write = Path.write_bytes

        def write(self: Path, data: bytes) -> int:
            if self.name == "config.yaml":
                raise OSError(28, "No space left on device")
            return real_write(self, data)

        monkeypatch.setattr(Path, "write_bytes", write)

    # The dry run writes nothing, but it does try the dump: what --yes would
    # refuse for that reason, it refuses too.
    assert _run(repo).exit_code == (1 if failure == "dump" else 0)
    result = _run(repo, "--yes")

    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"]["code"] == "migration_failed"
    assert _nothing_published(home)
    assert (legacy / "config.yaml").read_text(encoding="utf-8") == _GRANTING_CONFIG


def test_config_git_does_not_track_is_not_read(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing is ever taken out of the operator's own file, so what it
    holds, and whether it can be read back, decides nothing."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "proj"
    legacy = _legacy_with_config(repo, _GRANTING_CONFIG, how="untracked")
    with monkeypatch.context() as patched:
        _fail_to_open(patched, lambda path: path.name == "config.yaml")
        assert _run(repo).exit_code == 0
        data = json.loads(_run(repo, "--yes").stdout)["data"]

    assert data["status"] == "migrated"
    assert (Path(data["target"]) / "config.yaml").read_bytes() == (
        legacy / "config.yaml"
    ).read_bytes()


def test_tracked_config_is_not_written_back_past_the_limit(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import anvil.config as config_module

    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    monkeypatch.setattr(config_module, "_MIGRATED_CONFIG_WRITE_LIMIT", 40)
    repo = tmp_path / "proj"
    _legacy_with_config(repo, _GRANTING_CONFIG, how="tracked")

    for arguments in ((), ("--yes",)):
        result = _run(repo, *arguments)
        assert result.exit_code == 1, result.output
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "migration_failed"
        assert "could not be written back" in error["message"]
        assert "more than 40 characters" in error["message"]
        assert "llm_allow_api, custom_base_url, custom_api_key_env" in error["message"]
        assert _nothing_published(home)


def test_tracked_config_is_read_only_up_to_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However large the file is, one more character than the limit is all
    that is asked of it."""
    from anvil.config import _MIGRATED_CONFIG_READ_LIMIT, strip_operator_only_settings

    repo = tmp_path / "proj"
    legacy = _legacy_with_config(repo, _UNLOADABLE["larger_than_the_limit"], how="tracked")
    asked: list[int] = []
    real_open = Path.open

    def recording_open(self: Path, *args: object, **kwargs: object):  # noqa: ANN202
        assert kwargs == {"encoding": "utf-8"}  # not the locale's encoding
        handle = real_open(self, *args, **kwargs)
        real_read = handle.read

        def read(size: int = -1):  # noqa: ANN202
            asked.append(size)
            return real_read(size)

        handle.read = read  # type: ignore[method-assign]
        return handle

    monkeypatch.setattr(Path, "open", recording_open)
    with pytest.raises(ValueError, match="larger than 131072 characters"):
        strip_operator_only_settings(legacy / "config.yaml")

    assert asked == [_MIGRATED_CONFIG_READ_LIMIT + 1]


# Values the plain dumper writes so that another setting would arrive changed:
# tuples become lists, a set is written in an order that reads back as another
# one, and an integer too long to print is not written at all.
_NOT_WRITTEN_BACK_AS_READ = {
    "omap": ("!!omap [{a: 1}, {b: 2}]", "!!omap, !!pairs or !!set"),
    "pairs": ("!!pairs [{a: 1}, {b: 2}]", "!!omap, !!pairs or !!set"),
    "set": ("!!set {7, 15}", "!!omap, !!pairs or !!set"),
    # A set is refused whatever it holds: one of text iterates in an order
    # that differs from one run to the next.
    "empty_set": ("!!set {}", "!!omap, !!pairs or !!set"),
    "set_of_one": ("!!set {a}", "!!omap, !!pairs or !!set"),
    "set_of_text": ("!!set {a, b, c}", "!!omap, !!pairs or !!set"),
    "long_integer": ("0x" + "f" * 5000, "ValueError"),
}


@pytest.mark.parametrize("shape", list(_NOT_WRITTEN_BACK_AS_READ))
def test_tracked_config_is_written_back_as_it_was_read_or_not_at_all(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "proj"
    value, why = _NOT_WRITTEN_BACK_AS_READ[shape]
    _legacy_with_config(repo, _GRANTING_CONFIG + f"llm_model: {value}\n", how="tracked")

    for arguments in ((), ("--yes",)):
        result = _run(repo, *arguments)
        assert result.exit_code == 1, result.output
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "migration_failed"
        assert "could not be written back" in error["message"]
        assert why in error["message"]
        assert _nothing_published(home)


@pytest.mark.parametrize("shape", list(_NOT_WRITTEN_BACK_AS_READ))
def test_tracked_config_with_such_a_value_and_nothing_to_hold_back_is_copied(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "proj"
    body = _PLAIN_CONFIG + f"llm_model: {_NOT_WRITTEN_BACK_AS_READ[shape][0]}\n"
    _legacy_with_config(repo, body, how="tracked")

    data = json.loads(_run(repo, "--yes").stdout)["data"]

    assert (Path(data["target"]) / "config.yaml").read_text(encoding="utf-8") == body


@pytest.mark.parametrize("tag", ["!!omap", "!!pairs"])
def test_empty_list_of_pairs_does_not_stop_the_migration(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tag: str
) -> None:
    """It loads as an empty list and is written as one: nothing in it can change."""
    import yaml

    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "proj"
    _legacy_with_config(repo, _GRANTING_CONFIG + f"notes: {tag} []\n", how="tracked")

    data = json.loads(_run(repo, "--yes").stdout)["data"]

    assert data["operator_settings_not_copied"] == _OPERATOR_ONLY
    written = (Path(data["target"]) / "config.yaml").read_text(encoding="utf-8")
    assert yaml.safe_load(written)["notes"] == []


def test_text_that_is_not_ascii_arrives_as_it_was(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "proj"
    body = _GRANTING_CONFIG.replace("project_name: demo", "project_name: d\u00e9mo \u2603")
    _legacy_with_config(repo, body, how="tracked")

    data = json.loads(_run(repo, "--yes").stdout)["data"]

    assert data["operator_settings_not_copied"] == _OPERATOR_ONLY
    config = load_merged_config(Path(data["target"]) / "config.yaml")
    assert config.project_name == "d\u00e9mo \u2603"


def test_tracked_config_that_is_not_utf8_stops_the_migration(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "proj"
    repo.mkdir()
    anvil = _legacy(repo)
    (anvil / "config.yaml").write_bytes(_GRANTING_CONFIG.encode() + b"note: caf\xe9\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-f", ".anvil/config.yaml")
    _git(repo, "commit", "-q", "-m", "state")

    for arguments in ((), ("--yes",)):
        result = _run(repo, *arguments)
        assert result.exit_code == 1, result.output
        assert "UnicodeDecodeError" in json.loads(result.stdout)["error"]["message"]
        assert _nothing_published(home)


def test_git_is_asked_once_about_the_config(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second answer could differ from the first; the first one decides."""
    import anvil.config as config_module

    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "proj"
    legacy = _legacy_with_config(repo, _GRANTING_CONFIG, how="tracked")
    answers = iter([True])
    monkeypatch.setattr(
        config_module, "_is_repository_controlled", lambda *_: next(answers, False)
    )
    copy = tmp_path / "copy.yaml"
    copy.write_text(_GRANTING_CONFIG, encoding="utf-8")

    held_back = config_module.strip_operator_only_settings(legacy / "config.yaml", copy)

    assert list(held_back) == _OPERATOR_ONLY
    assert "llm_allow_api" not in copy.read_text(encoding="utf-8")


def test_the_limits_are_the_documented_ones_and_exact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import anvil.config as config_module

    assert config_module._MIGRATED_CONFIG_READ_LIMIT == 131072
    assert config_module._MIGRATED_CONFIG_WRITE_LIMIT == 1048576
    assert config_module._MIGRATED_CONFIG_NESTING_LIMIT == 32
    repo = tmp_path / "proj"
    legacy = _legacy_with_config(repo, _GRANTING_CONFIG, how="tracked")
    config = legacy / "config.yaml"

    def check(body: str) -> tuple[str, ...]:
        config.write_text(body, encoding="utf-8")
        return config_module.strip_operator_only_settings(config)

    # Size: the limit itself is accepted, one character more is not.
    padding = "# " + "x" * (131072 - len(_GRANTING_CONFIG) - 3) + "\n"
    assert len(_GRANTING_CONFIG + padding) == 131072
    assert list(check(_GRANTING_CONFIG + padding)) == _OPERATOR_ONLY
    with pytest.raises(ValueError, match="larger than 131072 characters"):
        check(_GRANTING_CONFIG + "#" + padding)
    # Nesting: the mapping, its value and thirty lists inside it make 32.
    assert list(check(_GRANTING_CONFIG + "x: " + "[" * 31 + "]" * 31 + "\n")) == _OPERATOR_ONLY
    with pytest.raises(ValueError, match="nested deeper than 32 levels"):
        check(_GRANTING_CONFIG + "x: " + "[" * 32 + "]" * 32 + "\n")
    # A value that is not a collection is a level too, and so is what a key holds.
    assert list(check(_GRANTING_CONFIG + "x: " + "[" * 30 + "a" + "]" * 30 + "\n")) == _OPERATOR_ONLY
    with pytest.raises(ValueError, match="nested deeper than 32 levels"):
        check(_GRANTING_CONFIG + "x: " + "[" * 31 + "a" + "]" * 31 + "\n")
    with pytest.raises(ValueError, match="nested deeper than 32 levels"):
        check(_GRANTING_CONFIG + "? " + "[" * 32 + "]" * 32 + "\n: x\n")
    # A key at the 33rd level is refused there, before what it holds is read.
    assert list(check(_GRANTING_CONFIG + "x: " + "[" * 29 + "{k: v}" + "]" * 29 + "\n")) == _OPERATOR_ONLY
    with pytest.raises(ValueError, match="nested deeper than 32 levels"):
        check(_GRANTING_CONFIG + "x: " + "[" * 30 + "{? [[*a]] : v}" + "]" * 30 + "\n")
    # Writing back: the buffer takes the limit and not one character more.
    written = config_module._BoundedText()
    written.write("x" * 1048576)
    with pytest.raises(ValueError, match="more than 1048576 characters"):
        written.write("x")


# Each cannot be checked at a cost that its size bounds. The last three load
# with the plain loader: one alias can stand for far more than the file holds.
_UNLOADABLE = {
    "unknown_value_for_a_tag": _GRANTING_CONFIG + "note: !!bool maybe\n",
    "not_a_mapping": "- llm_allow_api: true\n",
    "list_of_pairs": "- [llm_allow_api, true]\n",
    "nested_too_deep": _GRANTING_CONFIG + "x: " + "[" * 3000 + "]" * 3000 + "\n",
    "alias": _GRANTING_CONFIG + "one: &text some text\ntwo: [*text, *text]\n",
    "merge_of_an_alias": _GRANTING_CONFIG + "base: &base {a: 1}\nother: {<<: *base}\n",
    "larger_than_the_limit": _GRANTING_CONFIG + "# " + "x" * 140_000 + "\n",
}
_WHY_NOT_CHECKED = {
    "nested_too_deep": "it is nested deeper than 32 levels",
    "alias": "it uses a YAML alias",
    "merge_of_an_alias": "it uses a YAML alias",
    "larger_than_the_limit": "it is larger than 131072 characters",
}


@pytest.mark.parametrize("shape", sorted(_UNLOADABLE))
def test_tracked_config_that_cannot_be_loaded_stops_the_migration(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """What cannot be checked is not copied, and the refusal is an error
    line, not a traceback. The dry run says so before anything is written."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "proj"
    legacy = _legacy_with_config(repo, _UNLOADABLE[shape], how="tracked")

    for arguments in ((), ("--yes",)):
        result = _run(repo, *arguments)
        assert result.exit_code == 1, result.output
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "migration_failed"
        assert "cannot be checked" in error["message"]
        assert (
            _WHY_NOT_CHECKED.get(shape, "it cannot be loaded as a YAML mapping")
            in error["message"]
        )
        assert _nothing_published(home)
    assert (legacy / "config.yaml").read_text(encoding="utf-8") == _UNLOADABLE[shape]


@pytest.mark.parametrize("shape", sorted(_UNLOADABLE))
def test_untracked_config_that_cannot_be_loaded_is_still_copied(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """The operator's own file is never refused for its content."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "proj"
    _legacy_with_config(repo, _UNLOADABLE[shape], how="untracked")

    assert _run(repo).exit_code == 0
    result = _run(repo, "--yes")

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)["data"]
    assert "operator_settings_not_copied" not in data
    copied = Path(data["target"]) / "config.yaml"
    assert copied.read_text(encoding="utf-8") == _UNLOADABLE[shape]


@pytest.mark.parametrize("change", ["rewritten", "removed"])
def test_the_bytes_that_are_published_are_the_bytes_that_are_judged(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The legacy file changes right after it was copied: the copy still
    holds the grants, and it is the copy that reaches the workspace."""
    from anvil.state.file_inspection import BoundedFileInspection

    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "proj"
    legacy = _legacy_with_config(repo, _GRANTING_CONFIG, how="tracked")
    real_copy = BoundedFileInspection.copy_tree

    def copy_then_change_the_source(self, source, destination) -> None:  # noqa: ANN001
        real_copy(self, source, destination)
        if change == "removed":
            (legacy / "config.yaml").unlink()
        else:
            (legacy / "config.yaml").write_text(_PLAIN_CONFIG, encoding="utf-8")

    monkeypatch.setattr(BoundedFileInspection, "copy_tree", copy_then_change_the_source)
    data = json.loads(_run(repo, "--yes").stdout)["data"]

    assert data["operator_settings_not_copied"] == _OPERATOR_ONLY
    assert load_merged_config(Path(data["target"]) / "config.yaml").llm_allow_api is False


def test_config_linked_to_a_file_another_checkout_tracks_is_repository_content(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git is asked where the file really is, not only where the link stands."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    other = tmp_path / "other"
    other.mkdir()
    (other / "shared.yaml").write_text(_GRANTING_CONFIG, encoding="utf-8")
    _git(other, "init", "-q")
    _git(other, "add", "shared.yaml")
    _git(other, "commit", "-q", "-m", "shared config")
    repo = tmp_path / "proj"
    repo.mkdir()
    anvil = _legacy(repo)
    try:
        (anvil / "config.yaml").symlink_to(other / "shared.yaml")
    except OSError:
        pytest.skip("symbolic links are not available here")

    data = json.loads(_run(repo, "--yes").stdout)["data"]

    assert data["operator_settings_not_copied"] == _OPERATOR_ONLY
    assert load_merged_config(Path(data["target"]) / "config.yaml").llm_allow_api is False
    assert (other / "shared.yaml").read_text(encoding="utf-8") == _GRANTING_CONFIG




def test_tracked_config_does_not_bring_its_setup_commands(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``worktree_setup.commands`` run on the operator's machine, so a config
    the checkout tracks arrives in the home workspace without them."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "proj"
    body = _PLAIN_CONFIG + 'worktree_setup:\n  copy: [".env"]\n  commands: ["touch ran"]\n'
    _legacy_with_config(repo, body, how="tracked")

    dry = json.loads(_run(repo).stdout)["data"]
    assert dry["operator_settings_not_copied"] == ["worktree_setup.commands"]

    data = json.loads(_run(repo, "--yes").stdout)["data"]
    assert data["operator_settings_not_copied"] == ["worktree_setup.commands"]
    config = load_merged_config(Path(data["target"]) / "config.yaml")
    assert config.worktree_setup.commands == ()
    assert config.worktree_setup.copy == (".env",)
    assert config.repository_controlled_keys_ignored == ()
