"""Deleting state.db and its sidecars tolerates a file that is already gone.

SQLite removes ``-wal`` and ``-shm`` when the last connection to a database
closes, in whichever process holds it. Code that looks a sidecar up and then
deletes it can find it and fail to remove it. These tests stand in for that
other process: every lookup says the sidecars are there, and they are not.
"""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from anvil.cli import app
from anvil.clock import FrozenClock
from anvil.state.snapshot import serialize_state
from anvil.state.sqlite import SqliteBackend

runner = CliRunner()
_SIDECARS = ("-wal", "-shm", "-journal")


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["init", "--name", "P"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return tmp_path / ".anvil"


@pytest.fixture
def sidecars_found_then_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    real_exists, real_path_exists = os.path.exists, Path.exists
    monkeypatch.setattr(
        os.path, "exists", lambda p: str(p).endswith(_SIDECARS) or real_exists(p)
    )
    monkeypatch.setattr(
        Path,
        "exists",
        lambda self, **kw: str(self).endswith(_SIDECARS) or real_path_exists(self, **kw),
    )


def _backend(state_dir: Path, storage: str = "local") -> SqliteBackend:
    backend = SqliteBackend(
        db_path=str(state_dir / "state.db"),
        events_path=str(state_dir / "events.jsonl"),
        clock=FrozenClock(datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)),
        events_storage=storage,
    )
    backend.initialize()
    return backend


@pytest.mark.usefixtures("sidecars_found_then_gone")
@pytest.mark.parametrize("bounded", [False, True])
def test_replay_survives_a_sidecar_that_vanished(project: Path, bounded: bool) -> None:
    backend = _backend(project)
    try:
        before = serialize_state(backend)
        events = str(project / "events.jsonl")
        if bounded:
            last = json.loads(Path(events).read_text().splitlines()[-1])
            backend.replay_to_event_id(events, last["id"])
        else:
            backend.replay_from_empty(events)
        assert serialize_state(backend) == before
    finally:
        backend.close()


@pytest.mark.usefixtures("sidecars_found_then_gone")
def test_git_backed_replay_survives_a_sidecar_that_vanished(tmp_path: Path) -> None:
    """The git-backed paths are the ones an ordinary command reaches: opening
    State after a pull rebuilds the live projection through them."""
    events = tmp_path / "events.jsonl"
    events.touch()
    backend = _backend(tmp_path, storage="git")
    try:
        backend.replay_from_empty(str(events))
        # The delete comes before the search for the event, so an id that is
        # not in the log still walks the bounded path's delete.
        with pytest.raises(ValueError, match="not found"):
            backend.replay_to_event_id(str(events), "E-000000000000")
    finally:
        backend.close()


@pytest.mark.usefixtures("project", "sidecars_found_then_gone")
def test_forced_init_survives_a_sidecar_that_vanished() -> None:
    result = runner.invoke(
        app, ["init", "--name", "Again", "--force"], catch_exceptions=False
    )
    assert result.exit_code == 0, result.output
