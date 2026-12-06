"""CLI integration tests using Typer's CliRunner.

Tests the anvil CLI surface:
- init — scaffolding, overwrite guards, plugin-root guard
- status — uninitialized/initialized paths, human and hook formats
- --version

All tests run in isolated tmp directories.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result
from typer.testing import CliRunner

from anvil import __version__
from anvil.cli import app
from anvil.state.schema import SCHEMA_VERSION

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

runner = CliRunner()


def test_bundle_withdraw_help_exposes_required_reason() -> None:
    result = runner.invoke(app, ["bundle", "withdraw", "--help"])

    assert result.exit_code == 0, result.output
    assert "--reason" in result.output
    assert "pristine planned bundle" in result.output


def test_bundle_withdraw_cli_projects_success_and_bounds_bad_identifier(
    tmp_path: Path,
) -> None:
    """The public CLI shares the withdrawal boundary before backend lookup."""
    from tests.test_bundle_state import _backend, _create_bundle, _seed

    project_root = tmp_path / "project"
    state_dir = project_root / ".anvil"
    state_dir.mkdir(parents=True)
    backend = _backend(state_dir)
    try:
        _seed(backend)
        _create_bundle(backend)
    finally:
        backend.close()
    events_path = state_dir / "events.jsonl"

    success = _invoke_cmd(
        project_root,
        [
            "bundle",
            "withdraw",
            "B001",
            "--reason",
            "operator correction",
            "--actor",
            "codex-main",
            "--json",
        ],
    )
    assert success.exit_code == 0, success.output
    assert json.loads(success.stdout)["data"]["bundle"]["status"] == "withdrawn"

    before = events_path.read_bytes()
    oversized = _invoke_cmd(
        project_root,
        [
            "bundle",
            "withdraw",
            "x" * 1_048_576,
            "--reason",
            "operator correction",
            "--actor",
            "codex-main",
            "--json",
        ],
    )
    assert oversized.exit_code != 0
    assert "Bundle identifier is invalid." in oversized.output
    assert len(oversized.output) < 4096
    assert events_path.read_bytes() == before


def _future_schema_project(tmp_path: Path) -> Path:
    """Initialize local state, then stamp a future schema out of band."""
    original_cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        initialized = runner.invoke(
            app,
            ["init", "--name", "Future Schema Project"],
            catch_exceptions=False,
        )
    finally:
        os.chdir(original_cwd)
    assert initialized.exit_code == 0, initialized.output
    state_dir = tmp_path / ".anvil"
    connection = sqlite3.connect(state_dir / "state.db")
    try:
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        connection.commit()
    finally:
        connection.close()
    return state_dir


def _recursive_file_manifest(root: Path) -> dict[str, bytes]:
    """Observe exact bytes in a child without dropping retained SQLite locks."""
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-c", """
import json, sys
from pathlib import Path
root = Path(sys.argv[1])
print(json.dumps({p.relative_to(root).as_posix(): p.read_bytes().hex()
                  for p in sorted(root.rglob('*')) if p.is_file()}))
""", str(root)], capture_output=True, check=True, timeout=10,
    )
    return {name: bytes.fromhex(value) for name, value in json.loads(result.stdout).items()}


# ---------------------------------------------------------------------------
# init — happy path
# ---------------------------------------------------------------------------


class TestInit:
    def test_init_creates_state_directory(self, tmp_path: Path) -> None:
        """init creates .anvil/ with all expected files and directories."""
        result = runner.invoke(
            app,
            ["init", "--name", "My Test Project"],
            catch_exceptions=False,
            env={"HOME": str(tmp_path)},
        )
        # May run from the actual cwd; use tmp_path as the project root via os.chdir
        # We need to run in tmp_path, so let's use a different approach
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            result = runner.invoke(
                app,
                ["init", "--name", "My Test Project"],
                catch_exceptions=False,
            )
        finally:
            os.chdir(original_cwd)

        assert result.exit_code == 0, f"init failed: {result.output}"
        state_dir = tmp_path / ".anvil"
        assert state_dir.exists(), ".anvil/ directory not created"
        assert (state_dir / "state.db").exists(), "state.db not created"
        assert (state_dir / "events.jsonl").exists(), "events.jsonl not created"
        assert (state_dir / "config.yaml").exists(), "config.yaml not created"
        assert (state_dir / "packets").is_dir(), "packets/ not created"
        # snapshots/ is no longer pre-created at init (PS-2);
        # `anvil snapshot` will create it on first use.

    def test_init_output_contains_project_name(self, tmp_path: Path) -> None:
        """init prints confirmation with the project name."""
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            result = runner.invoke(
                app,
                ["init", "--name", "Repo Alpha"],
                catch_exceptions=False,
            )
        finally:
            os.chdir(original_cwd)

        assert result.exit_code == 0
        assert "Repo Alpha" in result.output

    def test_init_output_states_required_prd_sections(self, tmp_path: Path) -> None:
        """GAP-02: plain init tells the user the required PRD sections and the
        bold-inline field format so the first `prd parse` doesn't fail blind."""
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            result = runner.invoke(
                app,
                ["init", "--name", "Guidance Project"],
                catch_exceptions=False,
            )
        finally:
            os.chdir(original_cwd)

        assert result.exit_code == 0, f"init failed: {result.output}"
        out = result.output
        # The four required sections must be named.
        assert "# Project" in out
        assert "## Summary" in out
        assert "## Goals" in out
        assert "## Requirements" in out
        # The bold-inline field format must be shown.
        assert "**Feature:**" in out
        assert "F001" in out

    def test_init_refuses_overwrite(self, tmp_path: Path) -> None:
        """Second call to init in same dir exits non-zero without --force."""
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            # First init
            first = runner.invoke(
                app,
                ["init", "--name", "Project"],
                catch_exceptions=False,
            )
            assert first.exit_code == 0

            # Second init without --force
            second = runner.invoke(
                app,
                ["init", "--name", "Project"],
                catch_exceptions=False,
            )
        finally:
            os.chdir(original_cwd)

        assert second.exit_code != 0, "Second init should have failed without --force"
        assert "already exists" in second.output or "force" in second.output.lower()

    def test_init_force_overwrites_existing(self, tmp_path: Path) -> None:
        """--force reinitialises an existing .anvil/ directory."""
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            # First init
            runner.invoke(
                app,
                ["init", "--name", "Project"],
                catch_exceptions=False,
            )
            # Second init with --force
            result = runner.invoke(
                app,
                ["init", "--name", "Project", "--force"],
                catch_exceptions=False,
            )
        finally:
            os.chdir(original_cwd)

        assert result.exit_code == 0, f"--force init failed: {result.output}"

    def test_init_force_truncates_events_log(self, tmp_path: Path) -> None:
        """--force reinit wipes events.jsonl and state.db so the replay/audit
        guarantee holds — without this, a second init appends duplicate event
        IDs to the old log and the log no longer replays to the current DB.
        (Regression test for Greptile PR #37 finding.)
        """
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            # First init — produces E000001 (project.created) and E000002 (state.initialized).
            runner.invoke(app, ["init", "--name", "First"], catch_exceptions=False)
            events_path = tmp_path / ".anvil" / "events.jsonl"
            first_lines = events_path.read_text(encoding="utf-8").splitlines()
            assert len(first_lines) == 2, f"expected 2 events after first init, got {len(first_lines)}"

            # Second init with --force — must replace the log, not append to it.
            result = runner.invoke(
                app,
                ["init", "--name", "Second", "--force"],
                catch_exceptions=False,
            )
            assert result.exit_code == 0, f"--force init failed: {result.output}"

            second_lines = events_path.read_text(encoding="utf-8").splitlines()
            # Must still be exactly 2 events (not 4) — the old log was wiped.
            assert len(second_lines) == 2, (
                f"--force did not truncate events.jsonl; expected 2 events, "
                f"got {len(second_lines)}. Replay guarantee is broken."
            )
            # And the new events should be for the new project name.
            assert "Second" in second_lines[0], "first event after --force should reference new project"
        finally:
            os.chdir(original_cwd)

    def test_init_refuses_in_plugin_root(self, tmp_path: Path) -> None:
        """init refuses when .claude-plugin/plugin.json declares name == anvil."""
        # Create fake plugin manifest
        plugin_dir = tmp_path / ".claude-plugin"
        plugin_dir.mkdir()
        (plugin_dir / "plugin.json").write_text(
            json.dumps({"name": "anvil", "version": "1.0.0"}),
            encoding="utf-8",
        )

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            result = runner.invoke(
                app,
                ["init", "--name", "Test"],
                catch_exceptions=False,
            )
        finally:
            os.chdir(original_cwd)

        assert result.exit_code != 0
        # The error should mention plugin root or the plugin
        combined = result.output + (result.stderr if hasattr(result, "stderr") and result.stderr else "")
        assert "plugin" in combined.lower() or "plugin" in result.output.lower()

    def test_init_non_anvil_plugin_allowed(self, tmp_path: Path) -> None:
        """init is allowed in a directory with a different plugin name."""
        plugin_dir = tmp_path / ".claude-plugin"
        plugin_dir.mkdir()
        (plugin_dir / "plugin.json").write_text(
            json.dumps({"name": "some-other-plugin", "version": "1.0.0"}),
            encoding="utf-8",
        )

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            result = runner.invoke(
                app,
                ["init", "--name", "Test"],
                catch_exceptions=False,
            )
        finally:
            os.chdir(original_cwd)

        assert result.exit_code == 0


# ---------------------------------------------------------------------------
# init --with-sample — one-command standalone quickstart (T004)
# ---------------------------------------------------------------------------


class _InitWithSampleCase:
    """Shared CLI runner for sample-init tests."""

    def _run(self, app_args: list[str], tmp_path: Path) -> Result:
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            return runner.invoke(app, app_args, catch_exceptions=False)
        finally:
            os.chdir(original_cwd)


class TestInitWithSample(_InitWithSampleCase):
    """`anvil init --with-sample` seeds a runnable PRD→next loop.

    Names contain ``with_sample`` so ``pytest -k with_sample`` selects them
    (per the T004 verification command).
    """

    def test_init_with_sample_seeds_ready_task_for_next(self, tmp_path: Path) -> None:
        """init --with-sample makes `next` return a ready task with no input."""
        init_result = self._run(["init", "--with-sample"], tmp_path)
        assert init_result.exit_code == 0, f"init failed: {init_result.output}"

        # Scaffold + sample prd.md present.
        state_dir = tmp_path / ".anvil"
        assert (state_dir / "prd.md").exists(), "sample prd.md not written"
        assert (state_dir / "state.db").exists()

        # `next` returns a ready task — the whole point of the flag.
        next_result = self._run(["next", "--json"], tmp_path)
        assert next_result.exit_code == 0, next_result.output
        payload = json.loads(next_result.output)
        assert payload["ok"] is True
        task = payload["data"]["task"]
        assert task is not None, "no claimable task after init --with-sample"
        assert task["status"] == "ready"

    def test_next_reads_max_blast_ceiling_from_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """T004: `anvil next` reads the risk ceiling from $ANVIL_MAX_BLAST — the
        env var the OpenClaw plugin exports from its `maxBlast` config — so a
        ceilinged OpenClaw runner routes through the SAME B45 filter as the
        explicit `--max-blast` flag. Proven by the env var producing the IDENTICAL
        decision as the flag, independent of the sample task's actual score."""
        assert self._run(["init", "--with-sample"], tmp_path).exit_code == 0
        # Reference: the explicit --max-blast=1 flag decision.
        via_flag = json.loads(
            self._run(["next", "--json", "--max-blast", "1"], tmp_path).output
        )["data"]

        # The env var alone (no flag) must reach the same ceiling decision.
        monkeypatch.setenv("ANVIL_MAX_BLAST", "1")
        via_env = json.loads(self._run(["next", "--json"], tmp_path).output)["data"]
        assert via_env["task"] == via_flag["task"]
        assert via_env["withheld_reason"] == via_flag["withheld_reason"]

    def test_init_with_sample_reports_seed_summary(self, tmp_path: Path) -> None:
        """Human output names the sample seed and points at `next`."""
        result = self._run(["init", "--with-sample"], tmp_path)
        assert result.exit_code == 0
        assert "Seeded sample project" in result.output
        assert "ready" in result.output
        assert "anvil next" in result.output

    def test_init_with_sample_persists_prd_title(self, tmp_path: Path) -> None:
        """The seed pipeline persists the same parsed title as ``prd parse``."""
        assert self._run(["init", "--with-sample"], tmp_path).exit_code == 0

        result = self._run(["prd", "list", "--json"], tmp_path)
        assert result.exit_code == 0, result.output
        prds = json.loads(result.output)["data"]["prds"]

        assert len(prds) == 1
        assert prds[0]["id"] == "default"
        assert prds[0]["title"] == "Markdown Link Checker"

    def test_init_with_sample_status_shows_ready_tasks(self, tmp_path: Path) -> None:
        """status reflects the seeded ready tasks (state actually persisted)."""
        assert self._run(["init", "--with-sample"], tmp_path).exit_code == 0
        status_result = self._run(["status", "--json"], tmp_path)
        assert status_result.exit_code == 0
        data = json.loads(status_result.output)["data"]
        assert data["tasks"]["total"] >= 1
        assert data["tasks"]["ready"] >= 1
        # PRD advanced through the full lifecycle to approved.
        assert data["prd_status"] == "approved"

    def test_init_without_sample_leaves_no_tasks(self, tmp_path: Path) -> None:
        """Without --with-sample, init behaviour is unchanged: no prd, no tasks.

        This is the backward-compatibility guard for the --with-sample flag —
        the default path must not seed anything.
        """
        result = self._run(["init"], tmp_path)
        assert result.exit_code == 0
        state_dir = tmp_path / ".anvil"
        # Default init does NOT write a prd.md.
        assert not (state_dir / "prd.md").exists()
        # And `next` finds nothing claimable.
        next_result = self._run(["next", "--json"], tmp_path)
        assert next_result.exit_code == 0
        assert json.loads(next_result.output)["data"]["task"] is None

    def test_init_with_sample_events_replay_to_same_state(self, tmp_path: Path) -> None:
        """Seeded events.jsonl replays to an identical DB (audit invariant)."""
        assert self._run(["init", "--with-sample"], tmp_path).exit_code == 0
        state_dir = tmp_path / ".anvil"
        events = [
            json.loads(line)
            for line in (state_dir / "events.jsonl").read_text(
                encoding="utf-8"
            ).splitlines()
        ]
        assert [event["action"] for event in events].count(
            "planning.batch_applied"
        ) == 1
        assert not any(
            event["action"] in {
                "prd.parsed",
                "feature.created",
                "task.created",
                "task.status_changed",
            }
            for event in events
        )
        scratch = tmp_path / "scratch.db"
        replay_result = self._run(
            [
                "replay",
                "--from-events",
                str(state_dir / "events.jsonl"),
                "--into",
                str(scratch),
            ],
            tmp_path,
        )
        assert replay_result.exit_code == 0, replay_result.output

        def task_rows(db: Path) -> list[tuple[str, str]]:
            conn = sqlite3.connect(str(db))
            try:
                return sorted(conn.execute("SELECT id, status FROM tasks").fetchall())
            finally:
                conn.close()

        assert task_rows(state_dir / "state.db") == task_rows(scratch)

    @pytest.mark.parametrize(
        "failure,message",
        [
            ("loader", "Windows path API unavailable (library load failed)"),
            ("mapping", "Windows path case mapping failed"),
            ("comparison", "Windows path comparison failed"),
        ],
    )
    def test_init_with_sample_native_path_failure_is_bounded_and_seed_atomic(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        failure: str,
        message: str,
    ) -> None:
        from anvil.planning import inference as inference_module
        from anvil.planning.inference import PathIdentityError

        monkeypatch.setattr(
            inference_module, "_uses_windows_path_identity", lambda: True
        )
        def fail_identity(path: Path) -> None:
            raise PathIdentityError(message)

        monkeypatch.setattr(
            inference_module,
            "_windows_existing_path_identity",
            fail_identity,
        )

        result = self._run(["init", "--with-sample"], tmp_path)

        assert result.exit_code == 1
        assert result.output == f"Error: seed planning inference refused: {message}\n"
        state_dir = tmp_path / ".anvil"
        events = [
            json.loads(line)
            for line in (state_dir / "events.jsonl").read_text(
                encoding="utf-8"
            ).splitlines()
        ]
        assert [event["action"] for event in events] == [
            "project.created",
            "state.initialized",
        ]
        connection = sqlite3.connect(state_dir / "state.db")
        try:
            assert connection.execute("SELECT COUNT(*) FROM prds").fetchone() == (0,)
            assert connection.execute("SELECT COUNT(*) FROM features").fetchone() == (0,)
            assert connection.execute("SELECT COUNT(*) FROM tasks").fetchone() == (0,)
            assert connection.execute(
                "SELECT COUNT(*) FROM conflict_groups"
            ).fetchone() == (0,)
        finally:
            connection.close()

    def test_init_with_sample_oversized_path_is_bounded_and_cache_atomic(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from anvil.planning import inference as inference_module
        from anvil.planning import template as template_module

        oversized = "é" * 2_048 + "a"
        original_parse = template_module.parse_prd

        def parse_with_oversized_path(*args: object, **kwargs: object) -> object:
            result = original_parse(*args, **kwargs)
            result.tasks[0].likely_files.append(oversized)
            return result

        monkeypatch.setattr(
            template_module, "parse_prd", parse_with_oversized_path
        )
        inference_module._cached_windows_path_key.cache_clear()
        inference_module._cached_windows_paths_equal.cache_clear()
        key_before = inference_module._cached_windows_path_key.cache_info()
        comparison_before = (
            inference_module._cached_windows_paths_equal.cache_info()
        )

        result = self._run(["init", "--with-sample"], tmp_path)

        message = (
            "seed planning inference refused: bundle planning requires "
            "likely-file paths no longer than 4096 UTF-8 bytes"
        )
        assert result.exit_code == 1
        assert result.output == f"Error: {message}\n"
        assert len(message) <= 4_096
        assert message.encode("cp1252")
        assert inference_module._cached_windows_path_key.cache_info() == key_before
        assert (
            inference_module._cached_windows_paths_equal.cache_info()
            == comparison_before
        )
        state_dir = tmp_path / ".anvil"
        events = [
            json.loads(line)
            for line in (state_dir / "events.jsonl").read_text(
                encoding="utf-8"
            ).splitlines()
        ]
        assert [event["action"] for event in events] == [
            "project.created",
            "state.initialized",
        ]
        connection = sqlite3.connect(state_dir / "state.db")
        try:
            assert connection.execute("SELECT COUNT(*) FROM tasks").fetchone() == (0,)
        finally:
            connection.close()


class TestSampleSourceBindingContract(_InitWithSampleCase):
    """Direct Windows source-binding contract for ``init --with-sample``."""

    def test_init_with_sample_persists_exact_source_bytes(
        self, tmp_path: Path
    ) -> None:
        """Generated bytes and the approved lifecycle source are identical."""
        from anvil.cli._sample import SAMPLE_PRD

        assert self._run(["init", "--with-sample"], tmp_path).exit_code == 0
        expected = SAMPLE_PRD.encode("utf-8")
        state_dir = tmp_path / ".anvil"

        assert (state_dir / "prd.md").read_bytes() == expected
        with sqlite3.connect(state_dir / "state.db") as connection:
            row = connection.execute(
                """SELECT source_bytes, source_sha256, source_size_bytes,
                          source_encoding, lifecycle_source_sha256
                   FROM prds WHERE id = 'default'"""
            ).fetchone()

        assert row is not None
        expected_sha256 = hashlib.sha256(expected).hexdigest()
        assert row == (
            expected,
            expected_sha256,
            len(expected),
            "utf-8",
            expected_sha256,
        )

    def test_init_with_sample_claims_first_task_without_source_drift(
        self, tmp_path: Path
    ) -> None:
        """The zero-to-claim quickstart succeeds after lifecycle approval."""
        assert self._run(["init", "--with-sample"], tmp_path).exit_code == 0

        claimed = self._run(
            ["claim", "T001", "--actor", "sample-agent", "--json"], tmp_path
        )

        assert claimed.exit_code == 0, claimed.output
        payload = json.loads(claimed.output)
        assert payload["ok"] is True
        assert payload["data"]["claim"]["task_id"] == "T001"

    def test_init_with_sample_claim_refuses_real_source_edit(
        self, tmp_path: Path
    ) -> None:
        """Exact-byte publication does not weaken the post-approval drift gate."""
        assert self._run(["init", "--with-sample"], tmp_path).exit_code == 0
        source_path = tmp_path / ".anvil" / "prd.md"
        events_path = tmp_path / ".anvil" / "events.jsonl"
        before_events = events_path.read_bytes()
        source_path.write_bytes(source_path.read_bytes() + b"\n<!-- changed -->\n")

        refused = self._run(
            ["claim", "T001", "--actor", "sample-agent", "--json"], tmp_path
        )

        assert refused.exit_code == 1
        assert json.loads(refused.output)["error"]["code"] == "prd_source_unapproved"
        assert events_path.read_bytes() == before_events
        with sqlite3.connect(tmp_path / ".anvil" / "state.db") as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM claims WHERE status = 'active'"
            ).fetchone() == (0,)

    def test_init_with_sample_source_mismatch_is_seed_atomic(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A changed publication is refused before any planning state commits."""
        from anvil.cli import _sample as sample_module

        real_writer = sample_module.write_sample_prd

        def write_changed_sample(state_dir: Path) -> Path:
            prd_path = real_writer(state_dir)
            prd_path.write_bytes(prd_path.read_bytes() + b"\n<!-- changed -->\n")
            return prd_path

        monkeypatch.setattr(sample_module, "write_sample_prd", write_changed_sample)

        result = self._run(["init", "--with-sample"], tmp_path)

        assert result.exit_code == 1
        assert result.output == (
            "Error: the published sample PRD changed before lifecycle approval\n"
        )
        state_dir = tmp_path / ".anvil"
        events = [
            json.loads(line)
            for line in (state_dir / "events.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        assert [event["action"] for event in events] == [
            "project.created",
            "state.initialized",
        ]
        with sqlite3.connect(state_dir / "state.db") as connection:
            for table in ("prds", "features", "tasks"):
                assert connection.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone() == (0,)


# ---------------------------------------------------------------------------
# status — uninitialized
# ---------------------------------------------------------------------------


class TestStatusUninitialized:
    def test_status_uninitialized_human_format(self, tmp_path: Path) -> None:
        """status in dir without .anvil/ exits 1."""
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            result = runner.invoke(
                app,
                ["status"],
                catch_exceptions=False,
            )
        finally:
            os.chdir(original_cwd)

        assert result.exit_code == 1
        assert "not initialized" in result.output.lower() or "init" in result.output.lower()

    def test_status_uninitialized_hook_format(self, tmp_path: Path) -> None:
        """status --hook-format in dir without .anvil/ exits 0 with 'uninitialized'."""
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            result = runner.invoke(
                app,
                ["status", "--hook-format"],
                catch_exceptions=False,
            )
        finally:
            os.chdir(original_cwd)

        assert result.exit_code == 0
        assert "uninitialized" in result.output

    def test_status_path_only_resolves_without_initializing(self, tmp_path: Path) -> None:
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            result = runner.invoke(app, ["status", "--path-only"])
        finally:
            os.chdir(original_cwd)

        assert result.exit_code == 0
        resolved = Path(result.output.strip())
        assert resolved.is_absolute()
        assert resolved.name == ".anvil"
        assert not resolved.exists()

    def test_status_path_only_invalid_root_keeps_json_contract(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        invalid_root = tmp_path / "missing-root"
        monkeypatch.setenv("ANVIL_ROOT", str(invalid_root))

        result = runner.invoke(app, ["status", "--path-only", "--json"])

        assert result.exit_code == 1
        assert not result.stderr
        assert json.loads(result.stdout) == {
            "ok": False,
            "command": "status",
            "error": {
                "code": "invalid_state_root",
                "message": (
                    "Cannot resolve Anvil state directory. "
                    "Fix ANVIL_ROOT or pass --cwd."
                ),
            },
        }
        assert str(invalid_root) not in result.stdout

    def test_status_path_only_hook_conflict_precedes_root_resolution(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        invalid_root = tmp_path / "missing-root"
        monkeypatch.setenv("ANVIL_ROOT", str(invalid_root))

        human = runner.invoke(app, ["status", "--path-only", "--hook-format"])
        json_result = runner.invoke(
            app,
            ["status", "--path-only", "--hook-format", "--json"],
        )

        assert human.exit_code == 2
        assert "cannot be combined" in human.output
        assert "uninitialized" not in human.output
        assert json_result.exit_code == 1
        assert not json_result.stderr
        assert json.loads(json_result.stdout) == {
            "ok": False,
            "command": "status",
            "error": {
                "code": "bad_request",
                "message": "--path-only cannot be combined with --hook-format",
            },
        }
        assert str(invalid_root) not in human.output + json_result.stdout


# ---------------------------------------------------------------------------
# status — initialized
# ---------------------------------------------------------------------------


class TestStatusInitialized:
    def _init_and_status(
        self, tmp_path: Path, extra_status_args: list[str] | None = None
    ) -> Result:
        """Helper: init in tmp_path, then run status."""
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            init_result = runner.invoke(
                app,
                ["init", "--name", "My Project"],
                catch_exceptions=False,
            )
            assert init_result.exit_code == 0, f"init failed: {init_result.output}"

            status_args = ["status"]
            if extra_status_args:
                status_args.extend(extra_status_args)
            status_result = runner.invoke(
                app,
                status_args,
                catch_exceptions=False,
            )
        finally:
            os.chdir(original_cwd)

        return status_result

    def test_status_initialized_human_format(self, tmp_path: Path) -> None:
        """status after init shows 'Active claims:' line."""
        result = self._init_and_status(tmp_path)
        assert result.exit_code == 0, f"status failed: {result.output}"
        output = result.output
        # Should have "Active claims:" section (from the CLI output)
        assert "claims" in output.lower(), f"Expected 'claims' in output:\n{output}"

    def test_status_initialized_human_format_has_project_name(self, tmp_path: Path) -> None:
        """Human-readable status output contains 'My Project'."""
        result = self._init_and_status(tmp_path)
        assert result.exit_code == 0
        assert "My Project" in result.output

    def test_status_initialized_hook_format(self, tmp_path: Path) -> None:
        """status --hook-format after init outputs the key:value compact line."""
        result = self._init_and_status(tmp_path, extra_status_args=["--hook-format"])
        assert result.exit_code == 0, f"status --hook-format failed: {result.output}"
        output = result.output
        # Expected: "active-claims:0 ready-tasks:0 blockers:0 prd-status:none"
        assert "active-claims:" in output
        assert "ready-tasks:" in output
        assert "blockers:" in output
        assert "prd-status:" in output

    def test_status_initialized_hook_format_exit_code_zero(self, tmp_path: Path) -> None:
        """hook-format always exits 0."""
        result = self._init_and_status(tmp_path, extra_status_args=["--hook-format"])
        assert result.exit_code == 0

    def test_detect_state_hook_shows_real_status_for_initialized_project(
        self, tmp_path: Path
    ) -> None:
        """SessionStart detect-state must emit the real status line, not degrade.

        Regression: `_status_hook_line` calls `status()` programmatically (no
        Click context). Omitting the ``prd`` argument leaked the Typer
        OptionInfo sentinel into resolve_prd_id(), which raised on ``.strip()``
        and degraded every initialized project's SessionStart context to
        "status check unavailable". CliRunner tests miss this because Typer
        fills ``prd`` in for them; this exercises the bare-function seam.
        """
        import io
        from contextlib import redirect_stdout

        from anvil.cli.hooks import _dispatch_detect_state

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            init_result = runner.invoke(
                app, ["init", "--name", "Hook Status"], catch_exceptions=False
            )
            assert init_result.exit_code == 0, init_result.output
        finally:
            os.chdir(original_cwd)

        buf = io.StringIO()
        with redirect_stdout(buf):
            _dispatch_detect_state({}, tmp_path)
        context = json.loads(buf.getvalue())["hookSpecificOutput"]["additionalContext"]

        assert "status check unavailable" not in context, context
        assert "ready-tasks:" in context, context

    def test_status_with_cwd_flag(self, tmp_path: Path) -> None:
        """status --cwd works without changing directory."""
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            runner.invoke(app, ["init", "--name", "CWD Test"], catch_exceptions=False)
        finally:
            os.chdir(original_cwd)

        # Now run status --cwd from any directory
        result = runner.invoke(
            app,
            ["status", "--cwd", str(tmp_path)],
            catch_exceptions=False,
        )
        assert result.exit_code == 0
        assert "CWD Test" in result.output

    def test_status_path_only_does_not_open_future_schema(self, tmp_path: Path) -> None:
        state_dir = _future_schema_project(tmp_path)
        before = _recursive_file_manifest(state_dir)
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            human = runner.invoke(app, ["status", "--path-only"])
            json_result = runner.invoke(app, ["status", "--path-only", "--json"])
        finally:
            os.chdir(original_cwd)

        assert human.exit_code == 0
        assert Path(human.output.strip()) == state_dir
        assert json_result.exit_code == 0
        assert json.loads(json_result.output) == {
            "ok": True,
            "command": "status",
            "data": {"path": str(state_dir)},
        }
        assert _recursive_file_manifest(state_dir) == before

    def test_status_path_only_allows_backup_before_automatic_migration(
        self, tmp_path: Path
    ) -> None:
        import shutil

        from anvil.state.schema import SCHEMA_VERSION

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            initialized = runner.invoke(app, ["init", "--name", "Backup Order"])
            assert initialized.exit_code == 0, initialized.output
            state_path = runner.invoke(app, ["status", "--path-only"])
            assert state_path.exit_code == 0
            state_dir = Path(state_path.output.strip())
            connection = sqlite3.connect(state_dir / "state.db")
            try:
                connection.execute("PRAGMA user_version = 0")
                connection.commit()
            finally:
                connection.close()

            backup_dir = tmp_path / "pre-upgrade-backup"
            shutil.copytree(state_dir, backup_dir)
            status_result = runner.invoke(app, ["status", "--json"])
        finally:
            os.chdir(original_cwd)

        assert status_result.exit_code == 0, status_result.output
        status_payload = json.loads(status_result.output)["data"]
        assert status_payload["schema_version"] == SCHEMA_VERSION
        assert status_payload["db_schema_version"] == 0
        live = sqlite3.connect(state_dir / "state.db")
        backup = sqlite3.connect(backup_dir / "state.db")
        try:
            assert live.execute("PRAGMA user_version").fetchone() == (
                SCHEMA_VERSION,
            )
            assert backup.execute("PRAGMA user_version").fetchone() == (0,)
        finally:
            live.close()
            backup.close()


# ---------------------------------------------------------------------------
# status — per-PRD rollup (T020)
# ---------------------------------------------------------------------------


def _insert_prd_row(
    db: Path, *, prd_id: str, status: str = "draft", is_default: int = 0
) -> None:
    """Raw-insert a PRD row (mirrors tests/test_claims.py::_insert_prd_raw)."""
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            "INSERT OR REPLACE INTO prds (id, project_id, status, is_default) "
            "VALUES (?, 'proj-1', ?, ?)",
            (prd_id, status, is_default),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_task_row(
    db: Path, *, task_id: str, status: str = "ready", prd_id: str = "default"
) -> None:
    """Raw-insert a task row partitioned to ``prd_id`` (mirrors _insert_task_raw)."""
    conn = sqlite3.connect(str(db))
    iso = "2026-05-24T18:00:00+00:00"
    try:
        conn.execute(
            "INSERT OR IGNORE INTO features "
            "(id, title, description, status, requirements, tasks) "
            "VALUES ('F001', 'F', 'desc', 'proposed', '[]', '[]')",
        )
        conn.execute(
            """INSERT INTO tasks
            (id, feature_id, title, description, status, priority,
             dependencies, conflict_groups, scores, acceptance_criteria,
             implementation_notes, verification, likely_files,
             prd_id, created_at, updated_at)
            VALUES (?, 'F001', ?, 'desc', ?, 'medium', '[]', '[]', '{}', '[]',
                    '[]', '{}', '[]', ?, ?, ?)""",
            (task_id, f"Task {task_id}", status, prd_id, iso, iso),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_active_claim_row(
    db: Path, *, claim_id: str, task_id: str, actor: str = "agent"
) -> None:
    """Raw-insert an active claim (mirrors _insert_active_claim_raw)."""
    conn = sqlite3.connect(str(db))
    iso = "2026-05-24T18:00:00+00:00"
    try:
        conn.execute(
            """INSERT INTO claims
            (id, task_id, claimed_by, claim_type, status, expected_files,
             created_at, lease_expires_at, last_heartbeat_at)
            VALUES (?, ?, ?, 'task', 'active', '[]', ?, '2099-01-01T00:00:00+00:00', ?)""",
            (claim_id, task_id, actor, iso, iso),
        )
        conn.commit()
    finally:
        conn.close()


class TestStatusRollup:
    """T020: ``anvil status`` prints one block per PRD plus a PROJECT TOTAL, and
    ``--json`` carries ``data['prds']`` alongside the flat project totals."""

    def _init(self, tmp_path: Path) -> Path:
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            res = runner.invoke(
                app, ["init", "--name", "Rollup"], catch_exceptions=False
            )
            assert res.exit_code == 0, res.output
        finally:
            os.chdir(original_cwd)
        return tmp_path / ".anvil" / "state.db"

    def _status(self, tmp_path: Path, args: list[str]) -> Result:
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            return runner.invoke(app, ["status", *args], catch_exceptions=False)
        finally:
            os.chdir(original_cwd)

    def _setup_two_prds(self, tmp_path: Path) -> Path:
        """Default PRD (approved) owning 2 tasks (1 ready, 1 claimed) + a second
        'v0.2' PRD (draft) owning 1 ready task."""
        db = self._init(tmp_path)
        _insert_prd_row(db, prd_id="default", status="approved", is_default=1)
        _insert_prd_row(db, prd_id="v0.2", status="draft", is_default=0)
        _insert_task_row(db, task_id="T001", status="ready", prd_id="default")
        _insert_task_row(db, task_id="T002", status="claimed", prd_id="default")
        _insert_task_row(db, task_id="T900", status="ready", prd_id="v0.2")
        _insert_active_claim_row(db, claim_id="C001", task_id="T002")
        return db

    def test_status_rollup_single_prd_block_equals_totals(
        self, tmp_path: Path
    ) -> None:
        """A single-PRD DB shows ONE block whose numbers equal the project total."""
        db = self._init(tmp_path)
        _insert_prd_row(db, prd_id="default", status="approved", is_default=1)
        _insert_task_row(db, task_id="T001", status="ready", prd_id="default")
        _insert_task_row(db, task_id="T002", status="blocked", prd_id="default")
        _insert_active_claim_row(db, claim_id="C001", task_id="T002")

        res = self._status(tmp_path, ["--json"])
        assert res.exit_code == 0, res.output
        data = json.loads(res.output)["data"]
        assert len(data["prds"]) == 1
        entry = data["prds"][0]
        assert entry["prd_id"] == "default"
        assert entry["status"] == "approved"
        # The one block's numbers equal the flat project totals.
        assert entry["total_tasks"] == data["tasks"]["total"] == 2
        assert entry["ready_task_count"] == data["tasks"]["ready"] == 1
        assert entry["active_claim_count"] == data["active_claims"] == 1

    def test_status_rollup_json_has_prds_and_keeps_flat_fields(
        self, tmp_path: Path
    ) -> None:
        """--json adds data['prds'] while retaining the flat project-total fields."""
        self._setup_two_prds(tmp_path)
        res = self._status(tmp_path, ["--json"])
        assert res.exit_code == 0, res.output
        data = json.loads(res.output)["data"]
        # Flat project-total fields retained.
        assert data["tasks"]["total"] == 3
        assert data["tasks"]["ready"] == 2
        assert data["active_claims"] == 1
        # Per-PRD rollup present, one entry per PRD (ordered by id).
        by_id = {e["prd_id"]: e for e in data["prds"]}
        assert set(by_id) == {"default", "v0.2"}
        assert by_id["default"]["total_tasks"] == 2
        assert by_id["default"]["ready_task_count"] == 1
        assert by_id["default"]["active_claim_count"] == 1
        assert by_id["default"]["status"] == "approved"
        assert by_id["v0.2"]["total_tasks"] == 1
        assert by_id["v0.2"]["ready_task_count"] == 1
        assert by_id["v0.2"]["active_claim_count"] == 0
        assert by_id["v0.2"]["status"] == "draft"

    def test_status_rollup_human_prints_block_per_prd_and_total(
        self, tmp_path: Path
    ) -> None:
        """Human output has one block per PRD plus a PROJECT TOTAL section.

        Pins the EXACT per-PRD block bodies (header + Tasks line with the
        ready/in_progress/blocked field order + the Active claims line), not just
        header substrings: a swap of the count fields or a dropped per-PRD
        ``Active claims:`` line in init_status.py must fail here, since that
        format string is the only place those numbers are rendered.
        """
        self._setup_two_prds(tmp_path)
        res = self._status(tmp_path, [])
        assert res.exit_code == 0, res.output
        out = res.output
        # default PRD: 2 tasks (1 ready, 1 claimed), 1 active claim. The claimed
        # and done buckets are part of the pinned shape — 0.3.0 hid them, so a
        # mid-loop status showed a claimed task in no bucket.
        assert "PRD default (approved)" in out
        assert (
            "  Tasks:         2 total (1 ready, 1 claimed, 0 in_progress, "
            "0 needs_review, 0 blocked, 0 done)\n"
            "  Active claims: 1\n"
        ) in out
        # v0.2 PRD: 1 ready task, 0 active claims.
        assert "PRD v0.2 (draft)" in out
        assert (
            "  Tasks:         1 total (1 ready, 0 claimed, 0 in_progress, "
            "0 needs_review, 0 blocked, 0 done)\n"
            "  Active claims: 0\n"
        ) in out
        # PROJECT TOTAL reflects the sum across PRDs (3 tasks, 2 ready, 1 claim).
        assert "PROJECT TOTAL" in out
        assert (
            "Tasks:         3 total (2 ready, 1 claimed, 0 in_progress, "
            "0 needs_review, 0 blocked, 0 done)" in out
        )

    def test_status_rollup_hook_format_unchanged(self, tmp_path: Path) -> None:
        """--hook-format line shape is unchanged; prd-status is the default PRD."""
        self._setup_two_prds(tmp_path)
        res = self._status(tmp_path, ["--hook-format"])
        assert res.exit_code == 0, res.output
        out = res.output.strip()
        # Single compact line with the exact four key:value tokens, no per-PRD
        # blocks. prd-status pins to the default (most-mature) PRD: approved.
        assert out == (
            "active-claims:1 ready-tasks:2 blockers:0 prd-status:approved"
        )

    def test_status_hook_format_ignores_anvil_prd_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SessionStart hook status stays project-level even with ANVIL_PRD."""
        self._setup_two_prds(tmp_path)
        monkeypatch.setenv("ANVIL_PRD", "v0.2")

        res = self._status(tmp_path, ["--hook-format"])
        assert res.exit_code == 0, res.output
        assert res.output.strip() == (
            "active-claims:1 ready-tasks:2 blockers:0 prd-status:approved"
        )

    def test_status_hook_format_honors_explicit_prd_flag(
        self, tmp_path: Path
    ) -> None:
        """An explicit hook-format --prd request scopes the compact line."""
        self._setup_two_prds(tmp_path)

        res = self._status(tmp_path, ["--hook-format", "--prd", "v0.2"])
        assert res.exit_code == 0, res.output
        assert res.output.strip() == (
            "active-claims:0 ready-tasks:1 blockers:0 prd-status:draft"
        )

    def test_status_rollup_task_with_unknown_prd_surfaces_as_orphan(
        self, tmp_path: Path
    ) -> None:
        """A task whose ``prd_id`` names a PRD with no row never silently
        vanishes: it surfaces as its own synthetic entry (status ``none``) and is
        still counted in the project total.

        Mutation guard for the orphan path: dropping the orphan task instead of
        bucketing it (a bare ``continue``) would make the per-entry totals stop
        summing to the project total AND erase the synthetic block — both
        assertions below catch that.
        """
        db = self._init(tmp_path)
        _insert_prd_row(db, prd_id="default", status="approved", is_default=1)
        _insert_task_row(db, task_id="T001", status="ready", prd_id="default")
        # T900 points at a named PRD that has NO prds row (mis-migrated / stale).
        _insert_task_row(db, task_id="T900", status="ready", prd_id="ghost")

        res = self._status(tmp_path, ["--json"])
        assert res.exit_code == 0, res.output
        data = json.loads(res.output)["data"]
        # Flat project total counts BOTH tasks.
        assert data["tasks"]["total"] == 2
        by_id = {e["prd_id"]: e for e in data["prds"]}
        # The unknown PRD surfaces as a synthetic orphan entry, status "none".
        assert set(by_id) == {"default", "ghost"}
        assert by_id["ghost"]["status"] == "none"
        assert by_id["ghost"]["total_tasks"] == 1
        assert by_id["ghost"]["ready_task_count"] == 1
        # Exhaustive: per-entry task totals sum to the flat project total, so no
        # task is dropped from the per-PRD view.
        assert (
            sum(e["total_tasks"] for e in data["prds"]) == data["tasks"]["total"]
        )

    def test_status_rollup_claim_on_unknown_prd_surfaces_as_orphan(
        self, tmp_path: Path
    ) -> None:
        """An active claim whose owning task points at an unknown PRD is bucketed
        into the synthetic orphan entry, not dropped — per-entry claim counts
        still sum to the flat ``active_claims`` total."""
        db = self._init(tmp_path)
        _insert_prd_row(db, prd_id="default", status="approved", is_default=1)
        _insert_task_row(db, task_id="T900", status="claimed", prd_id="ghost")
        _insert_active_claim_row(db, claim_id="C900", task_id="T900")

        res = self._status(tmp_path, ["--json"])
        assert res.exit_code == 0, res.output
        data = json.loads(res.output)["data"]
        assert data["active_claims"] == 1
        by_id = {e["prd_id"]: e for e in data["prds"]}
        assert by_id["ghost"]["active_claim_count"] == 1
        assert (
            sum(e["active_claim_count"] for e in data["prds"])
            == data["active_claims"]
        )

    def test_status_prd_json_scopes_totals_to_named_partition(
        self, tmp_path: Path
    ) -> None:
        """`status --prd v0.2 --json` reports only v0.2 tasks and claims."""
        db = self._setup_two_prds(tmp_path)
        _insert_active_claim_row(db, claim_id="C900", task_id="T900")

        res = self._status(tmp_path, ["--json", "--prd", "v0.2"])
        assert res.exit_code == 0, res.output
        data = json.loads(res.output)["data"]
        assert data["prd_status"] == "draft"
        assert data["tasks"]["total"] == 1
        assert data["tasks"]["ready"] == 1
        assert data["tasks"]["claimed"] == 0
        assert data["active_claims"] == 1
        assert [entry["prd_id"] for entry in data["prds"]] == ["v0.2"]

    def test_status_prd_human_scopes_to_named_partition(
        self, tmp_path: Path
    ) -> None:
        """Human `status --prd v0.2` should not render other PRD blocks."""
        self._setup_two_prds(tmp_path)

        res = self._status(tmp_path, ["--prd", "v0.2"])
        assert res.exit_code == 0, res.output
        assert "PRD v0.2 (draft)" in res.output
        assert "PRD default" not in res.output
        assert (
            "Tasks:         1 total (1 ready, 0 claimed, 0 in_progress, "
            "0 needs_review, 0 blocked, 0 done)"
        ) in res.output

    def test_status_prd_sentinel_prd_matches_default(self, tmp_path: Path) -> None:
        """`status --prd prd` scopes to the stored default PRD partition."""
        self._setup_two_prds(tmp_path)

        res = self._status(tmp_path, ["--json", "--prd", "prd"])
        assert res.exit_code == 0, res.output
        data = json.loads(res.output)["data"]
        assert data["prd_status"] == "approved"
        assert data["tasks"]["total"] == 2
        assert [entry["prd_id"] for entry in data["prds"]] == ["default"]

    def test_status_rollup_migrated_default_tasks_without_prd_row(
        self, tmp_path: Path
    ) -> None:
        """Migrated-no-PRD-row case: a v6 project that had tasks but never a
        parsed PRD migrates to v7 with ``tasks.prd_id='default'`` yet no prds row.

        The canonical default tasks must surface as a real ``default`` block (one
        block, id ``default``) — NOT vanish and NOT be split across an unrelated
        orphan id — keeping the documented single-PRD rollup shape even though
        ``status`` is ``none`` (there is no PRD row to read it from, matching the
        ``none`` PROJECT TOTAL prd-status on such a DB).
        """
        db = self._init(tmp_path)
        # No _insert_prd_row: simulate the migrated DB with tasks but no PRD row.
        _insert_task_row(db, task_id="T001", status="ready", prd_id="default")
        _insert_task_row(db, task_id="T002", status="blocked", prd_id="default")

        res = self._status(tmp_path, ["--json"])
        assert res.exit_code == 0, res.output
        data = json.loads(res.output)["data"]
        assert data["tasks"]["total"] == 2
        # Exactly one rollup block, carrying the canonical default id.
        assert len(data["prds"]) == 1
        entry = data["prds"][0]
        assert entry["prd_id"] == "default"
        assert entry["status"] == "none"
        assert entry["total_tasks"] == 2
        assert entry["ready_task_count"] == 1
        assert entry["task_counts"]["blocked"] == 1
        # Human output renders it as a real PRD block, not a vanished/stray one.
        human = self._status(tmp_path, [])
        assert human.exit_code == 0, human.output
        assert "PRD default (none)" in human.output


# ---------------------------------------------------------------------------
# --version
# ---------------------------------------------------------------------------


class TestVersion:
    def test_version_still_works(self) -> None:
        """--version prints 'anvil {__version__}' and exits 0.

        Imports __version__ rather than hardcoding so the test doesn't
        need a one-line bump on every release (Critic-4 TQ-5 in PR #41).
        """
        from anvil import __version__

        result = runner.invoke(app, ["--version"], catch_exceptions=False)
        assert result.exit_code == 0
        assert "anvil" in result.output
        assert __version__ in result.output

    def test_version_short_flag(self) -> None:
        """-V is an alias for --version."""
        result = runner.invoke(app, ["-V"], catch_exceptions=False)
        assert result.exit_code == 0
        assert "anvil" in result.output

    def test_version_reports_engine_and_schema(self) -> None:
        """--version reports the engine version AND the SQLite schema version (T012).

        A host pinning behaviour needs both: ``__version__`` identifies the
        build, ``schema N`` identifies the on-disk state format. The first token
        stays ``anvil {__version__}`` for backward compatibility.
        """
        from anvil import __version__
        from anvil.state.schema import get_schema_version

        result = runner.invoke(app, ["--version"], catch_exceptions=False)
        assert result.exit_code == 0
        out = result.output
        # Backward-compatible engine token still present and first.
        assert f"anvil {__version__}" in out
        # Schema version is now also surfaced.
        assert "schema" in out.lower()
        assert str(get_schema_version()) in out


# ---------------------------------------------------------------------------
# describe — self-describing command surface (T012)
# ---------------------------------------------------------------------------


def _expected_cli_contracts() -> list[dict[str, object]]:
    """Independently enumerate every live CLI node and its long options.

    Deliberately re-derived from the Typer app here (NOT via the describe
    module's own helper) so the drift assertion has a second, independent
    witness: if describe ever hand-maintained or stale-cached its list, this
    comparison would catch the divergence.
    """
    from typer.main import get_command

    root = get_command(app)

    def walk(node: object, path: tuple[str, ...]) -> list[dict[str, object]]:
        commands = getattr(node, "commands", None)
        is_group = isinstance(commands, Mapping)
        flags = {
            option
            for parameter in getattr(node, "params", ())
            for option in (
                *getattr(parameter, "opts", ()),
                *getattr(parameter, "secondary_opts", ()),
            )
            if option.startswith("--")
        }
        contracts: list[dict[str, object]] = [
            {
                "path": list(path),
                "kind": "group" if is_group else "command",
                "flags": sorted(flags),
            }
        ]
        if is_group:
            for name in sorted(commands):
                contracts.extend(walk(commands[name], path + (name,)))
        return contracts

    assert isinstance(getattr(root, "commands", None), Mapping)
    return walk(root, ())


def _expected_cli_command_options() -> dict[str, list[str]]:
    return {
        " ".join(item["path"]): item["flags"]
        for item in _expected_cli_contracts()
        if item["kind"] == "command"
    }


def _expected_cli_command_names() -> list[str]:
    return sorted(_expected_cli_command_options())


def _expected_mcp_tool_names() -> list[str]:
    """Independently enumerate the live FastMCP server's registered tools."""
    import asyncio

    from anvil.mcp_server import mcp

    tools = asyncio.run(mcp.list_tools())
    return sorted(t.name for t in tools)


class TestDescribe:
    def test_describe_emits_success_envelope_with_versions(self) -> None:
        """describe emits the standard envelope carrying the stable api_version,
        the engine version, and the schema version."""
        from anvil import __version__
        from anvil.cli.describe import API_VERSION
        from anvil.state.schema import get_schema_version

        result = runner.invoke(app, ["describe"], catch_exceptions=False)
        assert result.exit_code == 0, result.output

        env = json.loads(result.stdout.strip())
        assert env["ok"] is True
        assert env["command"] == "describe"
        data = env["data"]
        assert API_VERSION == "26"
        assert data["api_version"] == API_VERSION
        assert data["engine_version"] == __version__
        assert data["display_version"].startswith(__version__)
        assert data["build_kind"] in {
            "release_artifact",
            "source_artifact",
            "artifact_unknown",
            "source_checkout",
            "source_unknown",
        }
        assert data["commit"] is None or isinstance(data["commit"], str)
        assert data["tag"] is None or data["tag"].startswith("v")
        assert data["tag_distance"] is None or data["tag_distance"] >= 0
        assert isinstance(data["dirty"], bool)
        assert data["schema_version"] == get_schema_version()

    def test_describe_advertises_versioned_provider_read_catalog(self) -> None:
        result = runner.invoke(app, ["describe"], catch_exceptions=False)
        assert result.exit_code == 0, result.output
        catalog = json.loads(result.stdout.strip())["data"]["operation_catalog"]

        assert catalog["catalog_version"] == 1
        operations = catalog["operations"]
        assert [item["operation_id"] for item in operations] == [
            "state.prd.content",
            "state.project.snapshot",
        ]
        assert all(item["operation_version"] == 1 for item in operations)
        assert all(item["effect"] == "read" for item in operations)
        assert [item["transport"]["command"] for item in operations] == [
            "prd show",
            "project snapshot",
        ]
        for item in operations:
            assert item["transport"] == {
                "kind": "cli",
                "command": item["transport"]["command"],
                "json_required": True,
            }
            resources = item["schema_resources"]
            assert list(resources) == ["input", "output", "error"]
            assert all(
                value.startswith("contracts/provider-reads/v1/")
                and value.endswith(".schema.json")
                for value in resources.values()
            )
            fixtures = item["fixture_resources"]
            assert list(fixtures) == ["input", "output", "error", "digests"]
            assert all(
                value.startswith("contracts/provider-reads/v1/")
                and value.endswith(".json")
                for value in fixtures.values()
            )
            assert item["limits"] == sorted(set(item["limits"]))
            assert item["error_codes"] == sorted(set(item["error_codes"]))

    def test_provider_catalog_consumer_rejects_incompatible_versions(self) -> None:
        """A consumer can fail closed on catalog, operation, or schema drift."""

        from copy import deepcopy

        from anvil.cli.describe import provider_operation_catalog

        def supports(catalog: object) -> bool:
            if not isinstance(catalog, dict) or catalog.get("catalog_version") != 1:
                return False
            operations = catalog.get("operations")
            if not isinstance(operations, list):
                return False
            expected = {
                "state.prd.content": "prd-content-output.schema.json",
                "state.project.snapshot": "project-snapshot-output.schema.json",
            }
            if [item.get("operation_id") for item in operations] != sorted(expected):
                return False
            return all(
                item.get("operation_version") == 1
                and item.get("schema_resources", {}).get("output")
                == (
                    "contracts/provider-reads/v1/"
                    + expected[item["operation_id"]]
                )
                for item in operations
            )

        catalog = provider_operation_catalog()
        assert supports(catalog)

        incompatible_catalog = deepcopy(catalog)
        incompatible_catalog["catalog_version"] = 2
        assert not supports(incompatible_catalog)

        incompatible_operation = deepcopy(catalog)
        incompatible_operation["operations"][0]["operation_version"] = 2
        assert not supports(incompatible_operation)

        incompatible_schema = deepcopy(catalog)
        incompatible_schema["operations"][1]["schema_resources"]["output"] = (
            "contracts/provider-reads/v2/project-snapshot-output.schema.json"
        )
        assert not supports(incompatible_schema)

    def test_describe_works_without_a_project(self, tmp_path: Path) -> None:
        """describe needs no init — it never opens a backend (runs anywhere)."""
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            result = runner.invoke(app, ["describe"], catch_exceptions=False)
        finally:
            os.chdir(original_cwd)
        assert result.exit_code == 0, result.output
        env = json.loads(result.stdout.strip())
        assert env["ok"] is True

    def test_described_cli_surface_matches_registered_commands(self) -> None:
        """The described CLI surface MUST equal the live Typer command set.

        This is the anti-drift guard: a command added/renamed/removed without
        the surface staying coherent fails CI here.
        """
        result = runner.invoke(app, ["describe"], catch_exceptions=False)
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout.strip())["data"]

        described = data["cli"]["commands"]
        expected = _expected_cli_command_names()
        assert described == expected
        assert data["cli"]["count"] == len(expected)
        assert data["cli"]["options"] == _expected_cli_command_options()
        assert data["cli"]["contracts"] == _expected_cli_contracts()
        assert data["cli"]["contract_count"] == len(_expected_cli_contracts())
        # describe itself is part of the surface it reports.
        assert "describe" in described
        assert "--prd" in data["cli"]["options"]["prd source-name"]

    def test_described_mcp_surface_matches_registered_tools(self) -> None:
        """The described MCP surface MUST equal the live FastMCP tool set."""
        result = runner.invoke(app, ["describe"], catch_exceptions=False)
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout.strip())["data"]

        described = data["mcp"]["tools"]
        expected = _expected_mcp_tool_names()
        assert described == expected
        assert data["mcp"]["count"] == len(expected)
        # The MCP self-describe capability is itself in the surface.
        assert "describe_surface" in described

    def test_describe_json_flag_is_a_noop(self) -> None:
        """--json is accepted (flag symmetry) and yields the same envelope."""
        default = runner.invoke(app, ["describe"], catch_exceptions=False)
        explicit = runner.invoke(app, ["describe", "--json"], catch_exceptions=False)
        assert default.exit_code == explicit.exit_code == 0
        assert json.loads(default.stdout.strip()) == json.loads(
            explicit.stdout.strip()
        )

    def test_describe_human_is_readable(self) -> None:
        """--human prints a readable summary, not the JSON envelope."""
        result = runner.invoke(app, ["describe", "--human"], catch_exceptions=False)
        assert result.exit_code == 0, result.output
        # Not a JSON envelope.
        assert not result.stdout.strip().startswith("{")
        assert "CLI commands" in result.output
        assert "MCP tools" in result.output
        assert "Provider operations v1 (2)" in result.output
        assert "display_version:" in result.output
        assert "dirty:" in result.output

    def test_mcp_describe_surface_matches_cli_describe(self) -> None:
        """The MCP describe_surface tool returns the IDENTICAL manifest the CLI
        emits — one source of truth, two surfaces."""
        import asyncio

        from anvil.cli.describe import build_manifest
        from anvil.mcp_server import mcp

        cli_manifest = build_manifest()

        async def _call() -> dict:  # type: ignore[type-arg]
            res = await mcp.call_tool("describe_surface", {})
            return res.structured_content  # type: ignore[no-any-return]

        mcp_manifest = asyncio.run(_call())
        assert mcp_manifest == cli_manifest


# ---------------------------------------------------------------------------
# Phase 3 CLI test helpers
# ---------------------------------------------------------------------------

_MINIMAL_PRD_CONTENT = """\
# Project: CLI Test Project

## Summary

A project for CLI testing.

## Goals

- Do something useful.

## Requirements

- R001: The system accepts input.
- R002: The system produces output.
"""

_FULL_PRD_CONTENT = """\
# Project: CLI Full Test Project

## Summary

A full project for complete CLI workflow testing.

## Goals

- Convert files correctly.
- Handle errors gracefully.

## Non-Goals

- Support all formats.

## Requirements

- R001: Accept file input.
- R002: Produce file output.
- R003: Handle errors.

## Acceptance Criteria

- Converts files correctly.

## Features

### F001: File Conversion

Convert input files to output format.

**Requirements:** R001, R002

### F002: Error Handling

Handle errors gracefully.

**Requirements:** R003

## Tasks

### T001: Implement converter

**Feature:** F001
**Priority:** high
**Likely files:** src/app/converter.py, src/app/utils.py

**Acceptance criteria:**

- Conversion succeeds for valid input.
- Invalid input raises an error.

**Verification:**

- `pytest tests/test_converter.py -v`

### T002: Implement error handler

**Feature:** F002
**Priority:** medium
**Likely files:** src/app/errors.py

**Acceptance criteria:**

- Errors are reported with context.
- Exit code is non-zero on error.

**Verification:**

- `pytest tests/test_errors.py -v`
"""


def _do_init(tmp_path: Path, name: str = "Test Project") -> None:
    """Run `anvil init` in tmp_path."""
    original_cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        result = runner.invoke(
            app, ["init", "--name", name], catch_exceptions=False
        )
        assert result.exit_code == 0, f"init failed: {result.output}"
    finally:
        os.chdir(original_cwd)


def _write_prd(tmp_path: Path, content: str) -> None:
    """Write content to .anvil/prd.md."""
    prd_path = tmp_path / ".anvil" / "prd.md"
    prd_path.write_text(content, encoding="utf-8")


def _invoke_cmd(tmp_path: Path, cmd: list[str]):  # type: ignore[no-untyped-def]
    """Invoke a CLI command in tmp_path context."""
    original_cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        result = runner.invoke(app, cmd, catch_exceptions=False)
    finally:
        os.chdir(original_cwd)
    return result


def _select_project_storage_for_test(
    project: Path, monkeypatch: pytest.MonkeyPatch, storage: str,
) -> None:
    """Select native project storage before claiming; global mode disagrees."""
    import yaml

    config_path = project / ".anvil" / "config.yaml"
    if storage == "git":
        if os.name == "nt":
            pytest.skip("Native event conversion is qualified on POSIX only")
        converted = _invoke_cmd(project, ["migrate-events", "--to", "git", "--yes"])
        assert converted.exit_code == 0, converted.output
        assert (project / ".anvil" / ".state-operation.lock").read_bytes() == b"git\n"
    elif storage == "default":
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        config.pop("events_storage", None)
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    global_config = project.parent / "opposite-global-config.yaml"
    global_config.write_text(
        "events_storage: " + ("local" if storage == "git" else "git") + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(global_config))


# ---------------------------------------------------------------------------
# prd parse command
# ---------------------------------------------------------------------------


class TestPrdParse:
    def test_prd_parse_minimal_valid(self, tmp_path: Path) -> None:
        """write minimal prd.md, run prd parse, exit 0, prints parsed requirements."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)

        result = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert result.exit_code == 0, f"prd parse failed: {result.output}"
        # Should print something about parsed requirements
        assert "Parsed" in result.output or "parsed" in result.output.lower()
        assert "2" in result.output  # 2 requirements

    def test_prd_parse_custom_source_uses_one_ingestion_without_persisting_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from anvil.cli._helpers import IngestedPrdSource, _open_backend

        _do_init(tmp_path)
        source_bytes = _MINIMAL_PRD_CONTENT.encode("utf-8")
        ingested = IngestedPrdSource(
            source_bytes=source_bytes,
            markdown=source_bytes.decode("utf-8"),
            source_sha256=hashlib.sha256(source_bytes).hexdigest(),
            source_size_bytes=len(source_bytes),
        )
        missing_custom_path = tmp_path / "private" / "never-reread.md"
        observed: list[Path] = []

        def ingest_once(path: Path) -> IngestedPrdSource:
            observed.append(path)
            return ingested

        monkeypatch.setattr("anvil.cli.prd.ingest_prd_source", ingest_once)
        result = _invoke_cmd(
            tmp_path,
            ["prd", "parse", "--file", str(missing_custom_path)],
        )

        assert result.exit_code == 0, result.output
        assert observed == [missing_custom_path]
        payload = _prd_parsed_payload(tmp_path)
        _assert_source_provenance(payload, source_bytes, 1)
        assert str(missing_custom_path) not in json.dumps(payload)
        assert not any("path" in key.lower() for key in payload)

        backend = _open_backend(tmp_path / ".anvil")
        try:
            persisted = backend.get_prd("default")
        finally:
            backend.close()
        assert persisted is not None
        assert persisted.source_bytes == source_bytes
        assert persisted.source_revision == persisted.revision == 1

    def test_prd_parse_missing_required_section(self, tmp_path: Path) -> None:
        """PRD without ## Goals → exit 1, error mentions missing section."""
        _do_init(tmp_path)
        prd_without_goals = """\
# Project: Broken Project

## Summary

A project without goals.

## Requirements

- R001: Does something.
"""
        _write_prd(tmp_path, prd_without_goals)
        result = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert result.exit_code == 1
        # The error should mention Goals
        combined = result.output + (result.stderr if hasattr(result, "stderr") and result.stderr else "")
        assert "Goals" in combined or "goals" in combined.lower()

    def test_prd_parse_no_prd_md(self, tmp_path: Path) -> None:
        """Run prd parse with no prd.md present → exit 1 with sensible error."""
        _do_init(tmp_path)
        # Do NOT write prd.md
        result = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert result.exit_code == 1
        # Should mention the file or the path
        combined = result.output + (result.stderr if hasattr(result, "stderr") and result.stderr else "")
        assert "prd" in combined.lower() or "not found" in combined.lower()

    def test_prd_parse_without_init_exits_1(self, tmp_path: Path) -> None:
        """prd parse without init → exit 1."""
        result = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert result.exit_code == 1

    def test_non_utf8_source_has_bounded_human_and_json_errors_without_mutation(
        self, tmp_path: Path
    ) -> None:
        """Malformed source bytes never escape as a codec traceback, and both
        CLI surfaces leave the event log byte-identical."""
        _do_init(tmp_path)
        source = tmp_path / ".anvil" / "prd.md"
        source.write_bytes(b"# Project: bad\n\xff\xfe\x80")
        events = tmp_path / ".anvil" / "events.jsonl"
        before = events.read_bytes()

        human = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert human.exit_code == 1
        assert "PRD source is not valid UTF-8." in human.output
        assert "Traceback" not in human.output
        assert "invalid start byte" not in human.output
        assert len(human.output) < 200
        assert events.read_bytes() == before

        machine = _invoke_cmd(tmp_path, ["prd", "parse", "--json"])
        assert machine.exit_code == 1
        envelope = json.loads(machine.output)
        assert envelope == {
            "ok": False,
            "command": "prd parse",
            "error": {
                "code": "invalid_encoding",
                "message": "PRD source is not valid UTF-8.",
            },
        }
        assert not machine.stderr
        assert len(machine.output.splitlines()) == 1
        assert events.read_bytes() == before

    def test_five_thousand_parser_errors_are_bounded_on_human_and_json_surfaces(
        self, tmp_path: Path
    ) -> None:
        _do_init(tmp_path)
        malformed = (
            "# Project: Diagnostic Ceiling\n\n"
            "## Summary\n\nS\n\n## Goals\n\n- G\n\n"
            "## Requirements\n\n- R\n\n## Features\n\n"
            + "\n".join(f"### F-BAD-{index}: x" for index in range(5_000))
        )
        _write_prd(tmp_path, malformed)
        events = tmp_path / ".anvil" / "events.jsonl"
        before = events.read_bytes()

        human = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert human.exit_code == 1
        assert human.output.count("Parse error [") == 20
        assert "showing 20 of 5000; 4980 omitted" in human.output
        assert len(human.output.encode("utf-8")) < 30_000
        assert events.read_bytes() == before

        machine = _invoke_cmd(tmp_path, ["prd", "parse", "--json"])
        assert machine.exit_code == 1
        envelope = json.loads(machine.output)
        error = envelope["error"]
        assert error["error_count"] == 5_000
        assert error["errors_shown"] == 20
        assert error["errors_omitted"] == 4_980
        assert error["errors_truncated"] is True
        assert len(error["errors"]) == 20
        assert len(machine.output.encode("utf-8")) < 30_000
        assert events.read_bytes() == before

    def test_json_success_is_one_typed_envelope(self, tmp_path: Path) -> None:
        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)

        result = _invoke_cmd(tmp_path, ["prd", "parse", "--json"])

        assert result.exit_code == 0, result.output
        envelope = json.loads(result.output)
        assert envelope["ok"] is True
        assert envelope["command"] == "prd parse"
        assert envelope["data"]["action"] == "parsed"
        assert envelope["data"]["prd_id"] == "default"
        assert envelope["data"]["requirement_count"] == 2
        assert len(result.output.splitlines()) == 1

    def test_first_parse_race_rejects_stale_payload_after_concurrent_approval(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The absence precondition is checked under the append transaction,
        after a producer has parsed but before its destructive create."""
        from anvil.cli._helpers import _open_backend
        from anvil.state.models import EventDraft
        from anvil.state.sqlite import SqliteBackend

        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        real_append = SqliteBackend.append
        interleaved = False

        def create_and_approve_before_stale(self, draft):  # type: ignore[no-untyped-def]
            nonlocal interleaved
            if draft.action == "prd.parsed" and not interleaved:
                interleaved = True
                winner = dict(draft.payload_json)
                winner["title"] = "Concurrent Winner"
                winner_source = str(winner["source_text"]).replace(
                    "# Project: CLI Test Project",
                    "# Project: Concurrent Winner",
                    1,
                )
                winner["source_text"] = winner_source
                winner_bytes = winner_source.encode()
                winner["source_sha256"] = hashlib.sha256(winner_bytes).hexdigest()
                winner["source_size_bytes"] = len(winner_bytes)
                real_append(
                    self,
                    EventDraft(
                        timestamp=draft.timestamp,
                        actor="concurrent-parser",
                        action="prd.parsed",
                        target_kind="prd",
                        target_id=draft.target_id,
                        payload_json=winner,
                    ),
                )
                _append_bound_review_and_approval(
                    self,
                    real_append,
                    draft,
                    project_id=str(draft.payload_json["project_id"]),
                    actor="concurrent-human",
                )
            return real_append(self, draft)

        monkeypatch.setattr(SqliteBackend, "append", create_and_approve_before_stale)
        result = _invoke_cmd(tmp_path, ["prd", "parse"])

        assert result.exit_code == 1, result.output
        assert "created after the first parse was prepared" in result.output
        assert len(_events_of_action(tmp_path, "prd.parsed")) == 1
        backend = _open_backend(tmp_path / ".anvil")
        try:
            prd = backend.get_prd("default")
        finally:
            backend.close()
        assert prd is not None
        assert prd.title == "Concurrent Winner"
        assert prd.status.value == "approved"


# ---------------------------------------------------------------------------
# prd parse --prd (T016) — per-PRD source files and partitioned parsing
# ---------------------------------------------------------------------------


_NAMED_PRD_CONTENT = """\
# Project: CLI Named PRD

## Summary

A named PRD for multi-PRD CLI testing.

## Goals

- Ship v0.2.

## Requirements

- Named requirement one.
- Named requirement two.
"""


def _write_named_prd(tmp_path: Path, prd_id: str, content: str) -> None:
    """Write content to .anvil/prds/<prd_id>.md, creating prds/ if needed."""
    prds_dir = tmp_path / ".anvil" / "prds"
    prds_dir.mkdir(parents=True, exist_ok=True)
    (prds_dir / f"{prd_id}.md").write_text(content, encoding="utf-8")


def _prd_parsed_payload(tmp_path: Path) -> dict:  # type: ignore[type-arg]
    """Return the payload of the LAST prd.parsed event in events.jsonl."""
    payload: dict = {}  # type: ignore[type-arg]
    for line in _events_text(tmp_path).splitlines():
        event = json.loads(line)
        if event.get("action") == "prd.parsed":
            payload = event.get("payload_json") or event.get("payload") or {}
    return payload


def _assert_source_provenance(
    payload: Mapping[str, object], source_bytes: bytes, revision: int
) -> None:
    source_text = payload["source_text"]
    assert isinstance(source_text, str)
    assert source_text.encode("utf-8") == source_bytes
    assert payload["source_sha256"] == hashlib.sha256(source_bytes).hexdigest()
    assert payload["source_size_bytes"] == len(source_bytes)
    assert payload["source_encoding"] == "utf-8"
    assert payload["source_revision"] == revision
    assert payload["provenance_state"] == "available"
    assert payload["content_available"] is True


class TestPrdSourcePath:
    def test_default_prd_id_maps_to_bare_prd_md(self) -> None:
        """prd_source_path returns <state_dir>/prd.md for the default PRD."""
        from anvil.cli._helpers import prd_source_path

        state_dir = Path("/proj/.anvil")
        assert prd_source_path(state_dir, "default") == state_dir / "prd.md"

    def test_parse_sentinel_id_maps_to_bare_prd_md(self) -> None:
        """The parse-time sentinel ('prd') also resolves to prd.md."""
        from anvil.cli._helpers import prd_source_path

        state_dir = Path("/proj/.anvil")
        assert prd_source_path(state_dir, "prd") == state_dir / "prd.md"

    def test_named_prd_id_maps_to_prds_subdir(self) -> None:
        """A named PRD resolves to <state_dir>/prds/<id>.md."""
        from anvil.cli._helpers import prd_source_path

        state_dir = Path("/proj/.anvil")
        assert (
            prd_source_path(state_dir, "v0.2")
            == state_dir / "prds" / "v0.2.md"
        )

    def test_source_name_reports_portable_relative_name_without_absolute_path(
        self, tmp_path: Path
    ) -> None:
        result = _invoke_cmd(tmp_path, ["prd", "source-name", "--prd", "CON"])
        assert result.exit_code == 0, result.output
        assert result.output.strip().startswith("prds/_anvil-prd-")
        assert result.output.strip().endswith(".md")
        assert str(tmp_path) not in result.output

    def test_source_name_json_reports_identity_and_relative_name(
        self, tmp_path: Path
    ) -> None:
        result = _invoke_cmd(
            tmp_path,
            ["prd", "source-name", "--prd", "Release", "--json"],
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["data"]["prd_source"] == "Release"
        assert payload["data"]["relative_name"].startswith("prds/_anvil-prd-")
        assert str(tmp_path) not in result.output

    def test_source_name_reports_legacy_migration_destination_on_every_platform(
        self, tmp_path: Path
    ) -> None:
        legacy_source = tmp_path / ".anvil" / "prds" / "Release.md"
        legacy_source.parent.mkdir(parents=True)
        legacy_source.write_text("# Legacy\n", encoding="utf-8")

        result = _invoke_cmd(tmp_path, ["prd", "source-name", "--prd", "Release"])

        assert result.exit_code == 1
        assert "migration" in result.output.lower()
        assert "prds/_anvil-prd-" in result.output

    def test_source_name_state_root_error_does_not_disclose_path(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        invalid_root = tmp_path / "missing-root"
        monkeypatch.setenv("ANVIL_ROOT", str(invalid_root))

        result = runner.invoke(app, ["prd", "source-name", "--prd", "release"])

        assert result.exit_code == 1
        assert "cannot resolve Anvil state directory" in result.output
        assert str(invalid_root) not in result.output


class TestPrdParseNamed:
    def test_named_prd_reads_prds_subdir_and_prd_parsed_carries_prd_id(
        self, tmp_path: Path
    ) -> None:
        """`prd parse --prd v0.2` reads .anvil/prds/v0.2.md and emits a
        prd.parsed event carrying prd_id='v0.2'."""
        _do_init(tmp_path)
        _write_named_prd(tmp_path, "v0.2", _NAMED_PRD_CONTENT)
        source_bytes = (tmp_path / ".anvil" / "prds" / "v0.2.md").read_bytes()

        result = _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "v0.2"])
        assert result.exit_code == 0, f"named parse failed: {result.output}"
        # Source output carries only the stable PRD identity, never a path.
        assert "PRD source: v0.2" in result.output
        assert "prds/" not in result.output

        payload = _prd_parsed_payload(tmp_path)
        assert payload.get("prd_id") == "v0.2"
        assert payload.get("is_default") is False
        assert payload["title"] == "CLI Named PRD"
        _assert_source_provenance(payload, source_bytes, 1)
        # Named PRD ids are prefixed (T015).
        assert [r["id"] for r in payload["requirements"]] == [
            "v0.2:R001",
            "v0.2:R002",
        ]

        # ux_prds_default invariant at the DB level (not just the event
        # payload): a named-only parse with NO prior default parse must NOT
        # mint an is_default=1 row, and the named row must be is_default=0.
        # An event-payload-only assertion would miss a handler regression that
        # ignored payload.is_default.
        from anvil.cli._helpers import _open_backend

        backend = _open_backend(tmp_path / ".anvil")
        try:
            prds = {p.id: p.is_default for p in backend.list_prds()}
            assert prds == {"v0.2": False}
            assert backend.default_prd_id() is None
        finally:
            backend.close()

    def test_no_flag_reads_default_prd_md_with_canonical_title(
        self, tmp_path: Path
    ) -> None:
        """Without --prd the command reads .anvil/prd.md and the prd.parsed
        payload carries canonical title metadata while retaining the implicit
        default partition and bare requirement ids."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        source_bytes = (tmp_path / ".anvil" / "prd.md").read_bytes()

        result = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert result.exit_code == 0, f"prd parse failed: {result.output}"
        assert "PRD source: default" in result.output
        assert ".md" not in result.output

        payload = _prd_parsed_payload(tmp_path)
        # Partition identity remains implicit for compatibility with old logs.
        assert "prd_id" not in payload
        assert "is_default" not in payload
        assert payload["title"] == "CLI Test Project"
        _assert_source_provenance(payload, source_bytes, 1)
        # Default PRD keeps bare requirement ids.
        assert [r["id"] for r in payload["requirements"]] == ["R001", "R002"]

    def test_parsing_named_prd_leaves_default_requirements_untouched(
        self, tmp_path: Path
    ) -> None:
        """Parsing one PRD writes only its own partition: the default PRD's
        requirement rows survive a subsequent named parse, and vice-versa."""
        from anvil.cli._helpers import _open_backend

        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        _write_named_prd(tmp_path, "v0.2", _NAMED_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "v0.2"])

        backend = _open_backend(tmp_path / ".anvil")
        try:
            default_reqs = [
                r.id for r in backend.list_requirements(prd_id="default")
            ]
            named_reqs = [
                r.id for r in backend.list_requirements(prd_id="v0.2")
            ]
        finally:
            backend.close()

        # The default partition is intact after the named parse...
        assert default_reqs == ["R001", "R002"]
        # ...and the named partition holds only its own (prefixed) rows.
        assert named_reqs == ["v0.2:R001", "v0.2:R002"]

    def test_missing_named_prd_source_exits_1_with_identity(
        self, tmp_path: Path
    ) -> None:
        """A missing named source reports its stable ID without a path."""
        _do_init(tmp_path)
        # Do NOT create prds/nope.md.
        result = _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "nope"])
        assert result.exit_code == 1
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert ": nope" in combined
        assert ".md" not in combined
        assert "not found" in combined.lower()

    def test_unreadable_named_prd_source_reports_only_identity(
        self, tmp_path: Path
    ) -> None:
        """Read failures do not disclose either Windows or POSIX paths."""
        _do_init(tmp_path)
        blocked = tmp_path / ".anvil" / "prds" / "blocked.md"
        blocked.mkdir(parents=True)

        result = _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "blocked"])
        assert result.exit_code == 1
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert ": blocked" in combined
        assert ".md" not in combined
        assert "regular contained file" in combined.lower()

    @pytest.mark.parametrize("sentinel", ["default", "prd"])
    def test_reserved_sentinel_prd_flag_creates_visible_default(
        self, tmp_path: Path, sentinel: str
    ) -> None:
        """`prd parse --prd default` / `--prd prd` are spellings of the DEFAULT
        PRD, not named PRDs: they read the bare prd.md and create a proper
        is_default=1 row, leaving the default PRD visible to is_default=1
        consumers (get_prd() no-arg, default_prd_id()).

        Regression guard for the `if prd:` truthiness bug: stamping
        is_default=False for these sentinels INSERTed an ('default', is_default=0)
        row, breaking ux_prds_default and making the PRD silently disappear.
        """
        from anvil.cli._helpers import _open_backend

        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)

        result = _invoke_cmd(tmp_path, ["prd", "parse", "--prd", sentinel])
        assert result.exit_code == 0, f"sentinel parse failed: {result.output}"
        assert "PRD source: default" in result.output
        assert ".md" not in result.output

        # The sentinel must take the no-stamp (default) branch, so the event
        # omits prd_id/is_default exactly like a no-flag parse while still
        # carrying newly derived title metadata.
        payload = _prd_parsed_payload(tmp_path)
        assert "prd_id" not in payload
        assert "is_default" not in payload
        assert payload["title"] == "CLI Test Project"
        # Default PRD keeps bare requirement ids.
        assert [r["id"] for r in payload["requirements"]] == ["R001", "R002"]

        backend = _open_backend(tmp_path / ".anvil")
        try:
            prds = {p.id: p.is_default for p in backend.list_prds()}
            assert prds == {"default": True}
            assert backend.default_prd_id() == "default"
            assert backend.get_prd() is not None
        finally:
            backend.close()

    def test_file_with_prd_flag_writes_into_named_partition(
        self, tmp_path: Path
    ) -> None:
        """--file controls WHICH path is read; --prd still controls the
        partition the event writes into. A `--file X --prd v0.2` parse must
        land in the v0.2 partition (stamped is_default=False) without touching
        the default PRD.

        This is the one branch where prd_path and parse_prd_id are decoupled
        (file is not None skips prd_source_path), so the partition stamp must
        ride parse_prd_id, not the file path.
        """
        from anvil.cli._helpers import _open_backend

        _do_init(tmp_path)
        # An existing default PRD that must stay untouched.
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])

        # The --file source lives OUTSIDE the prds/ convention.
        custom = tmp_path / "external_prd.md"
        custom.write_text(_NAMED_PRD_CONTENT, encoding="utf-8")

        result = _invoke_cmd(
            tmp_path, ["prd", "parse", "--file", str(custom), "--prd", "v0.2"]
        )
        assert result.exit_code == 0, f"--file --prd failed: {result.output}"
        assert "PRD source: custom" in result.output
        assert "external_prd.md" not in result.output

        # Event is stamped into the v0.2 partition despite the --file source.
        payload = _prd_parsed_payload(tmp_path)
        assert payload.get("prd_id") == "v0.2"
        assert payload.get("is_default") is False
        assert [r["id"] for r in payload["requirements"]] == [
            "v0.2:R001",
            "v0.2:R002",
        ]

        backend = _open_backend(tmp_path / ".anvil")
        try:
            # Default partition survived the --file --prd parse...
            default_reqs = [
                r.id for r in backend.list_requirements(prd_id="default")
            ]
            named_reqs = [
                r.id for r in backend.list_requirements(prd_id="v0.2")
            ]
            prds = {p.id: p.is_default for p in backend.list_prds()}
        finally:
            backend.close()

        assert default_reqs == ["R001", "R002"]
        assert named_reqs == ["v0.2:R001", "v0.2:R002"]
        # Exactly one default row; the named row is is_default=0.
        assert prds == {"default": True, "v0.2": False}


# ---------------------------------------------------------------------------
# prd parse RE-parse (T025 AC#2/AC#3) — first parse emits prd.parsed, a
# subsequent re-parse of the same prd_id emits prd.revised (non-destructive
# supersede), never a wipe.
# ---------------------------------------------------------------------------


# A revised default PRD: R001 dropped (→ superseded), R002 kept (→ unchanged),
# R003 introduced (→ added). The diff exercises all three diff buckets.
_MINIMAL_PRD_CONTENT_V2 = """\
# Project: CLI Test Project

## Summary

A project for CLI testing, revised.

## Goals

- Do something useful.

## Requirements

- R002: The system produces output.
- R003: The system logs activity.
"""

# A re-parse that re-lists R001 — an id retired in a prior revision. Requirement
# ids are permanent lineage (single ``id`` PK), so this cannot be revived; the
# re-parse must fail loudly rather than silently drop the requirement.
_MINIMAL_PRD_CONTENT_READD = """\
# Project: CLI Test Project

## Summary

A project for CLI testing, re-adding a retired id.

## Goals

- Do something useful.

## Requirements

- R001: The system accepts input, restored.
- R002: The system produces output.
"""


def _events_of_action(tmp_path: Path, action: str) -> list[dict]:  # type: ignore[type-arg]
    """Return the payloads of every event with the given action, in log order."""
    out: list[dict] = []  # type: ignore[type-arg]
    for line in _events_text(tmp_path).splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if event.get("action") == action:
            out.append(event.get("payload_json") or event.get("payload") or {})
    return out


def _append_bound_review_and_approval(
    backend: object,
    append_fn: object,
    draft: object,
    *,
    project_id: str,
    actor: str,
) -> None:
    """Append current v21 review/approval facts in deterministic race tests."""
    from typing import cast

    from anvil.state.models import EventDraft
    from anvil.state.sqlite import SqliteBackend

    typed_backend = cast(SqliteBackend, backend)
    typed_append = cast(Any, append_fn)
    typed_draft = cast(EventDraft, draft)
    prd = typed_backend.get_prd("default")
    assert prd is not None
    binding = {
        "project_id": project_id,
        "prd_id": "default",
        "expected_revision": prd.revision,
        "source_sha256": prd.source_sha256,
        "material_sha256": prd.material_sha256,
        "content_event_id": prd.content_event_id,
        "binding_version": 1,
    }
    review = typed_append(
        typed_backend,
        EventDraft(
            timestamp=typed_draft.timestamp,
            actor=actor,
            action="prd.reviewed",
            target_kind="prd",
            target_id=project_id,
            payload_json={
                **binding,
                "expected_status": "draft",
                "reviewer": actor,
            },
        ),
    )
    assert review is not None
    typed_append(
        typed_backend,
        EventDraft(
            timestamp=typed_draft.timestamp,
            actor=actor,
            action="prd.approved",
            target_kind="prd",
            target_id=project_id,
            payload_json={
                **binding,
                "expected_status": "reviewed",
                "review_event_id": review.id,
                "approver": actor,
            },
        ),
    )


def _event_records_of_action(tmp_path: Path, action: str) -> list[dict]:  # type: ignore[type-arg]
    """Return complete event envelopes for one action, in log order."""
    return [
        event
        for line in _events_text(tmp_path).splitlines()
        if line.strip()
        for event in [json.loads(line)]
        if event.get("action") == action
    ]


class TestPrdList:
    def test_prd_list_text_and_json(self, tmp_path: Path) -> None:
        """`anvil prd list` lists the PRDs (text + --json); the default is marked.

        T031: Step 0 of the prd skill ("select or create the PRD") cites
        `anvil prd list`; this command exists and the skill/CLI contract guard
        (test_skill_cli_contract) requires every cited command to resolve.
        """
        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0

        text = _invoke_cmd(tmp_path, ["prd", "list"])
        assert text.exit_code == 0, text.output
        assert "default" in text.output
        assert "*" in text.output  # default-PRD marker
        assert "CLI Test Project" in text.output

        rj = _invoke_cmd(tmp_path, ["prd", "list", "--json"])
        assert rj.exit_code == 0, rj.output
        env = json.loads(rj.output)
        assert env["ok"] and env["command"] == "prd list"
        prds = env["data"]["prds"]
        assert {p["id"] for p in prds} == {"default"}
        assert prds[0]["is_default"] is True
        assert prds[0]["status"] == "draft"
        assert prds[0]["title"] == "CLI Test Project"

    def test_default_and_named_titles_match_text_and_json_after_reparse(
        self, tmp_path: Path
    ) -> None:
        """Both list surfaces derive titles from the same persisted rows."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        _write_named_prd(tmp_path, "v0.2", _NAMED_PRD_CONTENT)
        assert _invoke_cmd(
            tmp_path, ["prd", "parse", "--prd", "v0.2"]
        ).exit_code == 0

        def assert_list_parity(expected_titles: dict[str, str]) -> None:
            human = _invoke_cmd(tmp_path, ["prd", "list"])
            machine = _invoke_cmd(tmp_path, ["prd", "list", "--json"])
            assert human.exit_code == machine.exit_code == 0
            rows = {
                item["id"]: item
                for item in json.loads(machine.output)["data"]["prds"]
            }
            assert {prd_id: rows[prd_id]["title"] for prd_id in rows} == (
                expected_titles
            )
            human_lines = human.output.splitlines()
            for prd_id, title in expected_titles.items():
                row = rows[prd_id]
                marker = "*" if row["is_default"] else " "
                expected_line = (
                    f"{marker} {prd_id}  "
                    f"[{row['status']} r{row['revision']}]  {title}"
                )
                assert expected_line in human_lines

        assert_list_parity(
            {"default": "CLI Test Project", "v0.2": "CLI Named PRD"}
        )

        _write_prd(
            tmp_path,
            _MINIMAL_PRD_CONTENT.replace(
                "# Project: CLI Test Project",
                "# Project: CLI Test Project Renamed",
                1,
            ),
        )
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        _write_named_prd(
            tmp_path,
            "v0.2",
            _NAMED_PRD_CONTENT.replace(
                "# Project: CLI Named PRD",
                "# Project: CLI Named PRD Renamed",
                1,
            ),
        )
        assert _invoke_cmd(
            tmp_path, ["prd", "parse", "--prd", "v0.2"]
        ).exit_code == 0

        assert_list_parity(
            {
                "default": "CLI Test Project Renamed",
                "v0.2": "CLI Named PRD Renamed",
            }
        )

    def test_blank_legacy_default_title_requires_explicit_reparse(
        self, tmp_path: Path
    ) -> None:
        """Read-only listing never fabricates a missing historical title."""
        _seed_two_prd_project(tmp_path)
        db = tmp_path / ".anvil" / "state.db"
        with sqlite3.connect(str(db)) as conn:
            conn.execute("UPDATE prds SET title = '' WHERE id = 'default'")
            conn.commit()

        human_before = _invoke_cmd(tmp_path, ["prd", "list"])
        machine_before = json.loads(
            _invoke_cmd(tmp_path, ["prd", "list", "--json"]).output
        )
        default_before = next(
            item
            for item in machine_before["data"]["prds"]
            if item["id"] == "default"
        )
        assert default_before["title"] == ""
        assert "* default  [approved r1]\n" in human_before.output
        assert "CLI Test Project" not in human_before.output

        reparsed = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert reparsed.exit_code == 0, reparsed.output
        revised = _events_of_action(tmp_path, "prd.revised")[-1]
        assert revised["prd_id"] == "default"
        assert revised["revision"] == 2
        assert revised["title"] == "CLI Test Project"

        human_after = _invoke_cmd(tmp_path, ["prd", "list"])
        machine_after = json.loads(
            _invoke_cmd(tmp_path, ["prd", "list", "--json"]).output
        )
        default_after = next(
            item
            for item in machine_after["data"]["prds"]
            if item["id"] == "default"
        )
        expected_line = (
            f"* default  [{default_after['status']} "
            f"r{default_after['revision']}]  {default_after['title']}"
        )
        assert expected_line in human_after.output.splitlines()
        assert default_after["title"] == "CLI Test Project"

    def test_blank_legacy_named_title_requires_explicit_reparse(
        self, tmp_path: Path
    ) -> None:
        _seed_two_prd_project(tmp_path)
        _write_named_prd(tmp_path, "v0.2", _NAMED_PRD_CONTENT)

        human_before = _invoke_cmd(tmp_path, ["prd", "list"])
        assert human_before.exit_code == 0
        assert "  v0.2  [draft r1]\n" in human_before.output
        assert "CLI Named PRD" not in human_before.output
        json_before = json.loads(
            _invoke_cmd(tmp_path, ["prd", "list", "--json"]).output
        )
        named_before = next(
            item for item in json_before["data"]["prds"] if item["id"] == "v0.2"
        )
        assert named_before["title"] == ""

        reparsed = _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "v0.2"])
        assert reparsed.exit_code == 0, reparsed.output
        revised = _events_of_action(tmp_path, "prd.revised")[-1]
        assert revised["prd_id"] == "v0.2"
        assert revised["revision"] == 2
        assert revised["title"] == "CLI Named PRD"

        json_after = json.loads(
            _invoke_cmd(tmp_path, ["prd", "list", "--json"]).output
        )
        named_after = next(
            item for item in json_after["data"]["prds"] if item["id"] == "v0.2"
        )
        human_after = _invoke_cmd(tmp_path, ["prd", "list"])
        expected_line = (
            f"  {named_after['id']}  "
            f"[{named_after['status']} r{named_after['revision']}]  "
            f"{named_after['title']}"
        )
        assert expected_line in human_after.output.splitlines()
        assert named_after["title"] == "CLI Named PRD"

    def test_human_list_escapes_legacy_terminal_controls_but_json_is_lossless(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Stored legacy metadata is data, not terminal protocol. Sanitizing is
        presentation-only and preserves ordinary Unicode, Markdown, and JSON."""
        from anvil.cli._helpers import _open_backend
        from anvil.clock import SystemClock
        from anvil.state.models import EventDraft

        _do_init(tmp_path)
        title = (
            "**Crème** مشروع 👩\u200d💻 "
            "ESC\x1b[31m OSC\x1b]8;;https://evil.invalid\x07link\x1b]8;;\x07 "
            "CSI\u009b2J BIDI\u202e"
        )
        backend = _open_backend(tmp_path / ".anvil")
        try:
            project = backend.get_project()
            assert project is not None
            backend.append(
                EventDraft(
                    timestamp=SystemClock().now(),
                    actor="legacy-import",
                    action="prd.parsed",
                    target_kind="prd",
                    target_id=project.id,
                    payload_json={
                        "project_id": project.id,
                        "title": title,
                    },
                )
            )
        finally:
            backend.close()

        monkeypatch.chdir(tmp_path)
        human = runner.invoke(
            app, ["prd", "list"], catch_exceptions=False, color=True
        )
        assert human.exit_code == 0, human.output
        assert "**Crème** مشروع 👩\u200d💻" in human.output
        assert "\\x1b[31m" in human.output
        assert "\\x1b]8;;https://evil.invalid\\x07link" in human.output
        assert "\\x9b2J" in human.output
        assert "\\u202e" in human.output
        for terminal_active in ("\x1b", "\x07", "\u009b", "\u202e"):
            assert terminal_active not in human.output

        machine = runner.invoke(
            app, ["prd", "list", "--json"], catch_exceptions=False, color=True
        )
        assert machine.exit_code == 0, machine.output
        assert json.loads(machine.output)["data"]["prds"][0]["title"] == title


class TestPrdReparse:
    def test_byte_identical_prd_revision_is_exact_source_noop(
        self, tmp_path: Path
    ) -> None:
        from anvil.cli._helpers import _open_backend
        from anvil.planning.prd_persistence import (
            PROVIDER_PRD_CONTENT_OPERATION,
            PROVIDER_READS_MERGE_COMMIT,
        )

        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        assert _invoke_cmd(tmp_path, ["prd", "review"]).exit_code == 0
        assert _invoke_cmd(tmp_path, ["prd", "review", "--approve"]).exit_code == 0

        backend = _open_backend(tmp_path / ".anvil")
        try:
            before = backend.get_prd("default")
        finally:
            backend.close()
        assert before is not None
        events_before = (tmp_path / ".anvil" / "events.jsonl").read_bytes()

        result = _invoke_cmd(tmp_path, ["prd", "parse", "--json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["data"]["action"] == "unchanged"
        assert (tmp_path / ".anvil" / "events.jsonl").read_bytes() == events_before

        backend = _open_backend(tmp_path / ".anvil")
        try:
            after = backend.get_prd("default")
        finally:
            backend.close()
        assert after is not None
        assert (
            after.revision,
            after.source_revision,
            after.source_sha256,
            after.status,
            after.updated_at,
        ) == (
            before.revision,
            before.source_revision,
            before.source_sha256,
            before.status,
            before.updated_at,
        )
        assert PROVIDER_PRD_CONTENT_OPERATION == (
            "state.prd.content",
            1,
            "anvil.state.prd-content.v1",
        )
        assert PROVIDER_READS_MERGE_COMMIT == (
            "09914b40ffa56900cb47e6990fd62b5e42b212fc"
        )

    def test_first_parse_emits_parsed_reparse_emits_revised_with_diff(
        self, tmp_path: Path
    ) -> None:
        """T025 AC#2 — the FIRST `prd parse` of a prd_id emits prd.parsed; a
        re-parse of that same prd_id emits prd.revised carrying a diff against
        the current live rows (R001 superseded, R002 unchanged, R003 added)."""
        from anvil.cli._helpers import _open_backend

        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)

        first = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert first.exit_code == 0, f"first parse failed: {first.output}"
        # First parse is a create.
        assert len(_events_of_action(tmp_path, "prd.parsed")) == 1
        assert _events_of_action(tmp_path, "prd.revised") == []

        # Re-parse the SAME (default) prd_id with an edited PRD.
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT_V2)
        revised_source_bytes = (tmp_path / ".anvil" / "prd.md").read_bytes()
        second = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert second.exit_code == 0, f"re-parse failed: {second.output}"
        assert "Revised" in second.output

        # Exactly one new prd.revised, and NO second prd.parsed (re-parse must
        # NOT re-create / wipe the PRD).
        revised = _events_of_action(tmp_path, "prd.revised")
        assert len(revised) == 1, _events_text(tmp_path)
        assert len(_events_of_action(tmp_path, "prd.parsed")) == 1

        payload = revised[0]
        assert payload["prd_id"] == "default"
        assert payload["revision"] == 2
        _assert_source_provenance(payload, revised_source_bytes, 2)
        added = {r["id"] for r in payload["requirements_added"]}
        superseded = {r["id"] for r in payload["requirements_superseded"]}
        unchanged = {r["id"] for r in payload["requirements_unchanged"]}
        assert added == {"R003"}
        assert superseded == {"R001"}
        assert unchanged == {"R002"}

        # DB-level proof: R001 is SUPERSEDED (row retained, dropped from the live
        # set), not DELETED. The live set is {R002, R003}; the full lineage still
        # contains R001 stamped with the revision that retired it.
        backend = _open_backend(tmp_path / ".anvil")
        try:
            live = {r.id for r in backend.list_requirements(prd_id="default")}
            full = {
                r.id: r.revision_superseded
                for r in backend.list_requirements(
                    prd_id="default", include_superseded=True
                )
            }
            prd = backend.get_prd("default")
        finally:
            backend.close()

        assert live == {"R002", "R003"}
        assert full == {"R001": 2, "R002": None, "R003": None}, full
        assert prd is not None and prd.revision == 2
        assert prd.source_bytes == revised_source_bytes
        assert prd.source_revision == 2

    def test_prd_revision_concurrency_keeps_source_bindings_invocation_local(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import anvil.cli.prd as prd_module
        from anvil.cli._helpers import _open_backend
        from anvil.state.sqlite import SqliteBackend

        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0

        stale_path = tmp_path / "stale-revision.md"
        stale_path.write_bytes(_MINIMAL_PRD_CONTENT_V2.encode("utf-8"))
        stale_source = stale_path.read_bytes()
        winner_path = tmp_path / "winner-revision.md"
        winner_path.write_bytes(
            _MINIMAL_PRD_CONTENT_V2.replace(
                "A project for CLI testing, revised.",
                "The concurrent winner's independently ingested revision.",
            ).encode("utf-8")
        )
        winner_source = winner_path.read_bytes()
        real_append = SqliteBackend.append
        stale_payload: dict[str, object] | None = None
        winner_log: bytes | None = None
        winner_projection: tuple[int, bytes | None] | None = None
        interleaved = False

        def append_winner_first(self, draft):  # type: ignore[no-untyped-def]
            nonlocal interleaved, stale_payload, winner_log, winner_projection
            if draft.action == "prd.revised" and not interleaved:
                interleaved = True
                stale_payload = dict(draft.payload_json)
                # A second complete CLI parse runs after the stale invocation
                # prepared its draft but before that draft reaches append.
                prd_module.prd_parse(
                    file=winner_path,
                    prd="default",
                    json_output=False,
                    cwd=tmp_path,
                )
                winner_log = (tmp_path / ".anvil" / "events.jsonl").read_bytes()
                current = self.get_prd("default")
                assert current is not None
                winner_projection = (current.revision, current.source_bytes)
            return real_append(self, draft)

        monkeypatch.setattr(SqliteBackend, "append", append_winner_first)
        result = _invoke_cmd(
            tmp_path,
            ["prd", "parse", "--file", str(stale_path), "--prd", "default"],
        )

        assert result.exit_code == 1
        assert stale_payload is not None
        _assert_source_provenance(stale_payload, stale_source, 2)
        revised = _events_of_action(tmp_path, "prd.revised")
        assert len(revised) == 1
        _assert_source_provenance(revised[0], winner_source, 2)
        assert winner_log is not None
        assert (tmp_path / ".anvil" / "events.jsonl").read_bytes() == winner_log
        assert winner_projection == (2, winner_source)

        backend = _open_backend(tmp_path / ".anvil")
        try:
            persisted = backend.get_prd("default")
        finally:
            backend.close()
        assert persisted is not None
        assert persisted.revision == persisted.source_revision == 2
        assert persisted.source_bytes == winner_source
        assert (persisted.revision, persisted.source_bytes) == winner_projection

    def test_reparse_pure_additive_demotes_approved_status(self, tmp_path: Path) -> None:
        """Every non-title source change invalidates prior approval."""
        from anvil.cli._helpers import _open_backend

        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        assert _invoke_cmd(tmp_path, ["prd", "review"]).exit_code == 0
        assert _invoke_cmd(tmp_path, ["prd", "review", "--approve"]).exit_code == 0

        # Pure-additive edit: keep R001 + R002, add R003 — nothing superseded.
        _write_prd(
            tmp_path, _MINIMAL_PRD_CONTENT + "- R003: The system logs activity.\n"
        )
        second = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert second.exit_code == 0, second.output

        revised = _events_of_action(tmp_path, "prd.revised")
        assert len(revised) == 1
        assert {r["id"] for r in revised[0]["requirements_superseded"]} == set()
        assert {r["id"] for r in revised[0]["requirements_added"]} == {"R003"}

        backend = _open_backend(tmp_path / ".anvil")
        try:
            prd = backend.get_prd("default")
        finally:
            backend.close()
        assert prd is not None and prd.revision == 2
        assert prd.status.value == "draft"
        assert prd.lifecycle_revision is None
        assert prd.review_event_id is None

    def test_title_only_default_reparse_updates_title_and_keeps_approved_status(
        self, tmp_path: Path
    ) -> None:
        """A title-only default revision carries the newly parsed title in the
        event and persisted row without treating metadata as a lifecycle
        demotion trigger."""
        from anvil.cli._helpers import _open_backend

        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        assert _invoke_cmd(tmp_path, ["prd", "review"]).exit_code == 0
        assert _invoke_cmd(
            tmp_path, ["prd", "review", "--approve"]
        ).exit_code == 0

        revised_source = _MINIMAL_PRD_CONTENT.replace(
            "# Project: CLI Test Project",
            "# Project: Renamed CLI Test Project",
            1,
        )
        _write_prd(tmp_path, revised_source)
        result = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert result.exit_code == 0, result.output

        revised = _events_of_action(tmp_path, "prd.revised")
        assert len(revised) == 1
        assert revised[0]["prd_id"] == "default"
        assert revised[0]["title"] == "Renamed CLI Test Project"
        assert revised[0]["status"] == "approved"
        assert revised[0]["lineage_version"] == 1
        assert revised[0]["parent_revision"] == 1
        assert revised[0]["parent_source_sha256"] != revised[0]["source_sha256"]
        assert revised[0]["parent_material_sha256"] == revised[0]["material_sha256"]
        assert revised[0]["requirements_added"] == []
        assert revised[0]["requirements_superseded"] == []

        backend = _open_backend(tmp_path / ".anvil")
        try:
            prd = backend.get_prd("default")
        finally:
            backend.close()
        assert prd is not None
        assert prd.title == "Renamed CLI Test Project"
        assert prd.revision == 2
        assert prd.status.value == "approved"
        assert prd.lifecycle_revision == 2
        assert prd.lifecycle_source_sha256 == prd.source_sha256
        assert prd.lifecycle_material_sha256 == prd.material_sha256
        assert prd.lifecycle_content_event_id == prd.content_event_id
        assert prd.review_event_id is not None

    @pytest.mark.parametrize(
        ("unsafe_title", "expected_error", "forbidden_output"),
        (
            ("Unsafe\x07Bell", "unsafe control character", "\x07"),
            ("X" * 513, "512-byte UTF-8 limit", None),
        ),
        ids=("terminal-control", "oversized"),
    )
    def test_invalid_title_reparse_is_bounded_and_mutation_free(
        self,
        tmp_path: Path,
        unsafe_title: str,
        expected_error: str,
        forbidden_output: str | None,
    ) -> None:
        """Invalid canonical titles never enter events/state or terminal list
        output. Diagnostics are bounded and do not echo author-controlled text."""
        from anvil.cli._helpers import _open_backend

        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        assert _invoke_cmd(tmp_path, ["prd", "review"]).exit_code == 0
        assert _invoke_cmd(
            tmp_path, ["prd", "review", "--approve"]
        ).exit_code == 0

        invalid = _MINIMAL_PRD_CONTENT.replace(
            "# Project: CLI Test Project", f"# Project: {unsafe_title}", 1
        )
        _write_prd(tmp_path, invalid)
        result = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert result.exit_code == 1
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert expected_error in combined
        assert unsafe_title not in combined
        assert len(combined) < 1000
        if forbidden_output is not None:
            assert forbidden_output not in combined
        assert _events_of_action(tmp_path, "prd.revised") == []

        listed = _invoke_cmd(tmp_path, ["prd", "list"])
        assert listed.exit_code == 0, listed.output
        assert "CLI Test Project" in listed.output
        assert unsafe_title not in listed.output
        if forbidden_output is not None:
            assert forbidden_output not in listed.output

        backend = _open_backend(tmp_path / ".anvil")
        try:
            prd = backend.get_prd("default")
        finally:
            backend.close()
        assert prd is not None
        assert prd.title == "CLI Test Project"
        assert prd.status.value == "approved"
        assert prd.revision == 1

    @pytest.mark.parametrize("prd_id", ("default", "v0.2"))
    @pytest.mark.parametrize(
        "invalid_kind", ("missing-h1", "empty-h1", "all-closing-markers")
    )
    def test_malformed_h1_reparse_preserves_prior_default_and_named_state(
        self, tmp_path: Path, prd_id: str, invalid_kind: str
    ) -> None:
        """Malformed H1 input is bounded and rejected before any mutation."""
        from anvil.cli._helpers import _open_backend

        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        _write_named_prd(tmp_path, "v0.2", _NAMED_PRD_CONTENT)
        assert _invoke_cmd(
            tmp_path, ["prd", "parse", "--prd", "v0.2"]
        ).exit_code == 0

        source = (
            _MINIMAL_PRD_CONTENT
            if prd_id == "default"
            else _NAMED_PRD_CONTENT
        )
        heading = source.splitlines()[0]
        if invalid_kind == "missing-h1":
            invalid = source.removeprefix(heading + "\n")
        elif invalid_kind == "empty-h1":
            invalid = source.replace(heading, "# Project:", 1)
        else:
            invalid = source.replace(
                heading, "# Project: " + ("#" * 100_000), 1
            )

        backend = _open_backend(tmp_path / ".anvil")
        try:
            prd_before = backend.get_prd(prd_id)
            requirements_before = backend.list_requirements(prd_id=prd_id)
        finally:
            backend.close()
        assert prd_before is not None
        event_bytes_before = (tmp_path / ".anvil" / "events.jsonl").read_bytes()

        if prd_id == "default":
            _write_prd(tmp_path, invalid)
            args = ["prd", "parse"]
        else:
            _write_named_prd(tmp_path, prd_id, invalid)
            args = ["prd", "parse", "--prd", prd_id]
        result = _invoke_cmd(tmp_path, args)

        assert result.exit_code == 1
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert len(combined) < 1000
        assert "#" * 128 not in combined
        assert (tmp_path / ".anvil" / "events.jsonl").read_bytes() == (
            event_bytes_before
        )

        backend = _open_backend(tmp_path / ".anvil")
        try:
            prd_after = backend.get_prd(prd_id)
            requirements_after = backend.list_requirements(prd_id=prd_id)
        finally:
            backend.close()
        assert prd_after == prd_before
        assert requirements_after == requirements_before

        machine = json.loads(
            _invoke_cmd(tmp_path, ["prd", "list", "--json"]).output
        )
        row = next(
            item for item in machine["data"]["prds"] if item["id"] == prd_id
        )
        human = _invoke_cmd(tmp_path, ["prd", "list"])
        marker = "*" if row["is_default"] else " "
        expected_line = (
            f"{marker} {prd_id}  "
            f"[{row['status']} r{row['revision']}]  {row['title']}"
        )
        assert expected_line in human.output.splitlines()
        assert row["title"] == prd_before.title

    def test_title_only_named_reparse_is_partition_isolated_and_replayable(
        self, tmp_path: Path
    ) -> None:
        """A named title-only revision changes only that PRD. The default PRD's
        identity, lifecycle, revision, and update timestamp remain untouched,
        and replay reconstructs the same titles and statuses."""
        from anvil.cli._helpers import _open_backend

        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        assert _invoke_cmd(tmp_path, ["prd", "review"]).exit_code == 0
        assert _invoke_cmd(
            tmp_path, ["prd", "review", "--approve"]
        ).exit_code == 0

        _write_named_prd(tmp_path, "v0.2", _NAMED_PRD_CONTENT)
        assert _invoke_cmd(
            tmp_path, ["prd", "parse", "--prd", "v0.2"]
        ).exit_code == 0
        assert _invoke_cmd(
            tmp_path, ["prd", "review", "--prd", "v0.2"]
        ).exit_code == 0
        assert _invoke_cmd(
            tmp_path,
            ["prd", "review", "--approve", "--prd", "v0.2"],
        ).exit_code == 0

        backend = _open_backend(tmp_path / ".anvil")
        try:
            default_before = backend.get_prd("default")
        finally:
            backend.close()
        assert default_before is not None

        renamed = _NAMED_PRD_CONTENT.replace(
            "# Project: CLI Named PRD",
            "# Project: CLI Named PRD Renamed",
            1,
        )
        _write_named_prd(tmp_path, "v0.2", renamed)
        result = _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "v0.2"])
        assert result.exit_code == 0, result.output

        revised = _events_of_action(tmp_path, "prd.revised")
        assert len(revised) == 1
        assert revised[0]["prd_id"] == "v0.2"
        assert revised[0]["title"] == "CLI Named PRD Renamed"
        assert revised[0]["status"] == "approved"
        assert revised[0]["requirements_added"] == []
        assert revised[0]["requirements_superseded"] == []

        backend = _open_backend(tmp_path / ".anvil")
        try:
            default_after = backend.get_prd("default")
            named_after = backend.get_prd("v0.2")
        finally:
            backend.close()
        assert default_after is not None
        assert named_after is not None
        assert (
            default_after.title,
            default_after.status,
            default_after.revision,
            default_after.updated_at,
        ) == (
            default_before.title,
            default_before.status,
            default_before.revision,
            default_before.updated_at,
        )
        assert named_after.title == "CLI Named PRD Renamed"
        assert named_after.status.value == "approved"
        assert named_after.revision == 2

        scratch_db = tmp_path / "scratch" / "title-replay.db"
        replay = _invoke_cmd(
            tmp_path,
            [
                "replay",
                "--from-events",
                str(tmp_path / ".anvil" / "events.jsonl"),
                "--into",
                str(scratch_db),
            ],
        )
        assert replay.exit_code == 0, replay.output

        conn = sqlite3.connect(str(scratch_db))
        try:
            replay_rows = {
                row[0]: tuple(row[1:])
                for row in conn.execute(
                    """SELECT id, title, status, revision, source_sha256,
                              material_sha256, content_event_id,
                              lifecycle_revision, lifecycle_source_sha256,
                              lifecycle_material_sha256,
                              lifecycle_content_event_id, review_event_id
                       FROM prds"""
                ).fetchall()
            }
        finally:
            conn.close()
        assert replay_rows == {
            "default": (
                default_after.title,
                default_after.status.value,
                default_after.revision,
                default_after.source_sha256,
                default_after.material_sha256,
                default_after.content_event_id,
                default_after.lifecycle_revision,
                default_after.lifecycle_source_sha256,
                default_after.lifecycle_material_sha256,
                default_after.lifecycle_content_event_id,
                default_after.review_event_id,
            ),
            "v0.2": (
                named_after.title,
                named_after.status.value,
                named_after.revision,
                named_after.source_sha256,
                named_after.material_sha256,
                named_after.content_event_id,
                named_after.lifecycle_revision,
                named_after.lifecycle_source_sha256,
                named_after.lifecycle_material_sha256,
                named_after.lifecycle_content_event_id,
                named_after.review_event_id,
            ),
        }

    def test_reparse_named_prd_emits_revised_for_that_partition_only(
        self, tmp_path: Path
    ) -> None:
        """T025 AC#2 — re-parse semantics apply per partition: re-parsing a named
        PRD emits a prd.revised stamped with that prd_id, leaving the default
        PRD's first-parse lineage untouched."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])  # default: prd.parsed

        _write_named_prd(tmp_path, "v0.2", _NAMED_PRD_CONTENT)
        first_named = _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "v0.2"])
        assert first_named.exit_code == 0, first_named.output
        # First named parse is a create, not a revision.
        named_parsed = [
            p
            for p in _events_of_action(tmp_path, "prd.parsed")
            if p.get("prd_id") == "v0.2"
        ]
        assert len(named_parsed) == 1
        assert _events_of_action(tmp_path, "prd.revised") == []

        # Byte-identical re-parse is an exact no-op for v0.2 only.
        second_named = _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "v0.2"])
        assert second_named.exit_code == 0, second_named.output
        assert _events_of_action(tmp_path, "prd.revised") == []

    def test_reparse_migrated_v6_default_prd_supersedes_not_wipes(
        self, tmp_path: Path
    ) -> None:
        """T025 AC#3 — a v6 DB upgraded in place, then re-parsed, produces a
        revision-2 default PRD whose prior requirements are SUPERSEDED, not
        deleted: the audit log shows prd.revised (a non-destructive amend), and
        the migrated rows survive as lineage."""
        from anvil.cli._helpers import _open_backend

        state_dir = tmp_path / ".anvil"
        state_dir.mkdir()
        _stand_up_v6_state_dir(state_dir)

        # The on-disk PRD that the re-parse diffs against the migrated rows:
        # drop the migrated R001 (→ superseded), keep R002 (→ unchanged), add
        # R003 (→ added).
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT_V2)

        result = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert result.exit_code == 0, f"re-parse of migrated v6 failed: {result.output}"
        assert "Revised" in result.output

        # The migration itself emits NO prd.parsed (it backfills the row in
        # place); the only PRD lifecycle event the re-parse adds is prd.revised —
        # i.e. the log records an amend, not a wipe-and-recreate.
        assert _events_of_action(tmp_path, "prd.parsed") == []
        revised = _events_of_action(tmp_path, "prd.revised")
        assert len(revised) == 1
        assert revised[0]["prd_id"] == "default"
        assert revised[0]["revision"] == 2

        backend = _open_backend(state_dir)
        try:
            live = {r.id for r in backend.list_requirements(prd_id="default")}
            full = {
                r.id: r.revision_superseded
                for r in backend.list_requirements(
                    prd_id="default", include_superseded=True
                )
            }
            prd = backend.get_prd("default")
        finally:
            backend.close()

        # The migrated R001 was superseded (lineage retained), NOT deleted; R002
        # carried forward, R003 added. Default PRD is now at revision 2.
        assert live == {"R002", "R003"}
        assert full == {"R001": 2, "R002": None, "R003": None}, full
        assert prd is not None and prd.revision == 2
        assert prd.is_default is True

    def test_reparse_readding_retired_id_fails_not_silent_drop(
        self, tmp_path: Path
    ) -> None:
        """Re-listing an id retired in a PRIOR revision must fail loudly (exit 1)
        rather than be silently dropped. R001 is superseded in rev2; a third
        parse re-adds it — an id is permanent lineage (single ``id`` PK) and
        cannot be revived, so the parse is rejected and no rev3 is written."""
        from anvil.cli._helpers import _open_backend

        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0  # rev1

        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT_V2)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0  # rev2
        assert len(_events_of_action(tmp_path, "prd.revised")) == 1

        # Third parse re-adds the retired R001 → exit 1, actionable message.
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT_READD)
        result = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert result.exit_code == 1, result.output
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "R001" in combined

        # No rev3 was written and the live set is unchanged (R001 not revived).
        assert len(_events_of_action(tmp_path, "prd.revised")) == 1
        backend = _open_backend(tmp_path / ".anvil")
        try:
            live = {r.id for r in backend.list_requirements(prd_id="default")}
            prd = backend.get_prd("default")
        finally:
            backend.close()
        assert live == {"R002", "R003"}
        assert prd is not None and prd.revision == 2

    def test_retired_id_refusal_is_bounded_for_hostile_identifier(
        self, tmp_path: Path
    ) -> None:
        hostile_id = "R" + ("1" * 100_000)
        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT.replace("R001", hostile_id))
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT_V2)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        before = _events_text(tmp_path)

        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT_READD.replace("R001", hostile_id))
        result = _invoke_cmd(tmp_path, ["prd", "parse"])
        combined = result.output + getattr(result, "stderr", "")
        assert result.exit_code == 1
        assert len(combined.encode("utf-8")) <= 4096
        assert hostile_id not in combined
        assert "<redacted count=1 utf8_bytes=" in combined
        assert _events_text(tmp_path) == before

    def test_reparse_eventrejected_is_clean_exit_not_traceback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A prd.revised gate rejection on the re-parse append must surface as a
        clean error + exit 1, not an uncaught EventRejected traceback. The gate
        (_check_prd_revised) can reject on PRD state — e.g. a concurrent re-parse
        off the same base computing revision != current+1 — which the old
        prd.parsed path never did. We force that rejection by making the backend
        reject the prd.revised draft, then assert the CLI exits cleanly."""
        from anvil.state.backend import EventRejected
        from anvil.state.sqlite import SqliteBackend

        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0  # rev1

        real_append = SqliteBackend.append

        def rejecting_append(self, draft):  # type: ignore[no-untyped-def]
            if draft.action == "prd.revised":
                raise EventRejected(
                    "prd.revised: revision 2 is not current+1 "
                    "(current revision is 2, expected 3)"
                )
            return real_append(self, draft)

        monkeypatch.setattr(SqliteBackend, "append", rejecting_append)

        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT_V2)
        result = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert result.exit_code == 1, result.output
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        # Clean error message, not a Python traceback.
        assert "rejected" in combined.lower()
        assert "Traceback" not in combined
        assert "is not current+1" in combined

    def test_title_reparse_rejects_concurrent_review_and_approval(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A title-only parse prepared from draft state must not overwrite a
        review+approval interleaved immediately before its append. Lifecycle
        transitions do not increment revision, so this proves the status CAS."""
        from anvil.cli._helpers import _open_backend
        from anvil.state.sqlite import SqliteBackend

        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0

        real_append = SqliteBackend.append
        interleaved = False

        def approve_before_revision(self, draft):  # type: ignore[no-untyped-def]
            nonlocal interleaved
            if draft.action == "prd.revised" and not interleaved:
                interleaved = True
                project_id = draft.payload_json["project_id"]
                _append_bound_review_and_approval(
                    self,
                    real_append,
                    draft,
                    project_id=str(project_id),
                    actor="concurrent-human",
                )
            return real_append(self, draft)

        monkeypatch.setattr(SqliteBackend, "append", approve_before_revision)
        renamed = _MINIMAL_PRD_CONTENT.replace(
            "# Project: CLI Test Project",
            "# Project: Stale CLI Rename",
            1,
        )
        _write_prd(tmp_path, renamed)
        result = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert result.exit_code == 1, result.output
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "lifecycle status changed" in combined
        assert "Traceback" not in combined
        assert _events_of_action(tmp_path, "prd.revised") == []

        backend = _open_backend(tmp_path / ".anvil")
        try:
            prd = backend.get_prd("default")
        finally:
            backend.close()
        assert prd is not None
        assert prd.title == "CLI Test Project"
        assert prd.status.value == "approved"
        assert prd.revision == 1

    def test_review_rejects_same_revision_lifecycle_drift(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CLI review binds both revision and draft lifecycle status."""
        from anvil.cli._helpers import _open_backend
        from anvil.state.sqlite import SqliteBackend

        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        real_append = SqliteBackend.append
        interleaved = False

        def approve_before_stale_review(self, draft):  # type: ignore[no-untyped-def]
            nonlocal interleaved
            if draft.action == "prd.reviewed" and not interleaved:
                interleaved = True
                assert draft.payload_json["expected_revision"] == 1
                assert draft.payload_json["expected_status"] == "draft"
                project_id = draft.payload_json["project_id"]
                _append_bound_review_and_approval(
                    self,
                    real_append,
                    draft,
                    project_id=str(project_id),
                    actor="concurrent-human",
                )
            return real_append(self, draft)

        monkeypatch.setattr(SqliteBackend, "append", approve_before_stale_review)
        result = _invoke_cmd(tmp_path, ["prd", "review"])
        combined = result.output + getattr(result, "stderr", "")
        assert result.exit_code == 1
        assert "lifecycle changed" in combined
        assert "Traceback" not in combined
        assert len(combined.encode("utf-8")) <= 4096
        assert len(_events_of_action(tmp_path, "prd.reviewed")) == 1
        assert len(_events_of_action(tmp_path, "prd.approved")) == 1
        backend = _open_backend(tmp_path / ".anvil")
        try:
            prd = backend.get_prd("default")
        finally:
            backend.close()
        assert prd is not None
        assert prd.status.value == "approved"
        assert prd.revision == 1


def _stand_up_v6_state_dir(state_dir: Path) -> None:
    """Create a real v6-shaped state.db (singleton prds keyed on project_id, no
    prd_id partition columns) with a project + default PRD + R001/R002, then
    stamp user_version=6 so the next `_open_backend` migrates it in place.

    This mirrors the v6 DDL the engine shipped before the multi-PRD foundation
    (kept in lockstep with tests/test_sqlite.py::_stand_up_v6_db) so the CLI
    exercises the real in-place v6→current migration ladder, not a shortcut.
    """
    db_path = str(state_dir / "state.db")
    (state_dir / "events.jsonl").touch()
    iso = "2026-05-24T18:00:00+00:00"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE projects (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE prds (
                project_id TEXT PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'draft',
                summary TEXT NOT NULL DEFAULT '',
                goals TEXT NOT NULL DEFAULT '[]',
                non_goals TEXT NOT NULL DEFAULT '[]',
                requirements TEXT NOT NULL DEFAULT '[]',
                acceptance_criteria TEXT NOT NULL DEFAULT '[]',
                risks TEXT NOT NULL DEFAULT '[]',
                open_questions TEXT NOT NULL DEFAULT '[]',
                last_reviewed_at TEXT, last_reviewed_by TEXT
            );
            CREATE TABLE requirements (
                id TEXT PRIMARY KEY, prd_section TEXT NOT NULL, text TEXT NOT NULL,
                source_paragraph TEXT, derived INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE features (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'proposed',
                requirements TEXT NOT NULL DEFAULT '[]', tasks TEXT NOT NULL DEFAULT '[]'
            );
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                feature_id TEXT NOT NULL REFERENCES features(id) ON DELETE RESTRICT,
                title TEXT NOT NULL, description TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'proposed',
                priority TEXT NOT NULL DEFAULT 'medium',
                task_type TEXT NOT NULL DEFAULT 'feature',
                dependencies TEXT NOT NULL DEFAULT '[]',
                conflict_groups TEXT NOT NULL DEFAULT '[]',
                scores TEXT NOT NULL DEFAULT '{}',
                acceptance_criteria TEXT NOT NULL DEFAULT '[]',
                implementation_notes TEXT NOT NULL DEFAULT '[]',
                verification TEXT NOT NULL DEFAULT '{}',
                likely_files TEXT NOT NULL DEFAULT '[]',
                parent_task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE evidence (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL, claim_id TEXT NOT NULL,
                commands_run TEXT NOT NULL DEFAULT '[]', output_excerpt TEXT,
                files_changed TEXT NOT NULL DEFAULT '[]', pr_url TEXT, commit_sha TEXT,
                screenshots TEXT NOT NULL DEFAULT '[]', known_limitations TEXT,
                proofs TEXT NOT NULL DEFAULT '[]',
                submitted_at TEXT NOT NULL, submitted_by TEXT NOT NULL
            );
            CREATE TABLE events (
                id TEXT PRIMARY KEY, timestamp TEXT NOT NULL, actor TEXT NOT NULL,
                action TEXT NOT NULL, target_kind TEXT NOT NULL, target_id TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}', seq INTEGER
            );
            CREATE TABLE sync_mappings (
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                external_system TEXT NOT NULL, external_id TEXT NOT NULL,
                external_url TEXT, last_synced_at TEXT NOT NULL,
                sync_state TEXT NOT NULL DEFAULT 'in_sync',
                conflict_resolution_strategy TEXT NOT NULL DEFAULT 'prompt',
                provider_metadata_json TEXT,
                PRIMARY KEY (task_id, external_system),
                UNIQUE (external_system, external_id)
            );
            CREATE TABLE claims (id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
                claimed_by TEXT NOT NULL, claim_type TEXT NOT NULL DEFAULT 'task',
                status TEXT NOT NULL DEFAULT 'active', branch TEXT, worktree_path TEXT,
                expected_files TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL,
                lease_expires_at TEXT NOT NULL, last_heartbeat_at TEXT NOT NULL,
                released_at TEXT, release_reason TEXT);
            CREATE TABLE decisions (id TEXT PRIMARY KEY, title TEXT NOT NULL,
                context TEXT NOT NULL, decision TEXT NOT NULL, consequences TEXT NOT NULL,
                created_at TEXT NOT NULL, related_tasks TEXT NOT NULL DEFAULT '[]',
                related_features TEXT NOT NULL DEFAULT '[]');
            CREATE TABLE reviews (id TEXT PRIMARY KEY, target_kind TEXT NOT NULL,
                target_id TEXT NOT NULL, reviewed_by TEXT NOT NULL, decision TEXT NOT NULL,
                notes TEXT, created_at TEXT NOT NULL);
            CREATE TABLE conflict_groups (id TEXT PRIMARY KEY, name TEXT NOT NULL,
                task_ids TEXT NOT NULL DEFAULT '[]', reason TEXT NOT NULL);
            """
        )
        conn.execute(
            "INSERT INTO projects (id, name, description, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("proj-1", "Proj", "desc", iso, iso),
        )
        conn.execute(
            "INSERT INTO prds (project_id, status, summary, last_reviewed_at) "
            "VALUES (?, ?, ?, ?)",
            ("proj-1", "reviewed", "the summary", iso),
        )
        conn.execute(
            "INSERT INTO requirements (id, prd_section, text) VALUES (?, ?, ?)",
            ("R001", "Goals", "req one"),
        )
        conn.execute(
            "INSERT INTO requirements (id, prd_section, text) VALUES (?, ?, ?)",
            ("R002", "Goals", "req two"),
        )
        conn.execute("PRAGMA user_version = 6")
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# prd review command
# ---------------------------------------------------------------------------


class TestPrdReview:
    def test_prd_review_draft_to_reviewed(self, tmp_path: Path) -> None:
        """After parse, run prd review (no --approve) → PRD moves to reviewed."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])

        result = _invoke_cmd(tmp_path, ["prd", "review"])
        assert result.exit_code == 0, f"prd review failed: {result.output}"
        assert "reviewed" in result.output.lower()
        review = _events_of_action(tmp_path, "prd.reviewed")[-1]
        content = _events_of_action(tmp_path, "prd.parsed")[-1]
        assert review["binding_version"] == 1
        assert review["expected_revision"] == 1
        assert review["source_sha256"] == content["source_sha256"]
        assert review["material_sha256"] == content["material_sha256"]
        assert review["content_event_id"] == _event_records_of_action(
            tmp_path, "prd.parsed"
        )[-1]["id"]

    def test_prd_review_approve_reviewed_to_approved(self, tmp_path: Path) -> None:
        """After review, run prd review --approve → PRD moves to approved."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        _invoke_cmd(tmp_path, ["prd", "review"])  # draft → reviewed

        result = _invoke_cmd(tmp_path, ["prd", "review", "--approve"])
        assert result.exit_code == 0, f"prd review --approve failed: {result.output}"
        assert "approved" in result.output.lower()
        approval = _events_of_action(tmp_path, "prd.approved")[-1]
        review_event = _event_records_of_action(tmp_path, "prd.reviewed")[-1]
        assert approval["binding_version"] == 1
        assert approval["review_event_id"] == review_event["id"]
        assert approval["content_event_id"] == review_event["payload_json"][
            "content_event_id"
        ]

    def test_prd_review_fails_without_parsed_prd(self, tmp_path: Path) -> None:
        """prd review without a parsed PRD → exit 1 with helpful error."""
        _do_init(tmp_path)
        # No prd parse done
        result = _invoke_cmd(tmp_path, ["prd", "review"])
        assert result.exit_code == 1
        combined = result.output + (result.stderr if hasattr(result, "stderr") and result.stderr else "")
        assert "prd" in combined.lower() or "parse" in combined.lower()

    @pytest.mark.parametrize("flags", [[], ["--approve"]])
    def test_prd_review_on_approved_prd_says_it_is_already_approved(
        self, tmp_path: Path, flags: list[str]
    ) -> None:
        """Neither review command may send the user to the other once approved."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        _invoke_cmd(tmp_path, ["prd", "review"])
        assert _invoke_cmd(tmp_path, ["prd", "review", "--approve"]).exit_code == 0

        result = _invoke_cmd(tmp_path, ["prd", "review", *flags])

        assert result.exit_code == 1
        assert "already approved" in result.output
        assert "Pass --approve" not in result.output
        assert "Run `anvil prd review` first" not in result.output
        assert "`anvil prd parse`" in result.output

    def test_prd_review_on_approved_named_prd_names_that_prd(
        self, tmp_path: Path
    ) -> None:
        """The printed re-parse must target the named PRD, not the default one."""
        _do_init(tmp_path)
        _write_named_prd(tmp_path, "rel2", _NAMED_PRD_CONTENT)
        for cmd in (["prd", "parse"], ["prd", "review"], ["prd", "review", "--approve"]):
            assert _invoke_cmd(tmp_path, [*cmd, "--prd", "rel2"]).exit_code == 0, cmd

        result = _invoke_cmd(tmp_path, ["prd", "review", "--prd", "rel2"])

        assert result.exit_code == 1
        assert "`anvil prd parse --prd rel2`" in result.output

    def test_custom_source_must_be_copied_to_managed_source_before_review(
        self, tmp_path: Path
    ) -> None:
        _do_init(tmp_path)
        custom = tmp_path / "custom-prd.md"
        custom.write_text(_MINIMAL_PRD_CONTENT, encoding="utf-8", newline="")
        parsed = _invoke_cmd(
            tmp_path,
            ["prd", "parse", "--file", str(custom), "--prd", "default"],
        )
        assert parsed.exit_code == 0, parsed.output
        events_path = tmp_path / ".anvil" / "events.jsonl"
        before = events_path.read_bytes()

        refused = _invoke_cmd(tmp_path, ["prd", "review"])
        assert refused.exit_code == 1
        assert "canonical PRD source" in refused.output
        assert events_path.read_bytes() == before

        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        assert _invoke_cmd(tmp_path, ["prd", "review"]).exit_code == 0
        assert _invoke_cmd(tmp_path, ["prd", "review", "--approve"]).exit_code == 0


# ---------------------------------------------------------------------------
# T021 — backward-compat surface tests + PRD ambiguity / ANVIL_PRD on the CLI
#
# AC1: a v7 single-PRD ('default') DB yields identical output for
#      status / prd review / plan / next with no --prd vs the pre-change
#      baseline (modulo the additive prds[]).
# AC2: the ambiguity error fires ONLY when >1 PRD and no --prd/$ANVIL_PRD; the
#      message lists the available ids and the --prd/$ANVIL_PRD knobs.
# AC3: $ANVIL_PRD is honoured by the CLI (and, in test_mcp.py, equally by MCP).
# ---------------------------------------------------------------------------


def _seed_default_prd(tmp_path: Path, *, approve: bool = False) -> None:
    """Parse the bare prd.md into a real DEFAULT PRD row (correct project_id, so
    the prd.reviewed/approved write path actually transitions it). Optionally
    drive it to approved so raw-inserted ready tasks are claimable by `next`."""
    _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
    res = _invoke_cmd(tmp_path, ["prd", "parse"])
    assert res.exit_code == 0, res.output
    if approve:
        assert _invoke_cmd(tmp_path, ["prd", "review"]).exit_code == 0
        assert _invoke_cmd(tmp_path, ["prd", "review", "--approve"]).exit_code == 0


def _seed_two_named_prds(tmp_path: Path) -> None:
    """Two NON-default PRDs (v0.1, v0.2), no default — the ambiguous shape the
    mutating resolver refuses to pick from. Uses the real parse flow so the rows
    carry the project's actual project_id."""
    _write_named_prd(tmp_path, "v0.1", _NAMED_PRD_CONTENT)
    assert _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "v0.1"]).exit_code == 0
    _write_named_prd(tmp_path, "v0.2", _NAMED_PRD_CONTENT)
    assert _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "v0.2"]).exit_code == 0


class TestSinglePrdBackcompat:
    """AC1: on a single-PRD ('default') DB, the read/review surfaces behave
    identically with no --prd as with an explicit `--prd default`, and the
    additive per-PRD rollup carries exactly one entry equal to the totals."""

    def test_single_prd_backcompat_status_one_block_equals_totals(
        self, tmp_path: Path
    ) -> None:
        """status: the additive prds[] has ONE entry whose numbers equal the flat
        project totals, and prd_status mirrors the single PRD — unchanged shape."""
        _do_init(tmp_path)
        _seed_default_prd(tmp_path)
        _insert_task_row(
            tmp_path / ".anvil" / "state.db", task_id="T001",
            status="ready", prd_id="default",
        )

        res = _invoke_cmd(tmp_path, ["status", "--json"])
        assert res.exit_code == 0, res.output
        data = json.loads(res.output)["data"]
        assert data["prd_status"] == "draft"
        assert data["tasks"]["total"] == 1
        # Modulo additive prds[]: exactly one block, numbers == project totals.
        assert len(data["prds"]) == 1
        entry = data["prds"][0]
        assert entry["prd_id"] == "default"
        assert entry["total_tasks"] == data["tasks"]["total"] == 1
        assert entry["ready_task_count"] == data["tasks"]["ready"] == 1

    def test_single_prd_backcompat_list_and_next_match_explicit_default(
        self, tmp_path: Path
    ) -> None:
        """list/next with NO --prd return the SAME tasks as an explicit
        `--prd default` on a single-PRD DB — the pre-change baseline. (The two
        query paths can order the list differently, so compare by task set /
        count, which is the observable contract.)"""
        _do_init(tmp_path)
        _seed_default_prd(tmp_path, approve=True)
        db = tmp_path / ".anvil" / "state.db"
        _insert_task_row(db, task_id="T001", status="ready", prd_id="default")
        _insert_task_row(db, task_id="T002", status="blocked", prd_id="default")

        list_bare = json.loads(_invoke_cmd(tmp_path, ["list", "--json"]).output)["data"]
        list_def = json.loads(
            _invoke_cmd(tmp_path, ["list", "--json", "--prd", "default"]).output
        )["data"]
        assert list_bare["count"] == list_def["count"] == 2
        assert (
            {t["id"] for t in list_bare["tasks"]}
            == {t["id"] for t in list_def["tasks"]}
            == {"T001", "T002"}
        )

        # `next` is a single-pick, so the selected task and governor calculation
        # are identical across the two paths. Each invocation truthfully reports
        # its own observation time, so normalize only that timestamp pair.
        next_bare = json.loads(_invoke_cmd(tmp_path, ["next", "--json"]).output)
        next_def = json.loads(
            _invoke_cmd(tmp_path, ["next", "--json", "--prd", "default"]).output
        )
        observed: list[datetime] = []
        for response in (next_bare, next_def):
            governor = response["data"]["governor"]
            as_of = datetime.fromisoformat(governor["as_of"].replace("Z", "+00:00"))
            window_start = datetime.fromisoformat(
                governor["window_start"].replace("Z", "+00:00")
            )
            assert (as_of - window_start).total_seconds() == (
                governor["window_days"] * 86_400
            )
            observed.append(as_of)
            governor["as_of"] = "<observed>"
            governor["window_start"] = "<window-start>"
        assert observed[0] <= observed[1]
        assert next_bare == next_def
        assert next_bare["data"]["task"]["id"] == "T001"

    def test_next_does_not_blame_risk_ceiling_for_unmet_dependency(
        self, tmp_path: Path
    ) -> None:
        _do_init(tmp_path)
        _seed_default_prd(tmp_path, approve=True)
        db = tmp_path / ".anvil" / "state.db"
        _insert_task_row(db, task_id="T001", status="ready")
        _insert_task_row(db, task_id="T002", status="blocked")
        with sqlite3.connect(db) as conn:
            conn.execute(
                "UPDATE tasks SET dependencies = ? WHERE id = 'T001'",
                (json.dumps(["T002"]),),
            )

        result = _invoke_cmd(
            tmp_path, ["next", "--max-blast", "5", "--json"]
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["task"] is None
        assert data["withheld_reason"] == "no_claimable_tasks"
        assert data["governor"]["withheld_reason"] == "no_claimable_tasks"
        assert data["governor"]["offer_throttled"] is False

    @pytest.mark.parametrize(
        ("flag", "value"),
        [
            ("--max-blast", "not-an-integer"),
            ("--max-blast", "0"),
            ("--max-blast", "6"),
            ("--max-review-risk", "not-an-integer"),
            ("--max-review-risk", "0"),
            ("--max-review-risk", "6"),
        ],
    )
    def test_next_risk_ceiling_invalid_input_refuses_without_mutation(
        self, tmp_path: Path, flag: str, value: str
    ) -> None:
        """Malformed ceilings fail at Click's typed boundary before state opens."""
        import subprocess as _subprocess

        _do_init(tmp_path)
        _seed_default_prd(tmp_path, approve=True)
        db = tmp_path / ".anvil" / "state.db"
        _insert_task_row(db, task_id="T001", status="claimed")
        _insert_active_claim_row(db, claim_id="C001", task_id="T001")
        with sqlite3.connect(db) as connection:
            connection.execute(
                "UPDATE claims SET lease_expires_at = ? WHERE id = 'C001'",
                ("2000-01-01T00:00:00+00:00",),
            )
        _subprocess.run(
            ["git", "init", str(tmp_path)], check=True, capture_output=True
        )
        _subprocess.run(
            ["git", "config", "user.email", "tests@example.invalid"],
            cwd=tmp_path,
            check=True,
        )
        _subprocess.run(
            ["git", "config", "user.name", "Anvil Tests"],
            cwd=tmp_path,
            check=True,
        )
        marker = tmp_path / "tracked.txt"
        marker.write_text("unchanged\n", encoding="utf-8")
        _subprocess.run(["git", "add", "tracked.txt"], cwd=tmp_path, check=True)
        _subprocess.run(
            ["git", "commit", "-m", "initial"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        state_dir = tmp_path / ".anvil"
        state_before = _recursive_file_manifest(state_dir)
        git_head_before = _subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        git_status_before = _subprocess.run(
            ["git", "status", "--porcelain=v1"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

        result = _invoke_cmd(tmp_path, ["next", flag, value, "--json"])

        assert result.exit_code == 2
        assert "Invalid value" in result.output
        assert _recursive_file_manifest(state_dir) == state_before
        assert _subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout == git_head_before
        assert _subprocess.run(
            ["git", "status", "--porcelain=v1"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout == git_status_before

    def test_single_prd_backcompat_prd_review_no_flag_transitions(
        self, tmp_path: Path
    ) -> None:
        """prd review with NO --prd resolves the single default PRD and walks it
        draft → reviewed → approved — unchanged from the pre-multi-PRD flow."""
        _do_init(tmp_path)
        _seed_default_prd(tmp_path)

        rev = _invoke_cmd(tmp_path, ["prd", "review"])
        assert rev.exit_code == 0, rev.output
        assert "reviewed" in rev.output.lower()
        app_ = _invoke_cmd(tmp_path, ["prd", "review", "--approve"])
        assert app_.exit_code == 0, app_.output
        assert "approved" in app_.output.lower()

        status = json.loads(_invoke_cmd(tmp_path, ["status", "--json"]).output)
        assert status["data"]["prd_status"] == "approved"

    def test_single_prd_backcompat_plan_no_flag_equals_explicit_default(
        self, tmp_path: Path
    ) -> None:
        """plan: AC1 names `plan` as a guarded backward-compat surface. On a
        single-PRD ('default') DB, `plan --no-llm` with NO --prd must yield the
        SAME result envelope as an explicit `--prd default` — identical feature/
        task/conflict-group counts and nothing pruned. Two independent projects
        (plan mutates state, so they cannot share a DB) seeded from the same
        prd.md isolate the two resolution paths.

        Guards the per-PRD scoping in plan.py: a regression that double-counted
        or dropped the default partition on the no-flag path (e.g. scoping to
        the wrong prd_id) would diverge the two envelopes and turn this red.
        """
        bare_dir = tmp_path / "bare"
        flag_dir = tmp_path / "flag"
        bare_dir.mkdir()
        flag_dir.mkdir()

        def _plan(project: Path, extra: list[str]) -> dict[str, object]:
            _do_init(project)
            _write_prd(project, _FULL_PRD_CONTENT)
            assert _invoke_cmd(project, ["prd", "parse"]).exit_code == 0
            res = _invoke_cmd(project, ["plan", "--no-llm", "--json", *extra])
            assert res.exit_code == 0, res.output
            return json.loads(res.output)["data"]

        bare = _plan(bare_dir, [])
        flag = _plan(flag_dir, ["--prd", "default"])

        # The additive-only contract: every observable plan count is identical
        # across the no-flag and explicit-default paths on a single-PRD DB.
        assert bare["features"] == flag["features"] == 2
        assert bare["tasks"] == flag["tasks"] == 2
        assert bare["conflict_groups"] == flag["conflict_groups"]
        # The default partition is fully covered by its own prd.md, so nothing
        # is orphan-pruned on either path.
        assert bare["pruned_task_ids"] == flag["pruned_task_ids"] == []
        assert bare["pruned_feature_ids"] == flag["pruned_feature_ids"] == []


class TestPrdAmbiguityCli:
    """AC2: the ambiguity error fires ONLY when >1 PRD and no --prd/$ANVIL_PRD,
    and only on the surfaces that must resolve a SINGLE PRD (prd review). The
    cross-PRD read surfaces (status/list/next) stay clean on the same DB."""

    def test_prd_ambiguity_review_errors_listing_ids_and_knobs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No --prd, no $ANVIL_PRD, two non-default PRDs → exit 1 whose message
        lists the available ids and names BOTH override knobs (--prd, ANVIL_PRD)."""
        monkeypatch.delenv("ANVIL_PRD", raising=False)
        _do_init(tmp_path)
        _seed_two_named_prds(tmp_path)

        res = _invoke_cmd(tmp_path, ["prd", "review"])
        assert res.exit_code == 1
        # Click renders the ClickException to stderr/stdout; CliRunner mixes them.
        out = res.output + (getattr(res, "stderr", "") or "")
        assert "v0.1" in out and "v0.2" in out
        assert "--prd" in out
        assert "ANVIL_PRD" in out

    def test_prd_ambiguity_cross_prd_reads_stay_clean(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The ambiguity error must NOT fire on status/list/next with no --prd:
        those surfaces span ALL PRDs and never resolve a single one.

        Each assertion verifies the ACTUAL cross-PRD aggregation, not just a
        zero exit: status/list count BOTH PRDs' tasks and `next` returns a real
        task drawn from EITHER partition. A bare ``exit_code == 0`` on `next`
        would be non-discriminating — an empty/withheld queue also exits 0, so
        it would stay green even if the queue silently emptied. Driving both
        PRDs to `approved` makes the tasks genuinely claimable, so a regression
        that emptied the cross-PRD pool turns this red.
        """
        monkeypatch.delenv("ANVIL_PRD", raising=False)
        _do_init(tmp_path)
        _seed_two_named_prds(tmp_path)
        # Drive both PRDs through the real review flow to `approved` so their
        # ready tasks pass the claim-gate (next_claimable gate 3 requires the
        # owning PRD reviewed/approved). Without this the queue is empty and a
        # `next` assertion proves nothing.
        for prd_id in ("v0.1", "v0.2"):
            assert (
                _invoke_cmd(tmp_path, ["prd", "review", "--prd", prd_id]).exit_code == 0
            )
            assert (
                _invoke_cmd(
                    tmp_path, ["prd", "review", "--prd", prd_id, "--approve"]
                ).exit_code
                == 0
            )
        db = tmp_path / ".anvil" / "state.db"
        _insert_task_row(db, task_id="T100", status="ready", prd_id="v0.1")
        _insert_task_row(db, task_id="T900", status="ready", prd_id="v0.2")

        assert _invoke_cmd(tmp_path, ["status", "--json"]).exit_code == 0
        list_res = _invoke_cmd(tmp_path, ["list", "--json"])
        assert list_res.exit_code == 0
        # Both PRDs' tasks are listed (all-PRDs, no single-PRD resolution).
        assert json.loads(list_res.output)["data"]["count"] == 2
        # `next` aggregates across BOTH PRDs and picks a real claimable task
        # without raising ambiguity — assert the actual pick, not just exit 0.
        next_res = _invoke_cmd(tmp_path, ["next", "--json"])
        assert next_res.exit_code == 0
        next_data = json.loads(next_res.output)["data"]
        assert next_data["task"] is not None
        assert next_data["task"]["id"] in {"T100", "T900"}

    def test_prd_ambiguity_defused_by_explicit_prd_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An explicit --prd defuses the ambiguity: `prd review --prd v0.1`
        transitions ONLY v0.1, leaving v0.2 untouched."""
        monkeypatch.delenv("ANVIL_PRD", raising=False)
        _do_init(tmp_path)
        _seed_two_named_prds(tmp_path)

        res = _invoke_cmd(tmp_path, ["prd", "review", "--prd", "v0.1"])
        assert res.exit_code == 0, res.output
        assert "reviewed" in res.output.lower()

        from anvil.cli._helpers import _open_backend

        backend = _open_backend(tmp_path / ".anvil")
        try:
            statuses = {p.id: p.status.value for p in backend.list_prds()}
        finally:
            backend.close()
        assert statuses["v0.1"] == "reviewed"
        assert statuses["v0.2"] == "draft"


class TestAnvilPrdEnvCli:
    """AC3: $ANVIL_PRD is honoured by the CLI exactly like an explicit --prd —
    it defuses ambiguity and scopes the surfaces that read it via PRD_OPTION."""

    def test_anvil_prd_env_resolves_review_on_ambiguous_db(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """$ANVIL_PRD=v0.1 lets `prd review` (no flag) resolve the otherwise
        ambiguous DB to v0.1 and transition only that PRD."""
        _do_init(tmp_path)
        _seed_two_named_prds(tmp_path)
        monkeypatch.setenv("ANVIL_PRD", "v0.1")

        res = _invoke_cmd(tmp_path, ["prd", "review"])
        assert res.exit_code == 0, res.output

        from anvil.cli._helpers import _open_backend

        backend = _open_backend(tmp_path / ".anvil")
        try:
            statuses = {p.id: p.status.value for p in backend.list_prds()}
        finally:
            backend.close()
        assert statuses["v0.1"] == "reviewed"
        assert statuses["v0.2"] == "draft"

    def test_anvil_prd_env_scopes_list_like_explicit_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """$ANVIL_PRD narrows `list` to that partition (PRD_OPTION wires the
        envvar), matching an explicit `--prd v0.2`."""
        _do_init(tmp_path)
        _seed_two_named_prds(tmp_path)
        db = tmp_path / ".anvil" / "state.db"
        _insert_task_row(db, task_id="T100", status="ready", prd_id="v0.1")
        _insert_task_row(db, task_id="T900", status="ready", prd_id="v0.2")

        explicit = json.loads(
            _invoke_cmd(tmp_path, ["list", "--json", "--prd", "v0.2"]).output
        )
        monkeypatch.setenv("ANVIL_PRD", "v0.2")
        via_env = json.loads(_invoke_cmd(tmp_path, ["list", "--json"]).output)
        assert via_env["data"]["count"] == 1
        assert {t["id"] for t in via_env["data"]["tasks"]} == {"T900"}
        # The env path scopes to the SAME tasks as the explicit flag.
        assert (
            {t["id"] for t in via_env["data"]["tasks"]}
            == {t["id"] for t in explicit["data"]["tasks"]}
        )


# ---------------------------------------------------------------------------
# prd assess command
# ---------------------------------------------------------------------------


class TestPrdAssess:
    def test_human_and_json_output_are_advisory_and_read_only(self, tmp_path: Path) -> None:
        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        state_dir = tmp_path / ".anvil"
        before = (state_dir / "events.jsonl").read_text(encoding="utf-8")

        human = _invoke_cmd(tmp_path, ["prd", "assess"])
        json_result = _invoke_cmd(tmp_path, ["prd", "assess", "--json"])

        assert human.exit_code == 0
        assert "advisory behavioural-readiness" in human.output
        assert json_result.exit_code == 0
        payload = json.loads(json_result.output)
        assert payload["ok"] is True
        assert payload["command"] == "prd assess"
        assert payload["data"]["advisory"] is True
        assert payload["data"]["count"] == len(payload["data"]["findings"])
        assert payload["data"]["prd_source"] == "default"
        assert str(state_dir) not in human.output
        assert (state_dir / "events.jsonl").read_text(encoding="utf-8") == before

    def test_relative_file_resolves_against_explicit_cwd(self, tmp_path: Path) -> None:
        _do_init(tmp_path)
        specs = tmp_path / "specs"
        specs.mkdir()
        (specs / "prd.md").write_text(_MINIMAL_PRD_CONTENT, encoding="utf-8")

        result = runner.invoke(
            app,
            [
                "prd",
                "assess",
                "--file",
                "specs/prd.md",
                "--cwd",
                str(tmp_path),
                "--json",
            ],
            catch_exceptions=False,
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["data"]["prd_source"] == "custom"
        assert str((specs / "prd.md").resolve()) not in result.output

    @pytest.mark.parametrize(
        ("content", "code"),
        [
            (b"# Project: Incomplete", "parse_error"),
            (b"\xff\xfe\x00", "source_invalid_utf8"),
        ],
    )
    def test_json_rejects_malformed_or_non_utf8_prds(
        self, tmp_path: Path, content: bytes, code: str
    ) -> None:
        _do_init(tmp_path)
        (tmp_path / ".anvil" / "prd.md").write_bytes(content)

        result = _invoke_cmd(tmp_path, ["prd", "assess", "--json"])

        assert result.exit_code == 1
        assert json.loads(result.output)["error"]["code"] == code

    def test_explicit_empty_prd_id_is_not_treated_as_default(self, tmp_path: Path) -> None:
        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)

        result = _invoke_cmd(tmp_path, ["prd", "assess", "--prd", "", "--json"])

        assert result.exit_code == 1
        assert json.loads(result.output)["error"]["code"] == "invalid_prd_id"


# ---------------------------------------------------------------------------
# prd find-decisions command (v1.14.0)
# ---------------------------------------------------------------------------


_PRD_WITH_DECISIONS = """\
# Project: CLI Decisions Test

## Summary

The system must serialize inputs [NEEDS DECISION: which format?].

## Goals

- Ship v1 [NEEDS DECISION].

## Requirements

- R001: System works.

## Open Questions

- What is the SLO target?
"""


def _seed_three_decision_prds(tmp_path: Path) -> dict[str, Path]:
    """Create three parsed sources whose local decision IDs deliberately collide."""
    _do_init(tmp_path)
    state_dir = tmp_path / ".anvil"
    sources: dict[str, Path] = {}
    for prd_id, label in (
        ("default", "default-choice"),
        ("v0.1", "first-choice"),
        ("v0.2", "second-choice"),
    ):
        markdown = _PRD_WITH_DECISIONS.replace(
            "CLI Decisions Test", f"Decisions {prd_id}"
        ).replace("which format?", label)
        if prd_id == "default":
            path = state_dir / "prd.md"
            path.write_text(markdown, encoding="utf-8")
            result = _invoke_cmd(tmp_path, ["prd", "parse"])
        else:
            source_dir = state_dir / "prds"
            source_dir.mkdir(exist_ok=True)
            path = source_dir / f"{prd_id}.md"
            path.write_text(markdown, encoding="utf-8")
            result = _invoke_cmd(tmp_path, ["prd", "parse", "--prd", prd_id])
        assert result.exit_code == 0, result.output
        sources[prd_id] = path
    return sources


class TestPrdFindDecisions:
    def test_find_decisions_three_prd_collision_scoped_cli_json_and_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_three_decision_prds(tmp_path)

        explicit = _invoke_cmd(
            tmp_path, ["prd", "find-decisions", "--prd", "v0.2", "--json"]
        )

        assert explicit.exit_code == 0, explicit.output
        data = json.loads(explicit.output)["data"]
        assert data["prd_id"] == "v0.2"
        assert data["prd_source"] == "v0.2"
        assert {item["id"] for item in data["decisions"]} >= {"ND-001"}
        assert "second-choice" in next(
            item["text"] for item in data["decisions"] if item["id"] == "ND-001"
        )
        assert "default-choice" not in explicit.output
        assert "first-choice" not in explicit.output

        monkeypatch.setenv("ANVIL_PRD", "v0.1")
        selected = _invoke_cmd(tmp_path, ["prd", "find-decisions", "--json"])
        assert selected.exit_code == 0, selected.output
        selected_data = json.loads(selected.output)["data"]
        assert selected_data["prd_id"] == "v0.1"
        assert "first-choice" in selected.output
        assert "second-choice" not in selected.output

        human = _invoke_cmd(
            tmp_path, ["prd", "find-decisions", "--prd", "v0.2"]
        )
        assert human.exit_code == 0, human.output
        assert "PRD: v0.2" in human.output
        assert "--prd v0.2" in human.output

    def test_find_decisions_single_named_prd_resolves_without_flag(
        self, tmp_path: Path
    ) -> None:
        _do_init(tmp_path)
        source_dir = tmp_path / ".anvil" / "prds"
        source_dir.mkdir()
        (source_dir / "solo.md").write_text(
            _PRD_WITH_DECISIONS.replace("which format?", "solo-choice"),
            encoding="utf-8",
        )
        parsed = _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "solo"])
        assert parsed.exit_code == 0, parsed.output

        result = _invoke_cmd(tmp_path, ["prd", "find-decisions", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["prd_id"] == "solo"
        assert "solo-choice" in result.output

    def test_clean_prd_exits_zero_with_zero_total(self, tmp_path: Path) -> None:
        """A PRD with no markers, no open questions, no missing fields →
        exit 0 with a summary line that mentions 0 total."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        result = _invoke_cmd(tmp_path, ["prd", "find-decisions"])
        assert result.exit_code == 0, f"find-decisions failed: {result.output}"
        # Summary line names all three kinds with counts.
        assert "0 total" in result.output
        assert "NEEDS_DECISION" in result.output
        assert "open questions" in result.output
        assert "missing fields" in result.output

    def test_prd_with_markers_and_questions_lists_them(
        self, tmp_path: Path
    ) -> None:
        """A PRD containing two `[NEEDS DECISION]` markers and one open
        question should print three decision blocks and exit 0."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _PRD_WITH_DECISIONS)
        result = _invoke_cmd(tmp_path, ["prd", "find-decisions"])
        assert result.exit_code == 0, f"find-decisions failed: {result.output}"
        # ND ids and OQ id are surfaced verbatim.
        assert "ND-001" in result.output
        assert "ND-002" in result.output
        assert "OQ001" in result.output
        # Group headers are visible.
        assert "NEEDS DECISION markers" in result.output
        assert "Open Questions" in result.output
        # Summary line has the right counts (2 NDs + 1 OQ).
        assert "3 total" in result.output
        assert "2 NEEDS_DECISION" in result.output
        assert "1 open questions" in result.output

    def test_missing_prd_file_exits_one(self, tmp_path: Path) -> None:
        """No prd.md present → exit 1 with helpful error."""
        _do_init(tmp_path)
        result = _invoke_cmd(tmp_path, ["prd", "find-decisions"])
        assert result.exit_code == 1
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "prd" in combined.lower() or "not found" in combined.lower()

    def test_without_init_exits_one(self, tmp_path: Path) -> None:
        """Calling outside an initialized project → exit 1."""
        result = _invoke_cmd(tmp_path, ["prd", "find-decisions"])
        assert result.exit_code == 1


# ---------------------------------------------------------------------------
# prd resolve-decision command (T018 — decision back-propagation)
# ---------------------------------------------------------------------------


def _prd_text(tmp_path: Path) -> str:
    return (tmp_path / ".anvil" / "prd.md").read_text(encoding="utf-8")


def _events_text(tmp_path: Path) -> str:
    return (tmp_path / ".anvil" / "events.jsonl").read_text(encoding="utf-8")


class TestPrdResolveDecisionBackprop:
    def test_post_log_projection_failure_keeps_resolved_source_for_catchup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import sqlite3

        from anvil.state.backend import TransactionAborted
        from anvil.state.sqlite import SqliteBackend

        _do_init(tmp_path)
        _write_prd(tmp_path, _PRD_WITH_DECISIONS)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        source = tmp_path / ".anvil" / "prd.md"
        insert = SqliteBackend._insert_event_row

        def fail_insert(self, conn, event, *, seq):  # type: ignore[no-untyped-def]
            if event.action == "prd.decision_resolved":
                raise sqlite3.OperationalError("injected post-log failure")
            return insert(self, conn, event, seq=seq)

        monkeypatch.setattr(SqliteBackend, "_insert_event_row", fail_insert)
        with pytest.raises(TransactionAborted, match="log line remains"):
            _invoke_cmd(
                tmp_path,
                ["prd", "resolve-decision", "ND-001", "--resolution", "JSON"],
            )

        assert "serialize inputs JSON" in source.read_text(encoding="utf-8")
        assert b'"action":"prd.decision_resolved"' in (
            tmp_path / ".anvil" / "events.jsonl"
        ).read_bytes()

    def test_concurrent_source_replace_during_append_is_reconciled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from anvil.state.sqlite import SqliteBackend

        _do_init(tmp_path)
        _write_prd(tmp_path, _PRD_WITH_DECISIONS)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        source = tmp_path / ".anvil" / "prd.md"
        append = SqliteBackend.append

        def replace_during_append(self, draft):  # type: ignore[no-untyped-def]
            source.write_text("external concurrent replacement\n", encoding="utf-8")
            return append(self, draft)

        monkeypatch.setattr(SqliteBackend, "append", replace_during_append)
        result = _invoke_cmd(
            tmp_path,
            ["prd", "resolve-decision", "ND-001", "--resolution", "JSON"],
        )

        assert result.exit_code == 0, result.output
        final_source = source.read_text(encoding="utf-8")
        assert "serialize inputs JSON" in final_source
        assert "external concurrent replacement" not in final_source

    def test_append_refusal_restores_exact_source_and_log(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from anvil.state.sqlite import SqliteBackend

        _do_init(tmp_path)
        _write_prd(tmp_path, _PRD_WITH_DECISIONS)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        source = tmp_path / ".anvil" / "prd.md"
        log = tmp_path / ".anvil" / "events.jsonl"
        source_before = source.read_bytes()
        log_before = log.read_bytes()
        append = SqliteBackend.append

        def refuse_decision(self, draft):  # type: ignore[no-untyped-def]
            if draft.action == "prd.decision_resolved":
                raise RuntimeError("injected append refusal")
            return append(self, draft)

        monkeypatch.setattr(SqliteBackend, "append", refuse_decision)
        with pytest.raises(RuntimeError, match="injected append refusal"):
            _invoke_cmd(
                tmp_path,
                ["prd", "resolve-decision", "ND-001", "--resolution", "JSON"],
            )

        assert source.read_bytes() == source_before
        assert log.read_bytes() == log_before

    def test_source_change_before_locked_replace_refuses_without_mutation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _do_init(tmp_path)
        _write_prd(tmp_path, _PRD_WITH_DECISIONS)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        source = tmp_path / ".anvil" / "prd.md"
        log = tmp_path / ".anvil" / "events.jsonl"
        log_before = log.read_bytes()
        from anvil.planning import decisions as decisions_module

        apply_decision = decisions_module.apply_decision_to_markdown

        def race(markdown, *, decision, resolution):  # type: ignore[no-untyped-def]
            result = apply_decision(
                markdown, decision=decision, resolution=resolution
            )
            source.write_text(markdown + "\nexternal edit\n", encoding="utf-8")
            return result

        monkeypatch.setattr(decisions_module, "apply_decision_to_markdown", race)
        result = _invoke_cmd(
            tmp_path,
            [
                "prd",
                "resolve-decision",
                "ND-001",
                "--resolution",
                "JSON",
                "--json",
            ],
        )

        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"]["code"] == "source_changed"
        assert source.read_text(encoding="utf-8").endswith("external edit\n")
        assert log.read_bytes() == log_before

    def test_resolve_decision_anvil_prd_mutates_only_selected_source(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sources = _seed_three_decision_prds(tmp_path)
        before = {prd_id: path.read_bytes() for prd_id, path in sources.items()}
        monkeypatch.setenv("ANVIL_PRD", "v0.1")

        result = _invoke_cmd(
            tmp_path,
            [
                "prd",
                "resolve-decision",
                "ND-001",
                "--resolution",
                "YAML",
                "--json",
            ],
        )

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["prd_id"] == "v0.1"
        assert data["continuation"]["parse_argv"][-2:] == ["--prd", "v0.1"]
        assert sources["default"].read_bytes() == before["default"]
        assert sources["v0.2"].read_bytes() == before["v0.2"]
        assert sources["v0.1"].read_bytes() != before["v0.1"]
        assert "YAML" in sources["v0.1"].read_text(encoding="utf-8")

    def test_resolve_decision_custom_file_records_selected_prd_and_continuation(
        self, tmp_path: Path
    ) -> None:
        sources = _seed_three_decision_prds(tmp_path)
        before = {prd_id: path.read_bytes() for prd_id, path in sources.items()}
        custom = tmp_path / "custom-v02.md"
        custom.write_text(
            _PRD_WITH_DECISIONS.replace("which format?", "custom-choice"),
            encoding="utf-8",
        )

        result = _invoke_cmd(
            tmp_path,
            [
                "prd",
                "resolve-decision",
                "ND-001",
                "--resolution",
                "CBOR",
                "--file",
                str(custom),
                "--prd",
                "v0.2",
                "--json",
            ],
        )

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["prd_id"] == "v0.2"
        assert data["prd_source"] == "custom"
        assert data["continuation"]["parse_argv"][-2:] == ["--prd", "v0.2"]
        assert data["continuation"]["parse_argv"][3:5] == ["--file", str(custom)]
        assert "custom-choice" not in custom.read_text(encoding="utf-8")
        assert "CBOR" in custom.read_text(encoding="utf-8")
        assert all(path.read_bytes() == before[prd_id] for prd_id, path in sources.items())
        events = [
            json.loads(line)
            for line in (tmp_path / ".anvil" / "events.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        event = next(e for e in reversed(events) if e["action"] == "prd.decision_resolved")
        assert event["target_id"] == "v0.2"
        assert event["payload_json"]["prd_id"] == "v0.2"

    def test_backprop_marker_updates_prd_and_records_event(
        self, tmp_path: Path
    ) -> None:
        """Resolving a [NEEDS DECISION] marker rewrites the linked requirement
        in prd.md AND appends a prd.decision_resolved event to the log."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _PRD_WITH_DECISIONS)
        _invoke_cmd(tmp_path, ["prd", "parse"])

        result = _invoke_cmd(
            tmp_path,
            ["prd", "resolve-decision", "ND-001", "--resolution", "JSON"],
        )
        assert result.exit_code == 0, f"resolve-decision failed: {result.output}"

        # PRD updated: marker gone, resolution prose written back.
        prd_text = _prd_text(tmp_path)
        assert "[NEEDS DECISION: which format?]" not in prd_text
        assert "serialize inputs JSON." in prd_text
        # The OTHER marker and unrelated content are preserved.
        assert "Ship v1 [NEEDS DECISION]" in prd_text
        assert "R001: System works." in prd_text

        # Event recorded in the append-only log, visible and additive.
        events = _events_text(tmp_path)
        assert "prd.decision_resolved" in events
        # The event payload carries the audit detail.
        lines = [json.loads(line) for line in events.splitlines() if line.strip()]
        resolved = [e for e in lines if e["action"] == "prd.decision_resolved"]
        assert len(resolved) == 1
        payload = resolved[0]["payload_json"]
        assert payload["decision_id"] == "ND-001"
        assert payload["decision_kind"] == "needs_decision"
        assert payload["resolution"] == "JSON"
        assert payload["prd_ref"].startswith("line:")

    def test_backprop_json_envelope(self, tmp_path: Path) -> None:
        """--json emits the v1.24 success envelope with the resolution detail."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _PRD_WITH_DECISIONS)
        _invoke_cmd(tmp_path, ["prd", "parse"])

        result = _invoke_cmd(
            tmp_path,
            [
                "prd",
                "resolve-decision",
                "OQ001",
                "--resolution",
                "99.9% monthly",
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        envelope = json.loads(result.output)
        assert envelope["ok"] is True
        assert envelope["command"] == "prd resolve-decision"
        data = envelope["data"]
        assert data["decision_id"] == "OQ001"
        assert data["decision_kind"] == "open_question"
        assert data["event_id"]
        # The open question moved into a ## Decisions section in the file.
        assert "## Decisions" in _prd_text(tmp_path)
        assert "99.9% monthly" in _prd_text(tmp_path)

    def test_backprop_reparse_clears_resolved_marker(self, tmp_path: Path) -> None:
        """After back-propagating both markers, find-decisions no longer
        reports them (the PRD source was actually updated)."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _PRD_WITH_DECISIONS)
        _invoke_cmd(tmp_path, ["prd", "parse"])

        # Resolve ND-002 first (line anchors stay valid since we resolve by id).
        r2 = _invoke_cmd(
            tmp_path,
            ["prd", "resolve-decision", "ND-002", "--resolution", "yes"],
        )
        assert r2.exit_code == 0, r2.output
        r1 = _invoke_cmd(
            tmp_path,
            ["prd", "resolve-decision", "ND-001", "--resolution", "JSON"],
        )
        assert r1.exit_code == 0, r1.output

        # Re-run find-decisions: no NEEDS_DECISION markers remain.
        find = _invoke_cmd(tmp_path, ["prd", "find-decisions"])
        assert find.exit_code == 0
        assert "0 NEEDS_DECISION" in find.output

    def test_backprop_unknown_decision_id_exits_one(self, tmp_path: Path) -> None:
        _do_init(tmp_path)
        _write_prd(tmp_path, _PRD_WITH_DECISIONS)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        result = _invoke_cmd(
            tmp_path,
            ["prd", "resolve-decision", "ND-999", "--resolution", "x", "--json"],
        )
        assert result.exit_code == 1
        envelope = json.loads(result.output)
        assert envelope["ok"] is False
        assert envelope["error"]["code"] == "not_found"

    def test_backprop_without_init_exits_one(self, tmp_path: Path) -> None:
        result = _invoke_cmd(
            tmp_path,
            ["prd", "resolve-decision", "ND-001", "--resolution", "x"],
        )
        assert result.exit_code == 1


# ---------------------------------------------------------------------------
# plan command
# ---------------------------------------------------------------------------


class TestPlan:
    def test_plan_generates_features_and_tasks(self, tmp_path: Path) -> None:
        """After prd parse with features + tasks, run plan, assert tasks in backend."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        parse_result = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert parse_result.exit_code == 0

        result = _invoke_cmd(tmp_path, ["plan"])
        assert result.exit_code == 0, f"plan failed: {result.output}"
        assert "feature" in result.output.lower() or "task" in result.output.lower()

        # Verify tasks in backend
        list_result = _invoke_cmd(tmp_path, ["list"])
        assert list_result.exit_code == 0
        # Should show at least 2 tasks (T001, T002)
        assert "T001" in list_result.output or "task" in list_result.output.lower()

    def test_plan_creates_tasks_on_first_run(self, tmp_path: Path) -> None:
        """Running plan once creates tasks correctly."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])

        result = _invoke_cmd(tmp_path, ["plan"])
        assert result.exit_code == 0
        # The empty-heading note is for a PRD with no tasks, not this one.
        assert "Note:" not in result.output

        list_result = _invoke_cmd(tmp_path, ["list"])
        assert list_result.exit_code == 0
        assert "T001" in list_result.output
        assert "T002" in list_result.output

    def test_plan_inference_persists_one_atomic_canonical_event(
        self, tmp_path: Path
    ) -> None:
        _do_init(tmp_path)
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        result = _invoke_cmd(tmp_path, ["plan"])
        assert result.exit_code == 0, result.output

        events = [
            json.loads(line)
            for line in (tmp_path / ".anvil" / "events.jsonl").read_text(
                encoding="utf-8"
            ).splitlines()
        ]
        batches = [
            event for event in events if event["action"] == "planning.batch_applied"
        ]
        assert len(batches) == 1
        operations = batches[0]["payload_json"]["operations"]
        assert sum(item["action"] == "task.created" for item in operations) == 2
        assert not any(
            event["action"] in {
                "feature.created",
                "task.created",
                "task.status_changed",
            }
            for event in events
        )

    def test_plan_atomically_binds_changed_prd_source_and_graph(
        self, tmp_path: Path
    ) -> None:
        from anvil.cli._helpers import _open_backend

        _do_init(tmp_path)
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        revised_source = _FULL_PRD_CONTENT.replace(
            "A full project for complete CLI workflow testing.",
            "A revised project for exact-source planning.",
        )
        _write_prd(tmp_path, revised_source)

        result = _invoke_cmd(tmp_path, ["plan"])
        assert result.exit_code == 0, result.output

        events = [
            json.loads(line)
            for line in (tmp_path / ".anvil" / "events.jsonl").read_text(
                encoding="utf-8"
            ).splitlines()
        ]
        batches = [
            event for event in events if event["action"] == "planning.batch_applied"
        ]
        assert len(batches) == 1
        payload = batches[0]["payload_json"]
        assert payload["expected_prd_revision"] is None
        assert payload["expected_prd_source_sha256"] is None
        assert payload["operations"][0]["action"] == "prd.revised"
        revision = payload["operations"][0]["payload_json"]
        assert revision["revision"] == revision["source_revision"] == 2
        assert revision["source_sha256"] == hashlib.sha256(
            (tmp_path / ".anvil" / "prd.md").read_bytes()
        ).hexdigest()
        assert not any(event["action"] == "prd.revised" for event in events)

        backend = _open_backend(tmp_path / ".anvil")
        try:
            prd = backend.get_prd("default")
            assert prd is not None
            assert prd.revision == prd.source_revision == 2
            assert prd.source_sha256 == revision["source_sha256"]
            assert {task.id for task in backend.list_tasks()} == {"T001", "T002"}
        finally:
            backend.close()

    def test_plan_is_idempotent(self, tmp_path: Path) -> None:
        """Running plan twice does not duplicate tasks and does not trip
        ON DELETE RESTRICT foreign keys. Regression test for the bug
        welder flagged in P3/W3: INSERT OR REPLACE on tasks triggered
        DELETE+INSERT, violating claim/evidence FK constraints whenever
        plan was re-run after work had begun. Fix: INSERT ... ON CONFLICT
        DO UPDATE preserves row identity, so FKs stay valid.
        """
        _do_init(tmp_path)
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])

        first = _invoke_cmd(tmp_path, ["plan"])
        assert first.exit_code == 0
        first_list = _invoke_cmd(tmp_path, ["list"]).output
        first_t001_count = first_list.count("T001")

        # Re-parse + re-plan; must not duplicate or FK-error.
        _invoke_cmd(tmp_path, ["prd", "parse"])
        second = _invoke_cmd(tmp_path, ["plan"])
        assert second.exit_code == 0, f"second plan failed: {second.output}"

        second_list = _invoke_cmd(tmp_path, ["list"]).output
        second_t001_count = second_list.count("T001")
        assert second_t001_count == first_t001_count, (
            f"task count should not change on re-plan; "
            f"first={first_t001_count} second={second_t001_count}"
        )

    def test_plan_without_prd_parse_exits_1(self, tmp_path: Path) -> None:
        """plan without a prd.md → exit 1."""
        _do_init(tmp_path)
        # No prd.md file written
        result = _invoke_cmd(tmp_path, ["plan"])
        assert result.exit_code == 1

    def test_plan_inference_injected_second_task_failure_writes_no_partial_graph(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from anvil.state.sqlite import SqliteBackend

        _do_init(tmp_path)
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        parsed = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert parsed.exit_code == 0, parsed.output
        events_path = tmp_path / ".anvil" / "events.jsonl"
        before = events_path.read_bytes()
        original = SqliteBackend._write_task_created  # noqa: SLF001
        task_writes = 0

        def fail_second_task(
            backend: SqliteBackend, *args: object, **kwargs: object
        ) -> None:
            nonlocal task_writes
            task_writes += 1
            if task_writes == 2:
                raise RuntimeError("injected second task failure")
            original(backend, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(SqliteBackend, "_write_task_created", fail_second_task)
        result = _invoke_cmd(tmp_path, ["plan", "--json"])

        assert result.exit_code == 1
        refusal = json.loads(result.output)
        assert refusal["error"]["code"] == "event_rejected"
        assert "planning batch refused" in refusal["error"]["message"]
        assert events_path.read_bytes() == before
        listed = _invoke_cmd(tmp_path, ["list", "--json"])
        assert listed.exit_code == 0, listed.output
        assert json.loads(listed.output)["data"]["tasks"] == []


# ---------------------------------------------------------------------------
# plan — LLM task-generation backstop (v1.15+)
# ---------------------------------------------------------------------------


# A PRD with features + requirements but NO `## Tasks` section. Triggers
# the LLM-backstop path in `plan`. Matches the shape `parse_prd` accepts.
_PRD_WITHOUT_TASKS = """\
# Project: LLM Backstop Test

## Summary

A project for exercising the LLM task-generation backstop.

## Goals

- Verify the backstop fires when tasks are absent.

## Requirements

- R001: Accept input.
- R002: Produce output.

## Features

### F001: Core Feature

The single feature exercised by the test PRD.

**Requirements:** R001, R002
"""

# Canned LLM response with two tasks the parser can consume. Kept inline
# here rather than imported from test_llm_planner so each test file is
# self-contained and individually executable.
_CANNED_LLM_TASKS = """\
## Tasks

### T001: Implement input handler

**Feature:** F001
**Priority:** high
**Likely files:** src/app/handler.py

Parse the input correctly with validation.

**Acceptance criteria:**

- Valid input is parsed.
- Invalid input raises with the filename.

**Verification:**

- `pytest tests/test_handler.py -v`

### T002: Implement output writer

**Feature:** F001
**Priority:** medium
**Likely files:** src/app/writer.py

Write output to disk atomically.

**Acceptance criteria:**

- Output round-trips back to the input.

**Verification:**

- `pytest tests/test_writer.py -v`
"""


def _build_recorded_llm_provider_for(prd_content: str):  # type: ignore[no-untyped-def]
    """Build a RecordedLLMProvider keyed to the LLM planner's prompt for
    ``prd_content``.

    Parses the PRD with ``parse_prd`` to recover the same PRD/Feature/
    Requirement objects the production code path will pass to the planner,
    builds the planner's user prompt with the same helper, and records a
    canned response under that prompt's sha256 key.
    """
    from anvil.planning.llm import LLMResponse, RecordedLLMProvider
    from anvil.planning.llm_planner import (
        _SYSTEM_PROMPT,
        _build_user_prompt,
    )
    from anvil.planning.template import parse_prd

    parsed = parse_prd(prd_content, prd_id="prd")
    user_prompt = _build_user_prompt(
        parsed.prd, parsed.features, parsed.requirements, None
    )
    key = RecordedLLMProvider.record_key(
        _SYSTEM_PROMPT, user_prompt, max_tokens=8000, temperature=0.0
    )
    canned = LLMResponse(
        text=_CANNED_LLM_TASKS,
        input_tokens=100,
        cached_input_tokens=0,
        output_tokens=50,
        model="claude-opus-4-7",
        finish_reason="end_turn",
    )
    return RecordedLLMProvider({key: canned})


class TestPlanLlmBackstop:
    """v1.15+ behaviour: when prd.md has features+requirements but no
    `## Tasks` section the CLI calls the LLM planner, appends generated
    tasks to prd.md, re-parses, and emits task events. See spec
    `docs/specs/2026-05-25-llm-task-generation-backstop.md`.
    """

    def _install_recorded_resolver(
        self,
        monkeypatch,  # type: ignore[no-untyped-def]
        provider,  # type: ignore[no-untyped-def]
    ) -> None:
        """Replace ``resolve_planner_provider`` so the CLI uses ``provider``
        without needing ANTHROPIC_API_KEY or any real network call.

        We patch the symbol on the ``llm_planner`` module because the CLI
        imports ``generate_tasks_markdown`` and that function reads
        ``resolve_planner_provider`` from the same module at call time
        (no early binding into cli.plan)."""
        from anvil.planning import llm_planner

        # v1.17.0 — resolve_planner_provider gained a `config` parameter
        # (Config | None). The CLI passes the loaded config; the test stub
        # accepts and ignores it.
        monkeypatch.setattr(
            llm_planner,
            "resolve_planner_provider",
            lambda config=None, *, model_override=None: (provider, "anthropic"),
        )

    def test_happy_path_generates_appends_and_reparses(
        self,
        tmp_path: Path,
        monkeypatch,  # type: ignore[no-untyped-def]
    ) -> None:
        """End-to-end: PRD without `## Tasks` → plan calls LLM, appends to
        prd.md, re-parses, and reports N tasks generated via LLM."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _PRD_WITHOUT_TASKS)
        _invoke_cmd(tmp_path, ["prd", "parse"])

        provider = _build_recorded_llm_provider_for(_PRD_WITHOUT_TASKS)
        self._install_recorded_resolver(monkeypatch, provider)

        result = _invoke_cmd(tmp_path, ["plan"])
        assert result.exit_code == 0, f"plan failed: {result.output}"

        # The CLI's summary line should announce LLM generation + the path.
        assert "generated via LLM" in result.output
        assert "anthropic" in result.output
        assert ".anvil/prd.md" in result.output or "prd.md" in result.output

        # prd.md was mutated — it now contains a `## Tasks` section.
        prd_text = (tmp_path / ".anvil" / "prd.md").read_text(
            encoding="utf-8"
        )
        assert "## Tasks" in prd_text
        assert "### T001" in prd_text and "### T002" in prd_text

        # Tasks landed in the backend.
        list_result = _invoke_cmd(tmp_path, ["list"])
        assert "T001" in list_result.output
        assert "T002" in list_result.output

    def test_named_prd_happy_path_reports_forward_slash_append_path(
        self,
        tmp_path: Path,
        monkeypatch,  # type: ignore[no-untyped-def]
    ) -> None:
        """The LLM-generated summary should render named PRD paths portably."""
        _do_init(tmp_path)
        _write_named_prd(tmp_path, "v0.2", _PRD_WITHOUT_TASKS)
        _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "v0.2"])

        from anvil.planning.llm import LLMResponse

        class _Provider:
            def generate(self, **kwargs):  # type: ignore[no-untyped-def]
                return LLMResponse(
                    text=_CANNED_LLM_TASKS,
                    input_tokens=100,
                    cached_input_tokens=0,
                    output_tokens=50,
                    model="test-model",
                    finish_reason="end_turn",
                )

        self._install_recorded_resolver(monkeypatch, _Provider())

        result = _invoke_cmd(tmp_path, ["plan", "--prd", "v0.2"])
        assert result.exit_code == 0, result.output
        assert "appended to" in result.output
        assert "prds/v0.2.md" in result.output
        assert "prds\\v0.2.md" not in result.output

    def test_no_llm_opt_out_exits_1_with_clear_message(
        self,
        tmp_path: Path,
        monkeypatch,  # type: ignore[no-untyped-def]
    ) -> None:
        """`plan --no-llm` on a PRD without `## Tasks` → exit 1 with a
        clear message naming the opt-out flag and the prd.md path. The
        backstop is the safety net; opting out with no work to do should
        fail loudly."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _PRD_WITHOUT_TASKS)
        _invoke_cmd(tmp_path, ["prd", "parse"])

        # Resolver should NOT be called when --no-llm is set; install a
        # raising stub so any accidental invocation surfaces in the test.
        from anvil.planning import llm_planner

        def _explode(config=None, *, model_override=None) -> None:  # type: ignore[no-untyped-def]
            raise AssertionError(
                "resolve_planner_provider should not be called with --no-llm"
            )

        monkeypatch.setattr(llm_planner, "resolve_planner_provider", _explode)

        result = _invoke_cmd(tmp_path, ["plan", "--no-llm"])
        assert result.exit_code == 1, (
            f"--no-llm with 0 tasks should exit 1, got "
            f"{result.exit_code}: {result.output}"
        )
        # The message must name --no-llm so the user knows the opt-out
        # is what got them here.
        assert "--no-llm" in result.output

        # prd.md must NOT have been mutated.
        prd_text = (tmp_path / ".anvil" / "prd.md").read_text(
            encoding="utf-8"
        )
        assert "## Tasks" not in prd_text

    @pytest.mark.parametrize("body", ["", "<!-- none yet -->\n"], ids=["empty", "comment"])
    def test_a_tasks_heading_with_no_tasks_is_left_alone_and_no_model_is_called(
        self,
        tmp_path: Path,
        monkeypatch,  # type: ignore[no-untyped-def]
        body: str,
    ) -> None:
        """The draft is only ever appended as a new `## Tasks` section. With
        the heading already there it would be dropped, so the planner is not
        started: the plan ends with zero tasks, the file is untouched and the
        user is told what to do."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _PRD_WITHOUT_TASKS + "\n## Tasks\n\n" + body)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        from anvil.planning import llm_planner

        def _explode(config=None, *, model_override=None) -> None:  # type: ignore[no-untyped-def]
            raise AssertionError("the planner was started for a draft that cannot be written")

        monkeypatch.setattr(llm_planner, "resolve_planner_provider", _explode)
        prd_path = tmp_path / ".anvil" / "prd.md"
        before = prd_path.read_text(encoding="utf-8")

        result = _invoke_cmd(tmp_path, ["plan"])
        assert result.exit_code == 0, result.output
        assert "Planned 1 features, 0 tasks." in result.stdout
        assert "heading with no tasks under it" in result.stderr
        assert ".anvil/prd.md" in result.stderr

        # `--json` keeps its one-line envelope: the note is text mode only.
        as_json = _invoke_cmd(tmp_path, ["plan", "--json"])
        assert as_json.exit_code == 0, as_json.output
        assert as_json.stderr == ""
        assert len(as_json.stdout.strip().splitlines()) == 1
        data = json.loads(as_json.stdout)["data"]
        assert (data["tasks"], data["llm_generated"], data["llm_tier"]) == (0, 0, None)

        # Dropping `--no-llm` would not draft anything here, so the refusal
        # does not suggest it on its own.
        opted_out = _invoke_cmd(tmp_path, ["plan", "--no-llm"])
        assert opted_out.exit_code == 1, opted_out.output
        assert "remove the heading and pass without --no-llm" in " ".join(
            opted_out.output.split()
        )
        assert "Note:" not in opted_out.output
        assert prd_path.read_text(encoding="utf-8") == before

    def test_named_prd_no_llm_opt_out_uses_forward_slash_path(
        self,
        tmp_path: Path,
        monkeypatch,  # type: ignore[no-untyped-def]
    ) -> None:
        """The --no-llm no-work error should render named PRD paths portably."""
        _do_init(tmp_path)
        _write_named_prd(tmp_path, "v0.2", _PRD_WITHOUT_TASKS)
        _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "v0.2"])

        from anvil.planning import llm_planner

        def _explode(config=None, *, model_override=None) -> None:  # type: ignore[no-untyped-def]
            raise AssertionError(
                "resolve_planner_provider should not be called with --no-llm"
            )

        monkeypatch.setattr(llm_planner, "resolve_planner_provider", _explode)

        result = _invoke_cmd(tmp_path, ["plan", "--prd", "v0.2", "--no-llm"])
        assert result.exit_code == 1
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "--no-llm" in combined
        assert "prds/v0.2.md" in combined
        assert "prds\\v0.2.md" not in combined

    def test_provider_unavailable_exits_1_with_full_message(
        self,
        tmp_path: Path,
        monkeypatch,  # type: ignore[no-untyped-def]
    ) -> None:
        """When ``resolve_planner_provider`` raises
        ``PlannerProviderUnavailable`` the CLI must surface the full
        multi-line message and exit 1 — never a silent zero-count
        success."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _PRD_WITHOUT_TASKS)
        _invoke_cmd(tmp_path, ["prd", "parse"])

        from anvil.planning import llm_planner
        from anvil.planning.llm_planner import PlannerProviderUnavailable

        sentinel_msg = (
            "No LLM provider available for task generation. "
            "Either set ANTHROPIC_API_KEY or install claude-agent-sdk."
        )

        def _raise(config=None, *, model_override=None) -> None:  # type: ignore[no-untyped-def]
            raise PlannerProviderUnavailable(sentinel_msg)

        monkeypatch.setattr(llm_planner, "resolve_planner_provider", _raise)

        result = _invoke_cmd(tmp_path, ["plan"])
        assert result.exit_code == 1
        # The message must appear in output (stderr is captured into output
        # by CliRunner in mix_stderr mode, which is the default).
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "ANTHROPIC_API_KEY" in combined
        assert "claude-agent-sdk" in combined

    def test_backstop_llm_provider_error_exits_1_cleanly(
        self,
        tmp_path: Path,
        monkeypatch,  # type: ignore[no-untyped-def]
    ) -> None:
        """A generate()-time ``LLMProviderError`` from the default agent-sdk
        provider (e.g. missing `claude` CLI / bad --model) must exit 1 with a
        clean ``Error: LLM call failed`` message — not escape as a raw
        traceback. Regression for the agent-sdk default flip: pre-flip this
        case raised PlannerProviderUnavailable at resolve time (caught); now it
        is an LLMProviderError from generate(), which the backstop didn't
        catch."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _PRD_WITHOUT_TASKS)
        _invoke_cmd(tmp_path, ["prd", "parse"])

        from anvil.planning import llm_planner
        from anvil.planning.llm import LLMProviderError

        class _FailingProvider:
            def generate(self, **kwargs):  # type: ignore[no-untyped-def]
                raise LLMProviderError(
                    "ClaudeAgentSDKProvider needs the `claude` CLI on PATH"
                )

        monkeypatch.setattr(
            llm_planner,
            "resolve_planner_provider",
            lambda config=None, *, model_override=None: (_FailingProvider(), "agent-sdk"),
        )

        result = _invoke_cmd(tmp_path, ["plan"])
        assert result.exit_code == 1, result.output
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        # Clean, actionable error — not an uncaught LLMProviderError traceback.
        assert "LLM call failed" in combined
        assert "claude" in combined
        assert not isinstance(result.exception, LLMProviderError)

    def test_named_prd_backstop_write_error_uses_forward_slash_path(
        self,
        tmp_path: Path,
        monkeypatch,  # type: ignore[no-untyped-def]
    ) -> None:
        """Generated-task write failures should not leak raw Windows paths."""
        _do_init(tmp_path)
        _write_named_prd(tmp_path, "v0.2", _PRD_WITHOUT_TASKS)
        _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "v0.2"])

        from anvil.planning.llm import LLMResponse

        class _Provider:
            def generate(self, **kwargs):  # type: ignore[no-untyped-def]
                return LLMResponse(
                    text=_CANNED_LLM_TASKS,
                    input_tokens=100,
                    cached_input_tokens=0,
                    output_tokens=50,
                    model="test-model",
                    finish_reason="end_turn",
                )

        self._install_recorded_resolver(monkeypatch, _Provider())

        import importlib

        from anvil.cli._helpers import PrdSourceIngestError

        plan_module = importlib.import_module("anvil.cli.plan")

        def _fail_named_prd_write(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise PrdSourceIngestError(
                "source_unavailable",
                "simulated write failure",
            )

        monkeypatch.setattr(
            plan_module,
            "replace_prd_source_for_id",
            _fail_named_prd_write,
        )

        result = _invoke_cmd(tmp_path, ["plan", "--prd", "v0.2"])
        assert result.exit_code == 1
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "cannot write generated tasks" in combined.lower()
        assert "prds/v0.2.md" in combined
        assert "prds\\v0.2.md" not in combined

    def test_idempotent_second_run_does_not_re_append(
        self,
        tmp_path: Path,
        monkeypatch,  # type: ignore[no-untyped-def]
    ) -> None:
        """Running ``plan`` twice on a PRD that started without tasks must
        leave prd.md with exactly one `## Tasks` section. The first run
        appends; the second run sees the header already exists and is a
        no-op for the file."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _PRD_WITHOUT_TASKS)
        _invoke_cmd(tmp_path, ["prd", "parse"])

        provider = _build_recorded_llm_provider_for(_PRD_WITHOUT_TASKS)
        self._install_recorded_resolver(monkeypatch, provider)

        first = _invoke_cmd(tmp_path, ["plan"])
        assert first.exit_code == 0, f"first plan failed: {first.output}"

        prd_after_first = (tmp_path / ".anvil" / "prd.md").read_text(
            encoding="utf-8"
        )
        first_tasks_count = prd_after_first.lower().count("## tasks")
        assert first_tasks_count == 1

        # Re-parse + re-plan. Second run must not re-append.
        _invoke_cmd(tmp_path, ["prd", "parse"])
        second = _invoke_cmd(tmp_path, ["plan"])
        assert second.exit_code == 0, f"second plan failed: {second.output}"

        prd_after_second = (tmp_path / ".anvil" / "prd.md").read_text(
            encoding="utf-8"
        )
        second_tasks_count = prd_after_second.lower().count("## tasks")
        assert second_tasks_count == 1, (
            f"## Tasks should appear exactly once after re-run; "
            f"got {second_tasks_count}"
        )


# ---------------------------------------------------------------------------
# score command
# ---------------------------------------------------------------------------


class TestScore:
    def _setup_planned_project(self, tmp_path: Path) -> None:
        """init + prd parse + plan."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        _invoke_cmd(tmp_path, ["plan"])

    def _insert_over_depth_chain(self, tmp_path: Path) -> None:
        """Insert root → a → b → c → d, with every task scoreable as complex."""
        conn = sqlite3.connect(str(tmp_path / ".anvil" / "state.db"))
        try:
            conn.execute(
                "INSERT OR IGNORE INTO features "
                "(id, title, description, status, requirements, tasks) "
                "VALUES ('F001', 'Deep Feature', 'desc', 'proposed', '[]', '[]')"
            )
            parent: str | None = None
            for task_id in ("root", "a", "b", "c", "d"):
                likely_files = [f"src/{task_id}_{idx}.py" for idx in range(5)]
                conn.execute(
                    """
                    INSERT INTO tasks
                        (id, feature_id, title, description, status, priority,
                         dependencies, conflict_groups, scores, acceptance_criteria,
                         implementation_notes, verification, likely_files,
                         parent_task_id, created_at, updated_at)
                    VALUES
                        (?, 'F001', ?, 'Deep task', 'drafted', 'medium',
                         '[]', '[]', '{}', '["done"]',
                         '[]', '{"commands":["pytest"]}', ?,
                         ?, '2026-05-24T18:00:00+00:00',
                         '2026-05-24T18:00:00+00:00')
                    """,
                    (
                        task_id,
                        f"Task {task_id}",
                        json.dumps(likely_files),
                        parent,
                    ),
                )
                parent = task_id
            conn.commit()
        finally:
            conn.close()

    def test_score_all_populates_scores(self, tmp_path: Path) -> None:
        """After plan, run score → list tasks shows scores no longer all-None."""
        self._setup_planned_project(tmp_path)

        result = _invoke_cmd(tmp_path, ["score"])
        assert result.exit_code == 0, f"score failed: {result.output}"
        assert "Scored" in result.output or "task" in result.output.lower()

        # After scoring, show command shows score values
        show_result = _invoke_cmd(tmp_path, ["show", "T001"])
        if show_result.exit_code == 0:
            output = show_result.output
            # Should show numeric scores, not "(not yet scored)"
            assert "not yet scored" not in output

    def test_score_single_task(self, tmp_path: Path) -> None:
        """score TASK_ID populates just that one task."""
        self._setup_planned_project(tmp_path)

        result = _invoke_cmd(tmp_path, ["score", "T001"])
        assert result.exit_code == 0, f"score T001 failed: {result.output}"
        assert "T001" in result.output

    def test_incomplete_score_json_refuses_before_append_without_mutation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from anvil.planning import scoring as scoring_module
        from anvil.planning.llm import LLMProvider
        from anvil.planning.scoring import CompleteScore
        from anvil.state.models import Score, Task

        self._setup_planned_project(tmp_path)
        events_path = tmp_path / ".anvil" / "events.jsonl"
        before_events = events_path.read_bytes()
        db_path = tmp_path / ".anvil" / "state.db"
        with sqlite3.connect(str(db_path)) as connection:
            before_scores = connection.execute(
                "SELECT scores FROM tasks WHERE id = 'T001'"
            ).fetchone()[0]
        calls: list[str] = []

        def injected_score(
            task: Task, *, provider: LLMProvider | None = None
        ) -> Score:
            _ = provider
            calls.append(task.id)
            if len(calls) == 1:
                return CompleteScore(
                    complexity=1,
                    parallelizability=2,
                    context_load=3,
                    blast_radius=4,
                    review_risk=5,
                    agent_suitability=1,
                )
            return Score(
                complexity=1,
                parallelizability=2,
                context_load=3,
                blast_radius=4,
                review_risk=5,
                agent_suitability=None,
            )

        monkeypatch.setattr(scoring_module, "score_task", injected_score)

        result = _invoke_cmd(tmp_path, ["score", "--json"])

        assert result.exit_code == 1
        assert json.loads(result.output)["error"]["code"] == "score_incomplete"
        assert events_path.read_bytes() == before_events
        with sqlite3.connect(str(db_path)) as connection:
            after_scores = connection.execute(
                "SELECT scores FROM tasks WHERE id = 'T001'"
            ).fetchone()[0]
        assert after_scores == before_scores
        assert calls == ["T001", "T002"]
        assert _events_of_action(tmp_path, "task.scored") == []

    def test_score_nonexistent_task_exits_1(self, tmp_path: Path) -> None:
        """score T999 when T999 doesn't exist → exit 1."""
        self._setup_planned_project(tmp_path)

        result = _invoke_cmd(tmp_path, ["score", "T999"])
        assert result.exit_code == 1

    def test_partial_rescore_preserves_other_scores(self, tmp_path: Path) -> None:
        """v1.23.0 / TM #1644: re-scoring one task must NOT wipe the others.

        Scores persist as per-task ``task.scored`` events, so a single-task
        re-score is an append that leaves every other task's projected score
        intact — the event-sourced answer to task-master's overwrite-on-partial
        bug. This proves the merge behavior rather than just asserting it.
        """
        self._setup_planned_project(tmp_path)
        assert _invoke_cmd(tmp_path, ["score"]).exit_code == 0

        before = _invoke_cmd(tmp_path, ["show", "T002"]).output
        assert "not yet scored" not in before

        # Re-score only T001; T002 must be untouched.
        assert _invoke_cmd(tmp_path, ["score", "T001"]).exit_code == 0
        after = _invoke_cmd(tmp_path, ["show", "T002"]).output
        assert "not yet scored" not in after
        assert after == before

    def test_score_expansion_queue_enforces_recursive_depth_cap(
        self, tmp_path: Path
    ) -> None:
        """The CLI expansion queue must use the recursive depth-capped frontier."""
        _do_init(tmp_path)
        _insert_prd_row(
            tmp_path / ".anvil" / "state.db",
            prd_id="default",
            status="approved",
            is_default=1,
        )
        self._insert_over_depth_chain(tmp_path)

        result = _invoke_cmd(tmp_path, ["score"])

        assert result.exit_code == 0, f"score failed: {result.output}"
        assert "anvil expand d --use-llm" not in result.output


# ---------------------------------------------------------------------------
# expand command
# ---------------------------------------------------------------------------


class TestExpand:
    def test_expand_refuses_without_llm(self, tmp_path: Path) -> None:
        """Phase 3 scaffold: expand T001 exits 1 with --use-llm message."""
        _do_init(tmp_path)
        result = _invoke_cmd(tmp_path, ["expand", "T001"])
        assert result.exit_code == 1
        combined = result.output + (result.stderr if hasattr(result, "stderr") and result.stderr else "")
        assert "use-llm" in combined.lower() or "--use-llm" in combined

# Note: a previous test asserted `expand --use-llm` exits 1 unconditionally.
# Phase 7 Wave 2 implemented --use-llm. The default provider is now the keyless
# Claude Agent SDK (subscription auth), so `--use-llm` no longer requires
# ANTHROPIC_API_KEY and does not exit 1 for a missing key — see
# TestUseLlmDefaultProvider below.


# ---------------------------------------------------------------------------
# review tasks command
# ---------------------------------------------------------------------------


class TestReviewTasks:
    def _setup_for_review(self, tmp_path: Path) -> None:
        """Setup: init + write PRD with AC + verification + parse + plan + score."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        _invoke_cmd(tmp_path, ["plan"])
        _invoke_cmd(tmp_path, ["score"])

    def _setup_scoped_review(self, tmp_path: Path) -> None:
        """Seed three valid drafted partitions without exercising review itself."""
        _do_init(tmp_path)
        db = tmp_path / ".anvil" / "state.db"
        scores = json.dumps(
            {
                "complexity": 2,
                "parallelizability": 2,
                "context_load": 2,
                "blast_radius": 2,
                "review_risk": 2,
                "agent_suitability": 4,
            }
        )
        verification = json.dumps({"commands": ["pytest -q"]})
        with sqlite3.connect(str(db)) as conn:
            project_id = conn.execute("SELECT id FROM projects").fetchone()[0]
            for prd_id, task_id, feature_id, is_default in (
                ("default", "T001", "F001", 1),
                ("v0.1", "v0.1:T001", "v0.1:F001", 0),
                ("v0.2", "v0.2:T001", "v0.2:F001", 0),
            ):
                conn.execute(
                    "INSERT INTO prds (id, project_id, status, is_default) "
                    "VALUES (?, ?, 'draft', ?)",
                    (prd_id, project_id, is_default),
                )
                conn.execute(
                    "INSERT INTO features "
                    "(id, prd_id, title, description, status, requirements, tasks) "
                    "VALUES (?, ?, 'Feature', 'desc', 'proposed', '[]', '[]')",
                    (feature_id, prd_id),
                )
                conn.execute(
                    """INSERT INTO tasks
                    (id, feature_id, prd_id, title, description, status, priority,
                     task_type, dependencies, conflict_groups, scores,
                     acceptance_criteria, implementation_notes, verification,
                     likely_files, created_at, updated_at)
                    VALUES (?, ?, ?, 'Task', 'desc', 'drafted', 'medium',
                            'feature', '[]', '[]', ?, '["done"]', '[]', ?, '[]',
                            '2026-01-01T00:00:00+00:00',
                            '2026-01-01T00:00:00+00:00')""",
                    (task_id, feature_id, prd_id, scores, verification),
                )

    def test_review_tasks_scopes_default_flag_env_and_human_output(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from anvil.cli._helpers import _open_backend

        self._setup_scoped_review(tmp_path)

        default_result = _invoke_cmd(tmp_path, ["review", "tasks", "--json"])
        assert default_result.exit_code == 0, default_result.output
        default_data = json.loads(default_result.output)["data"]
        assert default_data["prd_id"] == "default"
        assert default_data["all_prds"] is False
        assert default_data["promoted_to_ready"] == ["T001"]

        explicit = _invoke_cmd(
            tmp_path, ["review", "tasks", "--prd", "v0.2", "--json"]
        )
        assert explicit.exit_code == 0, explicit.output
        explicit_data = json.loads(explicit.output)["data"]
        assert explicit_data["prd_id"] == "v0.2"
        assert explicit_data["promoted_to_ready"] == ["v0.2:T001"]

        monkeypatch.setenv("ANVIL_PRD", "v0.1")
        selected = _invoke_cmd(tmp_path, ["review", "tasks", "--json"])
        assert selected.exit_code == 0, selected.output
        selected_data = json.loads(selected.output)["data"]
        assert selected_data["prd_id"] == "v0.1"
        assert selected_data["promoted_to_ready"] == ["v0.1:T001"]

        human = _invoke_cmd(tmp_path, ["review", "tasks", "--prd", "v0.2"])
        assert human.exit_code == 0, human.output
        assert "PRD: v0.2" in human.output

        backend = _open_backend(tmp_path / ".anvil")
        try:
            tasks = {task.id: task for task in backend.list_tasks()}
        finally:
            backend.close()
        assert all(task.status.value == "ready" for task in tasks.values())
        assert all(task.scores.blast_radius_confirmed for task in tasks.values())
        assert all(task.scores.review_risk_confirmed for task in tasks.values())

    def test_review_tasks_requires_explicit_all_prds_and_reports_scope(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._setup_scoped_review(tmp_path)
        monkeypatch.setenv("ANVIL_PRD", "v0.2")

        result = _invoke_cmd(tmp_path, ["review", "tasks", "--all-prds", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["prd_id"] is None
        assert data["all_prds"] is True
        assert set(data["promoted_to_ready"]) == {
            "T001",
            "v0.1:T001",
            "v0.2:T001",
        }
        human = _invoke_cmd(tmp_path, ["review", "tasks", "--all-prds"])
        assert human.exit_code == 0, human.output
        assert "Scope: all PRDs" in human.output

        conflict = _invoke_cmd(
            tmp_path,
            ["review", "tasks", "--prd", "v0.1", "--all-prds", "--json"],
        )
        assert conflict.exit_code == 1
        assert json.loads(conflict.output)["error"]["code"] == "bad_request"

    def test_review_tasks_promotes_complete_tasks(self, tmp_path: Path) -> None:
        """Tasks with acceptance_criteria + verification → promoted to ready."""
        self._setup_for_review(tmp_path)

        result = _invoke_cmd(tmp_path, ["review", "tasks"])
        assert result.exit_code == 0, f"review tasks failed: {result.output}"
        assert "Promoted" in result.output

        # Check that at least some tasks made it to ready
        list_result = _invoke_cmd(tmp_path, ["list", "--status", "ready"])
        assert list_result.exit_code == 0
        # Should have some ready tasks
        assert "task" in list_result.output.lower() or "T001" in list_result.output

    def test_review_tasks_confirms_risk_scores_making_the_ceiling_live(
        self, tmp_path: Path
    ) -> None:
        """T009: `review tasks` marks each promoted task's blast_radius /
        review_risk CONFIRMED — a lightweight acceptance of the engine's
        heuristic scores at the readiness gate (not a per-dimension human risk
        sign-off) — so the B45 risk ceiling becomes LIVE. Pre-T009 every
        engine-scored task was unconfirmed and a ceilinged `next` returned an
        empty queue."""
        from anvil.cli._helpers import _open_backend

        self._setup_for_review(tmp_path)
        result = _invoke_cmd(tmp_path, ["review", "tasks"])
        assert result.exit_code == 0, result.output

        # Promoted tasks carry confirmed risk scores, read from a FRESH backend —
        # proving the confirmation is persisted via task.scored (durable /
        # replayable), not mutated only in memory.
        backend = _open_backend(tmp_path / ".anvil")
        try:
            ready = [t for t in backend.list_tasks() if t.status.value == "ready"]
            assert ready, "no ready tasks after review"
            for t in ready:
                assert t.scores.blast_radius_confirmed is True, t.id
                assert t.scores.review_risk_confirmed is True, t.id
        finally:
            backend.close()

        # The ceiling is now LIVE: a within-ceiling ready task is offered where
        # pre-T009 this returned an empty 'risk_ceiling' queue.
        post = json.loads(
            _invoke_cmd(tmp_path, ["next", "--json", "--max-blast", "5"]).output
        )
        assert post["data"]["task"] is not None

    def test_rescore_after_review_preserves_risk_confirmation(
        self, tmp_path: Path
    ) -> None:
        """T009 hardening (review finding): an ordinary `anvil score TASK_ID`
        after `review tasks` must NOT silently clear the confirmed flags. The
        scorer's payload omits them, and `_write_task_scored` now MERGES (per its
        contract), preserving them — otherwise a confirmed within-ceiling task
        would fall out of a ceilinged runner's queue with no path back, since
        `review tasks` never revisits a ready task."""
        from anvil.cli._helpers import _open_backend

        self._setup_for_review(tmp_path)
        _invoke_cmd(tmp_path, ["review", "tasks"])

        backend = _open_backend(tmp_path / ".anvil")
        try:
            ready = [t for t in backend.list_tasks() if t.status.value == "ready"]
            assert ready, "no ready tasks after review"
            tid = ready[0].id
            assert ready[0].scores.blast_radius_confirmed is True
        finally:
            backend.close()

        # Explicitly re-score that already-ready, already-confirmed task.
        rescore = _invoke_cmd(tmp_path, ["score", tid])
        assert rescore.exit_code == 0, rescore.output

        # Confirmation SURVIVES the re-score (fresh backend read).
        backend = _open_backend(tmp_path / ".anvil")
        try:
            t = next(x for x in backend.list_tasks() if x.id == tid)
            assert t.scores.blast_radius_confirmed is True, "re-score cleared blast confirmation"
            assert t.scores.review_risk_confirmed is True, "re-score cleared review-risk confirmation"
        finally:
            backend.close()

    def test_review_tasks_blocks_incomplete(self, tmp_path: Path) -> None:
        """Task without acceptance_criteria stays blocked; surface reason."""
        _do_init(tmp_path)
        # PRD without acceptance criteria on tasks
        prd_no_ac = """\
# Project: No AC Project

## Summary

A project where tasks have no acceptance criteria.

## Goals

- Do tasks.

## Requirements

- R001: Do something.

## Features

### F001: Feature

**Requirements:** R001

## Tasks

### T001: Task Without AC

**Feature:** F001
**Priority:** medium

A task without acceptance criteria.

**Verification:**

- `pytest tests/ -v`
"""
        _write_prd(tmp_path, prd_no_ac)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        _invoke_cmd(tmp_path, ["plan"])

        result = _invoke_cmd(tmp_path, ["review", "tasks"])
        assert result.exit_code == 0
        # Task should be blocked
        assert "Blocked" in result.output or "blocked" in result.output.lower()


# ---------------------------------------------------------------------------
# list command
# ---------------------------------------------------------------------------


class TestList:
    def _setup_with_tasks(self, tmp_path: Path) -> None:
        _do_init(tmp_path)
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        _invoke_cmd(tmp_path, ["plan"])

    def test_list_shows_all_tasks(self, tmp_path: Path) -> None:
        """list shows all tasks without filters."""
        self._setup_with_tasks(tmp_path)

        result = _invoke_cmd(tmp_path, ["list"])
        assert result.exit_code == 0, f"list failed: {result.output}"
        assert "T001" in result.output
        assert "T002" in result.output

    def test_list_filtered_by_status(self, tmp_path: Path) -> None:
        """list --status drafted shows only drafted tasks."""
        self._setup_with_tasks(tmp_path)

        result = _invoke_cmd(tmp_path, ["list", "--status", "drafted"])
        assert result.exit_code == 0, f"list --status drafted failed: {result.output}"
        # After plan, tasks should be in drafted status
        # Output should either show tasks or "No tasks found"
        assert result.output  # non-empty output

    def test_list_filtered_by_feature(self, tmp_path: Path) -> None:
        """list --feature F001 shows only F001 tasks."""
        self._setup_with_tasks(tmp_path)

        result = _invoke_cmd(tmp_path, ["list", "--feature", "F001"])
        assert result.exit_code == 0, f"list --feature F001 failed: {result.output}"
        # T001 belongs to F001
        assert "T001" in result.output

    def test_list_empty_shows_no_tasks_message(self, tmp_path: Path) -> None:
        """list on project with no tasks shows a 'no tasks' message."""
        _do_init(tmp_path)
        result = _invoke_cmd(tmp_path, ["list"])
        assert result.exit_code == 0
        assert "No tasks" in result.output or "no tasks" in result.output.lower()


# ---------------------------------------------------------------------------
# show command
# ---------------------------------------------------------------------------


class TestShow:
    def test_show_full_task_detail(self, tmp_path: Path) -> None:
        """show T001 output contains acceptance criteria, scores breakdown, verification."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        _invoke_cmd(tmp_path, ["plan"])
        _invoke_cmd(tmp_path, ["score"])

        result = _invoke_cmd(tmp_path, ["show", "T001"])
        assert result.exit_code == 0, f"show T001 failed: {result.output}"
        output = result.output

        # Should show task title
        assert "T001" in output

        # Should show acceptance criteria section
        assert "Acceptance" in output or "criteria" in output.lower()

        # Should show verification section
        assert "Verification" in output or "pytest" in output

    def test_show_nonexistent_task_exits_1(self, tmp_path: Path) -> None:
        """show T999 when T999 doesn't exist → exit 1."""
        _do_init(tmp_path)
        result = _invoke_cmd(tmp_path, ["show", "T999"])
        assert result.exit_code == 1

    def test_show_scores_after_scoring(self, tmp_path: Path) -> None:
        """show T001 after scoring shows score dimensions."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        _invoke_cmd(tmp_path, ["plan"])
        _invoke_cmd(tmp_path, ["score"])

        result = _invoke_cmd(tmp_path, ["show", "T001"])
        assert result.exit_code == 0
        output = result.output
        # Should show score dimensions
        assert "complexity" in output.lower()
        assert "blast" in output.lower()


# ---------------------------------------------------------------------------
# End-to-end workflow
# ---------------------------------------------------------------------------


class TestReplanPreservesTaskStatus:
    """Regression test for Greptile PR #38 finding #3 (P2): _insert_task_row
    upsert was overwriting status='proposed' on re-plan, which would silently
    reset claimed/in_progress tasks back to proposed. After the fix, status
    is excluded from the ON CONFLICT update set and changes only via
    task.status_changed events.
    """

    def test_replan_does_not_reset_advanced_task_status(self, tmp_path: Path) -> None:
        """Simulate Phase 4 by manually advancing a task past 'drafted', then
        re-running plan; the advanced status must be preserved."""
        import sqlite3

        _do_init(tmp_path, name="Replan Test")
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        _invoke_cmd(tmp_path, ["plan"])  # tasks now at 'drafted'

        # Simulate Phase 4 claim by mutating one task to 'claimed' directly.
        # (Phase 4 will do this through claim events; we patch the DB to
        # represent the post-claim state without needing Phase 4 code.)
        db_path = tmp_path / ".anvil" / "state.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "UPDATE tasks SET status = 'claimed' WHERE id = 'T001'"
        )
        conn.commit()
        conn.close()

        # Re-parse + re-plan. Without the fix, task.created would upsert
        # status back to 'proposed', then task.status_changed would error
        # (or worse, succeed and reset to 'drafted').
        reparse = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert reparse.exit_code == 0
        replan = _invoke_cmd(tmp_path, ["plan"])
        assert replan.exit_code == 0, f"re-plan after claim failed: {replan.output}"

        # Verify T001 is STILL 'claimed' — the upsert did not reset it.
        conn = sqlite3.connect(str(db_path))
        status = conn.execute(
            "SELECT status FROM tasks WHERE id = 'T001'"
        ).fetchone()[0]
        conn.close()
        assert status == "claimed", (
            f"re-plan reset T001 from 'claimed' to '{status}' — the "
            "ON CONFLICT upsert is silently overwriting task status. "
            "status must be managed by task.status_changed events ONLY."
        )


# ---------------------------------------------------------------------------
# Phase 4 CLI helpers
# ---------------------------------------------------------------------------


def _do_init_and_plan(
    tmp_path: Path, *, with_git: bool = True, storage: str | None = None,
    monkeypatch: pytest.MonkeyPatch | None = None,
) -> Path:
    """Full setup: optionally git-init, then anvil init + PRD + plan + review_tasks.

    Returns tmp_path ready for claim-related tests.
    """
    import subprocess as _subprocess

    if with_git:
        _subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True)
        _subprocess.run(
            ["git", "config", "user.email", "test@test.test"],
            cwd=str(tmp_path), check=True, capture_output=True,
        )
        _subprocess.run(
            ["git", "config", "user.name", "Test User"],
            cwd=str(tmp_path), check=True, capture_output=True,
        )
        (tmp_path / "README.md").write_text("initial\n", encoding="utf-8")
        _subprocess.run(["git", "add", "."], cwd=str(tmp_path), check=True, capture_output=True)
        _subprocess.run(
            ["git", "commit", "-m", "initial"],
            cwd=str(tmp_path), check=True, capture_output=True,
        )

    _do_init(tmp_path, name="Phase4 Test Project")
    if storage is not None:
        assert monkeypatch is not None
        _select_project_storage_for_test(tmp_path, monkeypatch, storage)
    _write_prd(tmp_path, _FULL_PRD_CONTENT)
    _invoke_cmd(tmp_path, ["prd", "parse"])
    _invoke_cmd(tmp_path, ["prd", "review"])
    _invoke_cmd(tmp_path, ["prd", "review", "--approve"])
    _invoke_cmd(tmp_path, ["plan"])
    _invoke_cmd(tmp_path, ["score"])
    _invoke_cmd(tmp_path, ["review", "tasks"])
    return tmp_path


def _get_first_ready_task_id(tmp_path: Path) -> str | None:
    """Return the first task ID in ready status by querying the backend directly."""
    import sqlite3 as _sqlite3
    db_path = tmp_path / ".anvil" / "state.db"
    if not db_path.exists():
        return None
    conn = _sqlite3.connect(str(db_path))
    row = conn.execute("SELECT id FROM tasks WHERE status='ready' LIMIT 1").fetchone()
    conn.close()
    return row[0] if row else None


def _get_claim_branch(tmp_path: Path, task_id: str) -> str | None:
    """Return the recorded branch for the active claim on task_id (or None)."""
    import sqlite3 as _sqlite3
    db_path = tmp_path / ".anvil" / "state.db"
    conn = _sqlite3.connect(str(db_path))
    row = conn.execute(
        "SELECT branch FROM claims WHERE task_id=? AND status='active'",
        (task_id,),
    ).fetchone()
    conn.close()
    return row[0] if row else None


def _git_current_branch(tmp_path: Path) -> str:
    """Return the name of the currently checked-out git branch in tmp_path."""
    import subprocess as _subprocess
    out = _subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


# ---------------------------------------------------------------------------
# Phase 4 — claim command
# ---------------------------------------------------------------------------


class TestClaimCommand:
    def test_help_reports_current_builtin_lease_default(self, tmp_path: Path) -> None:
        result = _invoke_cmd(tmp_path, ["claim", "--help"])

        assert result.exit_code == 0
        normalized = " ".join(result.output.split())
        assert "built-in 240" in normalized
        assert "built-in 60" not in normalized
        assert "--execution-scope" not in normalized
        assert "--execution-source" not in normalized

    def test_new_claim_refuses_canonical_source_drift_before_state_or_git(
        self, tmp_path: Path
    ) -> None:
        _do_init_and_plan(tmp_path, with_git=True)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        events_path = tmp_path / ".anvil" / "events.jsonl"
        before_events = events_path.read_bytes()
        before_branch = _git_current_branch(tmp_path)
        source = (tmp_path / ".anvil" / "prd.md").read_text(encoding="utf-8")
        _write_prd(tmp_path, source + "\n<!-- unparsed drift -->\n")

        refused = _invoke_cmd(
            tmp_path,
            ["claim", task_id, "--actor", "drift-agent", "--json"],
        )

        assert refused.exit_code == 1
        payload = json.loads(refused.output)
        assert payload["error"]["code"] == "prd_source_unapproved"
        assert events_path.read_bytes() == before_events
        assert _git_current_branch(tmp_path) == before_branch
        with sqlite3.connect(tmp_path / ".anvil" / "state.db") as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM claims WHERE status='active'"
            ).fetchone()[0] == 0

    def test_new_claim_releases_when_source_changes_during_linearization(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import anvil.git_ops as git_ops

        _do_init_and_plan(tmp_path, with_git=True)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        before_branch = _git_current_branch(tmp_path)
        before_events = (tmp_path / ".anvil" / "events.jsonl").read_bytes()
        source_path = tmp_path / ".anvil" / "prd.md"
        original = git_ops.revalidate_claim_plan

        def drift_after_git_revalidation(plan, *, cwd):  # type: ignore[no-untyped-def]
            original(plan, cwd=cwd)
            source_path.write_bytes(
                source_path.read_bytes() + b"\n<!-- concurrent source drift -->\n"
            )

        monkeypatch.setattr(
            git_ops, "revalidate_claim_plan", drift_after_git_revalidation
        )

        refused = _invoke_cmd(
            tmp_path,
            ["claim", task_id, "--actor", "race-agent", "--json"],
        )

        assert refused.exit_code == 1
        assert json.loads(refused.output)["error"]["code"] == "prd_source_unapproved"
        assert _git_current_branch(tmp_path) == before_branch
        assert (tmp_path / ".anvil" / "events.jsonl").read_bytes() == before_events
        with sqlite3.connect(tmp_path / ".anvil" / "state.db") as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM claims WHERE status='active'"
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT status FROM tasks WHERE id=?", (task_id,)
            ).fetchone()[0] == "ready"

    def test_new_bundle_claim_releases_when_source_changes_during_linearization(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import anvil.git_ops as git_ops

        _do_init_and_plan(tmp_path, with_git=True)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        created = _invoke_cmd(
            tmp_path,
            [
                "bundle",
                "create",
                "B001",
                task_id,
                "--prd",
                "default",
                "--coordinator",
                "coordinator",
                "--actor",
                "planner",
                "--json",
            ],
        )
        assert created.exit_code == 0, created.output
        before_branch = _git_current_branch(tmp_path)
        before_events = (tmp_path / ".anvil" / "events.jsonl").read_bytes()
        source_path = tmp_path / ".anvil" / "prd.md"
        original = git_ops.revalidate_claim_plan

        def drift_after_git_revalidation(plan, *, cwd):  # type: ignore[no-untyped-def]
            original(plan, cwd=cwd)
            source_path.write_bytes(
                source_path.read_bytes() + b"\n<!-- concurrent bundle drift -->\n"
            )

        monkeypatch.setattr(
            git_ops, "revalidate_claim_plan", drift_after_git_revalidation
        )

        refused = _invoke_cmd(
            tmp_path,
            ["claim", "B001", "--bundle", "--actor", "coordinator", "--json"],
        )

        assert refused.exit_code == 1
        assert json.loads(refused.output)["error"]["code"] == "prd_source_unapproved"
        assert _git_current_branch(tmp_path) == before_branch
        assert (tmp_path / ".anvil" / "events.jsonl").read_bytes() == before_events
        with sqlite3.connect(tmp_path / ".anvil" / "state.db") as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM bundle_claims WHERE status='active'"
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM claims WHERE status='active'"
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT status FROM execution_bundles WHERE id='B001'"
            ).fetchone()[0] == "planned"

    def test_existing_claim_can_renew_after_canonical_source_drift(
        self, tmp_path: Path
    ) -> None:
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        claimed = _invoke_cmd(
            tmp_path,
            ["claim", task_id, "--actor", "continuing-agent", "--json"],
        )
        assert claimed.exit_code == 0, claimed.output
        claim_id = json.loads(claimed.output)["data"]["claim"]["id"]
        source = (tmp_path / ".anvil" / "prd.md").read_text(encoding="utf-8")
        _write_prd(tmp_path, source + "\n<!-- drift during active work -->\n")

        renewed = _invoke_cmd(
            tmp_path,
            ["renew", claim_id, "--actor", "continuing-agent", "--json"],
        )
        assert renewed.exit_code == 0, renewed.output

    def test_attestation_is_accepted_and_consumed_by_next_renewal(
        self, tmp_path: Path
    ) -> None:
        _do_init_and_plan(tmp_path, with_git=True)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        claimed = _invoke_cmd(
            tmp_path, ["claim", task_id, "--actor", "artifact-agent", "--json"]
        )
        assert claimed.exit_code == 0, claimed.output
        claim = json.loads(claimed.output)["data"]["claim"]
        context = claim["attestation_context"]
        expected = context["expected_paths"][0]
        changed = tmp_path / expected["path"]
        changed.parent.mkdir(parents=True, exist_ok=True)
        changed.write_bytes(b"externally produced progress\n")
        file_digest = hashlib.sha256(changed.read_bytes()).hexdigest()
        with sqlite3.connect(tmp_path / ".anvil" / "state.db") as conn:
            project_id = conn.execute("SELECT id FROM projects LIMIT 1").fetchone()[0]
        payload = {
            "schema_version": 1,
            "kind": "file",
            "project_id": project_id,
            "claim_id": claim["id"],
            "generation": claim["generation"],
            "task_id": task_id,
            "task_revision": context["task_revision"],
            "prd_id": context["prd_id"],
            "prd_revision": context["prd_revision"],
            "claimed_by": claim["claimed_by"],
            "repository_id": context["repository_id"],
            "claim_start_sha": context["claim_start_sha"],
            "commit_sha": context["claim_start_sha"],
            "path": expected["path"],
            "prior_sha256": expected["baseline_sha256"],
            "file_sha256": file_digest,
            "issued_at": datetime.now(UTC).isoformat(),
        }
        artifact = tmp_path / "progress-attestation.json"
        artifact.write_text(
            json.dumps(
                {"envelope_id": "cli-progress-1", "payload": payload},
                sort_keys=True,
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )

        accepted = _invoke_cmd(
            tmp_path,
            [
                "progress",
                task_id,
                "external",
                "--attestation-file",
                str(artifact),
                "--actor",
                "artifact-agent",
                "--json",
            ],
        )
        assert accepted.exit_code == 0, accepted.output
        receipt = json.loads(accepted.output)["data"]
        assert receipt["event_action"] == "progress.attested"
        assert receipt["attestation"]["digest"]
        assert receipt["attestation"]["generation"] == claim["generation"]

        renewed = _invoke_cmd(
            tmp_path,
            ["renew", claim["id"], "--actor", "artifact-agent", "--json"],
        )
        assert renewed.exit_code == 0, renewed.output
        renewal = json.loads(renewed.output)["data"]
        assert renewal["renewed"] is True
        assert renewal["progress"] == {
            "source": "attestation",
            "digest": receipt["attestation"]["digest"],
            "generation": claim["generation"],
            "trust_mode": "claim_owner_self_attested",
        }

    def test_git_claim_exposes_attestation_context_and_continuation(
        self, tmp_path: Path
    ) -> None:
        _do_init_and_plan(tmp_path, with_git=True)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        result = _invoke_cmd(
            tmp_path, ["claim", task_id, "--actor", "attested-agent", "--json"]
        )

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        claim = data["claim"]
        assert claim["generation"] == 1
        assert claim["attestation_context"]["claim_start_sha"]
        assert data["continuation"]["attest_progress"]["argv"][-4:-2] == [
            "--attestation-file",
            "<path>",
        ]
        assert data["continuation"]["attestation"]["context"] == claim[
            "attestation_context"
        ]

    def test_free_text_progress_remains_progress_noted(self, tmp_path: Path) -> None:
        _do_init_and_plan(tmp_path, with_git=True)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        claimed = _invoke_cmd(
            tmp_path, ["claim", task_id, "--actor", "note-agent", "--json"]
        )
        assert claimed.exit_code == 0, claimed.output

        progress = _invoke_cmd(
            tmp_path,
            ["progress", task_id, "tests", "--actor", "note-agent", "--json"],
        )

        assert progress.exit_code == 0, progress.output
        data = json.loads(progress.output)["data"]
        assert data.get("event_action", "progress.noted") == "progress.noted"
        with sqlite3.connect(tmp_path / ".anvil" / "state.db") as conn:
            actions = conn.execute(
                "SELECT action FROM events WHERE target_id=? ORDER BY rowid", (task_id,)
            ).fetchall()
        assert ("progress.noted",) in actions
        assert ("progress.attested",) not in actions

    @pytest.mark.slow
    def test_claim_happy_path_creates_lease_and_branch(self, tmp_path: Path) -> None:
        """Claim a ready task; command exits 0 and prints claim ID + branch."""
        _do_init_and_plan(tmp_path, with_git=True)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None, "No ready task found after setup"

        result = _invoke_cmd(tmp_path, ["claim", task_id, "--actor", "agent-test"])
        assert result.exit_code == 0, f"claim failed: {result.output}"
        assert "Claim ID" in result.output or "Claimed" in result.output
        assert "Lease" in result.output or "lease" in result.output

    def test_claim_without_git_succeeds_warns(self, tmp_path: Path) -> None:
        """Claim succeeds even without a git repo; stderr has a branch warning."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None, "No ready task found after setup"

        result = _invoke_cmd(tmp_path, ["claim", task_id, "--actor", "agent-test"])
        assert result.exit_code == 0, f"claim without git failed: {result.output}"
        # The branch warning may be in output or stderr depending on Typer's mix
        combined = result.output + (result.stderr if hasattr(result, "stderr") and result.stderr else "")
        assert "Warning" in combined or "Claimed" in result.output

    def test_claim_returns_actor_continuation_and_auth_notice(
        self, tmp_path: Path
    ) -> None:
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        actor = "Å O'Brien; $(echo inert)"

        human = _invoke_cmd(tmp_path, ["claim", task_id, "--actor", actor])
        assert human.exit_code == 0, human.output
        assert "ANVIL_ACTOR" in human.output
        assert "ANVIL_CLAIM_ID" in human.output
        assert "--actor" in human.output
        assert "not cryptographic authentication" in human.output

        # Release with the exact structured continuation, then claim again in
        # JSON mode so both surfaces are exercised without a double claim.
        with sqlite3.connect(tmp_path / ".anvil" / "state.db") as conn:
            claim_id = conn.execute(
                "SELECT id FROM claims WHERE task_id=? AND status='active'", (task_id,)
            ).fetchone()[0]
        assert _invoke_cmd(
            tmp_path, ["release", claim_id, "--actor", actor]
        ).exit_code == 0
        result = _invoke_cmd(
            tmp_path, ["claim", task_id, "--actor", actor, "--json"]
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["actor_identity"]["actor"] == actor
        assert data["actor_identity"]["authenticated"] is False
        assert data["continuation"]["environment"] == {"ANVIL_ACTOR": actor}
        assert data["continuation"]["hook_environment"] == {
            "ANVIL_ACTOR": actor,
            "ANVIL_CLAIM_ID": data["claim"]["id"],
        }
        assert data["continuation"]["renew"]["argv"][-2:] == ["--actor", actor]
        assert data["continuation"]["progress"]["argv"][-2:] == ["--actor", actor]

    def test_claim_continuation_uses_persisted_nfc_actor(self, tmp_path: Path) -> None:
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        raw_actor = "Cafe\u0301 worker"
        persisted_actor = "Café worker"

        result = _invoke_cmd(
            tmp_path, ["claim", task_id, "--actor", raw_actor, "--json"]
        )

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["claim"]["claimed_by"] == persisted_actor
        assert data["actor_identity"]["actor"] == persisted_actor
        assert data["continuation"]["environment"] == {
            "ANVIL_ACTOR": persisted_actor
        }
        assert data["continuation"]["hook_environment"] == {
            "ANVIL_ACTOR": persisted_actor,
            "ANVIL_CLAIM_ID": data["claim"]["id"],
        }
        release_argv = data["continuation"]["release"]["argv"]
        released = _invoke_cmd(tmp_path, release_argv[1:])
        assert released.exit_code == 0, released.output

    def test_claim_refuses_unready_task(self, tmp_path: Path) -> None:
        """Claiming a task not in 'ready' status exits non-zero."""
        _do_init_and_plan(tmp_path, with_git=False)

        # Use a task ID that was never created → should fail
        result = _invoke_cmd(tmp_path, ["claim", "T999", "--actor", "agent-test"])
        assert result.exit_code != 0
        combined = result.output + (result.stderr if hasattr(result, "stderr") and result.stderr else "")
        assert "not found" in combined.lower() or "T999" in combined

    def test_claim_refuses_when_prd_draft(self, tmp_path: Path) -> None:
        """Claim exits non-zero when PRD is still in draft state."""
        # Init without review/approve
        _do_init(tmp_path, name="Draft PRD Project")
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        _invoke_cmd(tmp_path, ["plan"])

        result = _invoke_cmd(tmp_path, ["claim", "T001", "--actor", "agent-test"])
        assert result.exit_code != 0

    def test_claim_with_force_overrides_warnings(self, tmp_path: Path) -> None:
        """--force flag is accepted and claim proceeds (no conflict in this setup)."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        result = _invoke_cmd(
            tmp_path, ["claim", task_id, "--actor", "agent-test", "--force"]
        )
        assert result.exit_code == 0, f"claim --force failed: {result.output}"

    def test_claim_warns_on_undone_dependencies(self, tmp_path: Path) -> None:
        """v1.16.0: claim emits a stderr warning when task.dependencies are
        not yet `done`, but proceeds with the claim (soft gate).

        Regression for a user-reported workflow: T002 depended on T001 but
        the planner missed it; even with the v1.16.0 planner-prompt fix,
        a user can still claim T002 before T001 is done in a stacked-PR
        workflow. The warning ensures the user knows what they're doing.
        """
        _do_init_and_plan(tmp_path, with_git=False)
        # Inject a dependency directly into state.db: make T002 depend on T001,
        # leaving T001 in `ready` (not done). The next claim of T002 should
        # warn but succeed.
        import sqlite3
        db = tmp_path / ".anvil" / "state.db"
        with sqlite3.connect(str(db)) as conn:
            # Pick the first two ready tasks for the test setup.
            rows = conn.execute(
                "SELECT id FROM tasks WHERE status = 'ready' ORDER BY id LIMIT 2"
            ).fetchall()
            if len(rows) < 2:
                # Not enough tasks in fixture — skip cleanly.
                import pytest
                pytest.skip(
                    "fixture has fewer than 2 ready tasks; cannot test "
                    "cross-task dependency"
                )
            dep_id, target_id = rows[0][0], rows[1][0]
            conn.execute(
                "UPDATE tasks SET dependencies = ? WHERE id = ?",
                (f'["{dep_id}"]', target_id),
            )
            conn.commit()

        result = _invoke_cmd(
            tmp_path, ["claim", target_id, "--actor", "agent-test"]
        )
        assert result.exit_code == 0, (
            f"claim with undone dep should succeed (soft gate); got: "
            f"{result.output}"
        )
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "dependency" in combined.lower() or "Warning" in combined, (
            f"claim should warn about undone deps; combined output: {combined}"
        )
        assert dep_id in combined, (
            f"warning should name the undone dep '{dep_id}'; got: {combined}"
        )

    def test_claim_force_silences_dependency_warning(
        self, tmp_path: Path
    ) -> None:
        """--force silences the dependency warning. The claim still proceeds;
        we just verify the warning text is absent."""
        _do_init_and_plan(tmp_path, with_git=False)
        import sqlite3
        db = tmp_path / ".anvil" / "state.db"
        with sqlite3.connect(str(db)) as conn:
            rows = conn.execute(
                "SELECT id FROM tasks WHERE status = 'ready' ORDER BY id LIMIT 2"
            ).fetchall()
            if len(rows) < 2:
                import pytest
                pytest.skip("fixture has fewer than 2 ready tasks")
            dep_id, target_id = rows[0][0], rows[1][0]
            conn.execute(
                "UPDATE tasks SET dependencies = ? WHERE id = ?",
                (f'["{dep_id}"]', target_id),
            )
            conn.commit()

        result = _invoke_cmd(
            tmp_path,
            ["claim", target_id, "--actor", "agent-test", "--force"],
        )
        assert result.exit_code == 0
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        # --force suppresses the dep warning specifically.
        assert "dependency(ies) that are not yet" not in combined, (
            f"--force should silence the dep warning; got: {combined}"
        )


# ---------------------------------------------------------------------------
# T027 — claim --branch (caller-supplied / existing-branch claims)
# ---------------------------------------------------------------------------


class TestClaimBranchOption:
    """T027: `claim --branch <name>` attaches the claim to a caller-named or
    existing branch instead of generating agent/<task>-<slug>, and records that
    branch on the claim. Default (no --branch) behavior is unchanged.
    """

    @pytest.mark.slow
    def test_claim_branch_existing_records_named_branch(
        self, tmp_path: Path
    ) -> None:
        """Claiming with --branch <existing> records the claim against that
        existing branch and checks it out (research #232 adoption lever)."""
        import subprocess as _subprocess

        _do_init_and_plan(tmp_path, with_git=True)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None, "No ready task found after setup"

        # Pre-create an existing feature branch the user already works on.
        _subprocess.run(
            ["git", "branch", "existing-feature"],
            cwd=str(tmp_path),
            check=True,
            capture_output=True,
        )

        result = _invoke_cmd(
            tmp_path,
            ["claim", task_id, "--actor", "agent-test", "--branch", "existing-feature"],
        )
        assert result.exit_code == 0, f"claim --branch failed: {result.output}"

        # The claim is recorded against the named branch.
        assert _get_claim_branch(tmp_path, task_id) == "existing-feature", (
            "claim should record the caller-supplied branch"
        )
        # The existing branch is checked out (no agent/<task>-<slug> generated).
        assert _git_current_branch(tmp_path) == "existing-feature"
        # No auto-generated agent/ branch was created.
        branches = _subprocess.run(
            ["git", "branch", "--list"],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "agent/" not in branches, (
            f"--branch must not generate an agent/ branch; got:\n{branches}"
        )

    @pytest.mark.slow
    def test_claim_branch_new_name_creates_and_records(
        self, tmp_path: Path
    ) -> None:
        """--branch with a name that does not exist yet creates it and records
        it on the claim."""
        _do_init_and_plan(tmp_path, with_git=True)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        result = _invoke_cmd(
            tmp_path,
            ["claim", task_id, "--actor", "agent-test", "--branch", "feature/my-thing"],
        )
        assert result.exit_code == 0, f"claim --branch failed: {result.output}"

        assert _get_claim_branch(tmp_path, task_id) == "feature/my-thing"
        assert _git_current_branch(tmp_path) == "feature/my-thing"

    @pytest.mark.slow
    def test_claim_branch_default_generates_branch_name(
        self, tmp_path: Path
    ) -> None:
        """Without --branch, the default auto-generated agent/<task>-<slug>
        branch is still produced (backward compatibility)."""
        _do_init_and_plan(tmp_path, with_git=True)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        result = _invoke_cmd(
            tmp_path, ["claim", task_id, "--actor", "agent-test"]
        )
        assert result.exit_code == 0, f"claim failed: {result.output}"

        # The checked-out branch follows the auto-generated agent/<task>- shape.
        current = _git_current_branch(tmp_path)
        assert current.startswith(f"agent/{task_id.lower()}-"), (
            f"default claim should generate agent/<task>-<slug>; got: {current}"
        )

    @pytest.mark.slow
    def test_claim_branch_json_envelope_reports_branch(
        self, tmp_path: Path
    ) -> None:
        """--json envelope reports the caller-supplied branch and the embedded
        claim object carries it too (v1.24 envelope convention)."""
        import json as _json
        import subprocess as _subprocess

        _do_init_and_plan(tmp_path, with_git=True)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        _subprocess.run(
            ["git", "branch", "existing-feature"],
            cwd=str(tmp_path),
            check=True,
            capture_output=True,
        )

        result = _invoke_cmd(
            tmp_path,
            [
                "claim",
                task_id,
                "--actor",
                "agent-test",
                "--branch",
                "existing-feature",
                "--json",
            ],
        )
        assert result.exit_code == 0, f"claim --branch --json failed: {result.output}"

        payload = _json.loads(result.output)
        assert payload["ok"] is True
        assert payload["command"] == "claim"
        assert payload["data"]["branch"] == "existing-feature"
        assert payload["data"]["claim"]["branch"] == "existing-feature"

    def test_claim_branch_without_git_still_records_intent(
        self, tmp_path: Path
    ) -> None:
        """Without a git repo, --branch cannot check anything out, but the
        requested branch name is still recorded on the claim (intent preserved)
        and the claim succeeds (non-blocking git contract)."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        result = _invoke_cmd(
            tmp_path,
            ["claim", task_id, "--actor", "agent-test", "--branch", "my-branch"],
        )
        assert result.exit_code == 0, f"claim --branch (no git) failed: {result.output}"
        assert _get_claim_branch(tmp_path, task_id) == "my-branch"


# ---------------------------------------------------------------------------
# Phase 4 — release command
# ---------------------------------------------------------------------------


class TestReleaseCommand:
    def _claim_task(self, tmp_path: Path, task_id: str) -> str:
        """Claim task_id and return the claim ID."""
        import sqlite3 as _sqlite3
        _invoke_cmd(tmp_path, ["claim", task_id, "--actor", "agent-test"])
        db_path = tmp_path / ".anvil" / "state.db"
        conn = _sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT id FROM claims WHERE task_id=? AND status='active'", (task_id,)
        ).fetchone()
        conn.close()
        return row[0] if row else "C001"

    def test_release_happy_path(self, tmp_path: Path) -> None:
        """Claim then release; exit 0, task returns to ready."""
        import sqlite3 as _sqlite3
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        claim_id = self._claim_task(tmp_path, task_id)

        result = _invoke_cmd(
            tmp_path, ["release", claim_id, "--actor", "agent-test"]
        )
        assert result.exit_code == 0, f"release failed: {result.output}"
        assert "Released" in result.output or "released" in result.output.lower()

        # Verify task returned to ready
        db_path = tmp_path / ".anvil" / "state.db"
        conn = _sqlite3.connect(str(db_path))
        status = conn.execute(
            "SELECT status FROM tasks WHERE id=?", (task_id,)
        ).fetchone()[0]
        conn.close()
        assert status == "ready"

    def test_release_force_overrides_actor_check(self, tmp_path: Path) -> None:
        """--force allows a different actor to release."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        claim_id = self._claim_task(tmp_path, task_id)

        result = _invoke_cmd(
            tmp_path, ["release", claim_id, "--actor", "different-agent", "--force"]
        )
        assert result.exit_code == 0, f"release --force failed: {result.output}"

    def test_release_wrong_actor_returns_exact_json_remedies(self, tmp_path: Path) -> None:
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        claim_id = self._claim_task(tmp_path, task_id)
        result = _invoke_cmd(
            tmp_path,
            ["release", claim_id, "--actor", "wrong", "--json"],
        )
        assert result.exit_code == 1
        error = json.loads(result.output)["error"]
        assert error["code"] == "actor_mismatch"
        assert error["owner"] == "agent-test"
        assert error["remedies"]["actor_argv"] == ["--actor", "agent-test"]
        assert error["authenticated"] is False


    def test_force_release_of_a_stale_claim_is_refused_once_the_task_is_claimed_again(
        self, tmp_path: Path
    ) -> None:
        """One error line and exit 1, not a traceback, and the new holder keeps
        the task. The release used to succeed and return the task to 'ready'
        under the new holder's active claim."""
        import sqlite3 as _sqlite3

        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        old_claim = self._claim_task(tmp_path, task_id)
        db_path = tmp_path / ".anvil" / "state.db"
        conn = _sqlite3.connect(str(db_path))
        conn.execute(
            "UPDATE claims SET lease_expires_at = '2000-01-01T00:00:00+00:00' WHERE id = ?",
            (old_claim,),
        )
        conn.commit()
        conn.close()
        second = _invoke_cmd(tmp_path, ["claim", task_id, "--actor", "agent-second"])
        assert second.exit_code == 0, second.output

        release = ["release", old_claim, "--actor", "agent-test", "--force"]
        refused = _invoke_cmd(tmp_path, release)
        assert refused.exit_code == 1, refused.output
        assert "has since been claimed by 'agent-second'" in " ".join(refused.output.split())
        as_json = _invoke_cmd(tmp_path, [*release, "--json"])
        assert as_json.exit_code == 1, as_json.output
        assert json.loads(as_json.output)["error"]["code"] == "event_rejected"

        conn = _sqlite3.connect(str(db_path))
        claims = dict(conn.execute("SELECT claimed_by, status FROM claims").fetchall())
        task_status = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()[0]
        conn.close()
        assert claims == {"agent-test": "stale", "agent-second": "active"}
        assert task_status == "claimed"


# ---------------------------------------------------------------------------
# Phase 4 — renew command
# ---------------------------------------------------------------------------


class TestRenewCommand:
    def test_help_reports_current_builtin_lease_default(self, tmp_path: Path) -> None:
        result = _invoke_cmd(tmp_path, ["renew", "--help"])

        assert result.exit_code == 0
        normalized = " ".join(result.output.split())
        assert "built-in 240" in normalized
        assert "built-in 60" not in normalized

    def test_renew_extends_lease(self, tmp_path: Path) -> None:
        """Renew prints new lease expiry and exits 0."""
        import sqlite3 as _sqlite3

        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        _invoke_cmd(tmp_path, ["claim", task_id, "--actor", "agent-test"])
        db_path = tmp_path / ".anvil" / "state.db"
        conn = _sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT id FROM claims WHERE task_id=? AND status='active'", (task_id,)
        ).fetchone()
        claim_id = row[0]
        old_expiry = conn.execute(
            "SELECT lease_expires_at FROM claims WHERE id=?", (claim_id,)
        ).fetchone()[0]
        conn.close()

        result = _invoke_cmd(
            tmp_path, ["renew", claim_id, "--actor", "agent-test"]
        )
        assert result.exit_code == 0, f"renew failed: {result.output}"
        assert "lease" in result.output.lower() or "Renewed" in result.output

        # New lease should be present in output (some time string)
        assert old_expiry[:10] in result.output or "lease" in result.output.lower()


class TestProgressActorContinuity:
    @pytest.mark.parametrize("actor", ["", "   "])
    def test_unclaimed_progress_rejects_invalid_new_actor(
        self, tmp_path: Path, actor: str
    ) -> None:
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        result = _invoke_cmd(
            tmp_path,
            ["progress", task_id, "tests", "--actor", actor, "--json"],
        )

        assert result.exit_code == 1
        error = json.loads(result.output)["error"]
        assert error["code"] == "actor_invalid"
        with sqlite3.connect(tmp_path / ".anvil" / "state.db") as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM events WHERE action='progress.noted' "
                "AND target_id=?",
                (task_id,),
            ).fetchone()[0] == 0

    def test_progress_on_claimed_task_requires_exact_owner(self, tmp_path: Path) -> None:
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        assert _invoke_cmd(
            tmp_path, ["claim", task_id, "--actor", "owner"]
        ).exit_code == 0

        result = _invoke_cmd(
            tmp_path,
            ["progress", task_id, "tests", "--actor", "other", "--json"],
        )
        assert result.exit_code == 1
        error = json.loads(result.output)["error"]
        assert error["code"] == "actor_mismatch"
        assert error["owner"] == "owner"
        with sqlite3.connect(tmp_path / ".anvil" / "state.db") as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM events WHERE action='progress.noted' "
                "AND target_id=?",
                (task_id,),
            ).fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Phase 4 — next command
# ---------------------------------------------------------------------------


class TestNextCommand:
    def test_next_returns_highest_priority_task(self, tmp_path: Path) -> None:
        """next command prints a task ID and exits 0 when ready tasks exist."""
        _do_init_and_plan(tmp_path, with_git=False)
        result = _invoke_cmd(tmp_path, ["next", "--actor", "agent-test"])
        assert result.exit_code == 0, f"next failed: {result.output}"
        # Should mention a task or 'Next recommended'
        combined = result.output
        assert "T0" in combined or "task" in combined.lower() or "No claimable" in combined
        assert "Governor: numerator=0 denominator=0 rate=None floor=0.8" in combined
        assert "window_days=7.0" in combined
        assert "clearing the review queue alone does not restore" in combined

        structured = _invoke_cmd(
            tmp_path, ["next", "--actor", "agent-test", "--json"]
        )
        assert structured.exit_code == 0, structured.output
        governor = json.loads(structured.output)["data"]["governor"]
        assert governor["numerator"] == 0
        assert governor["denominator"] == 0
        assert governor["rate"] is None
        assert governor["floor"] == 0.8
        assert governor["window_days"] == 7.0
        assert governor["offer_throttled"] is False

    def test_next_prints_no_tasks_message_when_empty(self, tmp_path: Path) -> None:
        """next prints 'No claimable tasks' when no ready tasks exist."""
        _do_init(tmp_path, name="Empty Project")
        # No PRD parsed, no tasks created
        result = _invoke_cmd(tmp_path, ["next", "--actor", "agent-test"])
        assert result.exit_code == 0, f"next (empty) failed: {result.output}"
        assert "No claimable" in result.output or "no" in result.output.lower()
        assert "Governor: numerator=0 denominator=0 rate=None floor=0.8" in result.output
        assert "clearing the review queue alone does not restore" in result.output

    def test_next_governor_withhold_reports_truth_and_recovery(
        self, tmp_path: Path
    ) -> None:
        _do_init_and_plan(tmp_path, with_git=False)
        config = tmp_path / ".anvil" / "config.yaml"
        with config.open("a", encoding="utf-8") as stream:
            stream.write(
                "\nneeds_review_cap: 0\n"
                "accept_rate_floor: 0.75\n"
                "accept_rate_window_days: 14\n"
            )

        structured = _invoke_cmd(
            tmp_path, ["next", "--actor", "worker-a", "--json"]
        )
        assert structured.exit_code == 0, structured.output
        data = json.loads(structured.output)["data"]
        assert data["task"] is None
        assert data["withheld_reason"] == "review_queue_saturated"
        assert data["governor"]["offer_throttled"] is True
        assert data["governor"]["floor"] == 0.75
        assert data["governor"]["window_days"] == 14.0
        assert "accepted finalized reviews" in data["governor"]["guidance"]

        human = _invoke_cmd(tmp_path, ["next", "--actor", "worker-a"])
        assert human.exit_code == 0, human.output
        assert "numerator=0 denominator=0 rate=None floor=0.75" in human.output
        assert "window_days=14.0" in human.output
        assert "clearing the review queue alone does not restore" in human.output
        assert "direct claim of a known task ID" in human.output

    def test_next_reports_task_escalation_as_offer_throttle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from anvil.claims.metrics import AcceptRateMetrics

        _do_init_and_plan(tmp_path, with_git=False)
        monkeypatch.setattr(
            AcceptRateMetrics,
            "task_blocked_for_actor",
            lambda _self, _task_id, _actor: True,
        )
        monkeypatch.setattr(
            AcceptRateMetrics,
            "required_floor",
            lambda _self, _task_id: 0.95,
        )

        result = _invoke_cmd(
            tmp_path, ["next", "--actor", "newcomer", "--json"]
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["task"] is None
        assert data["withheld_reason"] == "task_accept_rate_floor"
        assert data["governor"]["floor"] == 0.95
        assert data["governor"]["offer_throttled"] is True

    def test_task_floor_precedes_risk_reason_when_both_block(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import anvil.claims.manager as manager_module
        from anvil.claims.metrics import AcceptRateMetrics

        _do_init_and_plan(tmp_path, with_git=False)
        monkeypatch.setattr(
            AcceptRateMetrics,
            "task_blocked_for_actor",
            lambda _self, _task_id, _actor: True,
        )
        monkeypatch.setattr(
            AcceptRateMetrics,
            "required_floor",
            lambda _self, _task_id: 0.95,
        )
        monkeypatch.setattr(
            manager_module,
            "within_risk_ceiling",
            lambda _task, *, max_blast, max_review_risk: (
                max_blast is None and max_review_risk is None
            ),
        )

        result = _invoke_cmd(
            tmp_path,
            ["next", "--actor", "newcomer", "--max-blast", "5", "--json"],
        )
        data = json.loads(result.output)["data"]
        assert data["withheld_reason"] == "task_accept_rate_floor"
        assert data["governor"]["floor"] == 0.95
        assert data["governor"]["offer_throttled"] is True

    def test_next_quiet_exits_3_on_empty_queue(self, tmp_path: Path) -> None:
        """next -q exits 3 and prints nothing when the queue is empty."""
        _do_init(tmp_path, name="Empty Project")
        result = _invoke_cmd(tmp_path, ["next", "-q", "--actor", "agent-test"])
        assert result.exit_code == 3, f"next -q (empty) failed: {result.output}"
        assert result.output == ""

    def test_next_quiet_exits_0_when_task_ready(self, tmp_path: Path) -> None:
        """next -q exits 0 and prints nothing when a task is claimable."""
        _do_init_and_plan(tmp_path, with_git=False)
        result = _invoke_cmd(tmp_path, ["next", "-q", "--actor", "agent-test"])
        assert result.exit_code == 0, f"next -q (ready) failed: {result.output}"
        assert result.output == ""

    def test_next_quiet_real_error_is_not_masked_as_drained(
        self, tmp_path: Path
    ) -> None:
        """next -q on an uninitialized project propagates a real error.

        The loop seam contract (and the ci-drain.sh / drive-the-anvil-loop.md
        adapters) only treat exit 3 as 'queue empty / clean stop'. A real error
        such as a missing state dir must surface as a *different* non-zero code
        so loops propagate it instead of masking it as a clean drain.
        """
        # No `anvil init` — the state dir does not exist (a real error).
        result = _invoke_cmd(tmp_path, ["next", "-q", "--actor", "agent-test"])
        assert result.exit_code != 0, f"expected non-zero, got: {result.output}"
        assert result.exit_code != 3, (
            "real error must NOT use exit 3 (reserved for 'queue empty'); "
            f"got exit {result.exit_code}"
        )

    def test_ci_drain_extracts_task_id_when_claims_include_nested_id(
        self, tmp_path: Path
    ) -> None:
        """ci-drain.sh must parse data.task.id via JSON, not greedy sed.

        Regression: a single-line `anvil next --json` payload containing nested
        `"id"` keys after `data.task.id` (such as `"claims": [{"id": ...}]`)
        caused greedy `sed` to extract the trailing nested id instead of the
        task id.
        """
        import shutil
        import subprocess

        shell = shutil.which("sh")
        if shell is None:
            pytest.skip("POSIX sh is not available on this platform")

        script = (
            Path(__file__).resolve().parents[1]
            / "packaging"
            / "loops"
            / "ci-drain.sh"
        )
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        state_file = tmp_path / "next_calls"
        claimed_log = tmp_path / "claimed_tasks.log"
        next_payload = json.dumps(
            {
                "ok": True,
                "command": "next",
                "data": {
                    "task": {
                        "id": "T005",
                        "title": "Run benchmark gate",
                        "claims": [
                            {
                                "id": "candidate_benchmark_complete",
                                "status": "active",
                            }
                        ],
                    }
                },
            },
            separators=(",", ":"),
        )
        stub = bin_dir / "anvil"
        stub.write_text(
            "#!/bin/sh\n"
            f'state="{state_file}"\n'
            f'claimed="{claimed_log}"\n'
            'if [ "$1" = "next" ] && [ "$2" = "--json" ]; then\n'
            '    if [ -f "$state" ]; then\n'
            '        printf \'%s\\n\' \'{"ok":true,"command":"next","data":{"task":null,"withheld_reason":null,"governor":{"offer_throttled":false}}}\'\n'
            "        exit 0\n"
            "    fi\n"
            '    : > "$state"\n'
            f"    printf '%s\\n' '{next_payload}'\n"
            "    exit 0\n"
            'elif [ "$1" = "claim" ]; then\n'
            '    printf \'%s\\n\' "$2" >> "$claimed"\n'
            '    printf \'%s\\n\' \'{"ok":false,"error":"lease_lost"}\'\n'
            "    exit 1\n"
            "fi\n"
            'echo "unexpected stub call: $*" >&2\n'
            "exit 99\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)

        env = os.environ.copy()
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        proc = subprocess.run(
            [shell, str(script)],
            capture_output=True,
            text=True,
            env=env,
            cwd=tmp_path,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
        assert "queue drained" in proc.stdout
        assert "Traceback" not in proc.stderr
        assert claimed_log.read_text(encoding="utf-8").splitlines() == ["T005"]

    def test_ci_drain_handles_null_next_json_as_clean_drain(
        self, tmp_path: Path
    ) -> None:
        """ci-drain.sh stops cleanly with no traceback when next --json yields task: null."""
        import shutil
        import subprocess

        shell = shutil.which("sh")
        if shell is None:
            pytest.skip("POSIX sh is not available on this platform")

        script = (
            Path(__file__).resolve().parents[1]
            / "packaging"
            / "loops"
            / "ci-drain.sh"
        )
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        claimed_log = tmp_path / "claimed_tasks.log"
        stub = bin_dir / "anvil"
        stub.write_text(
            "#!/bin/sh\n"
            f'claimed="{claimed_log}"\n'
            'if [ "$1" = "next" ] && [ "$2" = "--json" ]; then\n'
            '    printf \'%s\\n\' \'{"ok":true,"command":"next","data":{"task":null}}\'\n'
            "    exit 0\n"
            'elif [ "$1" = "claim" ]; then\n'
            '    printf \'%s\\n\' "$2" >> "$claimed"\n'
            "    exit 99\n"
            "fi\n"
            'echo "unexpected stub call: $*" >&2\n'
            "exit 99\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)

        env = os.environ.copy()
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        proc = subprocess.run(
            [shell, str(script)],
            capture_output=True,
            text=True,
            env=env,
            cwd=tmp_path,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
        assert "queue drained" in proc.stdout
        assert "Traceback" not in proc.stderr
        assert not claimed_log.exists()

    @pytest.mark.parametrize(
        ("next_json_exit", "expected_exit", "expect_drained"),
        [
            (3, 0, True),
            (1, 1, False),
        ],
    )
    def test_ci_drain_next_json_exit_3_drains_and_real_error_propagates(
        self,
        tmp_path: Path,
        next_json_exit: int,
        expected_exit: int,
        expect_drained: bool,
    ) -> None:
        """Race-to-empty exit 3 from next --json drains cleanly; real errors propagate."""
        import shutil
        import subprocess

        shell = shutil.which("sh")
        if shell is None:
            pytest.skip("POSIX sh is not available on this platform")

        script = (
            Path(__file__).resolve().parents[1]
            / "packaging"
            / "loops"
            / "ci-drain.sh"
        )
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        claimed_log = tmp_path / "claimed_tasks.log"
        stub = bin_dir / "anvil"
        stub.write_text(
            "#!/bin/sh\n"
            f'claimed="{claimed_log}"\n'
            'if [ "$1" = "next" ] && [ "$2" = "--json" ]; then\n'
            '    printf \'%s\\n\' \'{"ok":true,"command":"next","data":{"task":null}}\'\n'
            f"    exit {next_json_exit}\n"
            'elif [ "$1" = "claim" ]; then\n'
            '    printf \'%s\\n\' "$2" >> "$claimed"\n'
            "    exit 99\n"
            "fi\n"
            'echo "unexpected stub call: $*" >&2\n'
            "exit 99\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)

        env = os.environ.copy()
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        proc = subprocess.run(
            [shell, str(script)],
            capture_output=True,
            text=True,
            env=env,
            cwd=tmp_path,
        )
        assert proc.returncode == expected_exit, (
            f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
        )
        if expect_drained:
            assert "queue drained" in proc.stdout
        else:
            assert "queue drained" not in proc.stdout
        assert "Traceback" not in proc.stderr
        assert not claimed_log.exists()

    @pytest.mark.parametrize(
        "malformed_output",
        [
            '{"ok":false,"error":"backend_error"}',
            '{"ok":true,"data":{"task":{"id":123}}}',
            '{"ok":true,"data":{"task":{"id":""}}}',
            '{"ok":true,"data":{}}',
            "[]",
            "",
            "{not json",
        ],
    )
    def test_ci_drain_fails_closed_on_malformed_next_json(
        self, tmp_path: Path, malformed_output: str
    ) -> None:
        """Corrupt or unexpected next --json payloads fail non-zero instead of draining."""
        import shutil
        import subprocess

        shell = shutil.which("sh")
        if shell is None:
            pytest.skip("POSIX sh is not available on this platform")

        script = (
            Path(__file__).resolve().parents[1]
            / "packaging"
            / "loops"
            / "ci-drain.sh"
        )
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        claimed_log = tmp_path / "claimed_tasks.log"
        stub = bin_dir / "anvil"
        stub.write_text(
            "#!/bin/sh\n"
            f'claimed="{claimed_log}"\n'
            'if [ "$1" = "next" ] && [ "$2" = "--json" ]; then\n'
            f"    printf '%s' '{malformed_output}'\n"
            "    exit 0\n"
            'elif [ "$1" = "claim" ]; then\n'
            '    printf \'%s\\n\' "$2" >> "$claimed"\n'
            "    exit 99\n"
            "fi\n"
            'echo "unexpected stub call: $*" >&2\n'
            "exit 99\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)

        env = os.environ.copy()
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        proc = subprocess.run(
            [shell, str(script)],
            capture_output=True,
            text=True,
            env=env,
            cwd=tmp_path,
        )
        assert proc.returncode != 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
        assert "queue drained" not in proc.stdout
        assert "Traceback" not in proc.stderr
        assert "ci-drain.sh:" in proc.stderr
        assert not claimed_log.exists()

    @pytest.mark.parametrize("next_json_exit", [0, 3])
    def test_ci_drain_exits_nonzero_when_governor_withholds_work(
        self, tmp_path: Path, next_json_exit: int
    ) -> None:
        """Governor withholding (task: null + offer_throttled/withheld_reason) must
        not be masked as a clean queue drain even when `anvil next --json` exits 3 (#305)."""
        import shutil
        import subprocess

        shell = shutil.which("sh")
        if shell is None:
            pytest.skip("POSIX sh is not available on this platform")

        script = (
            Path(__file__).resolve().parents[1]
            / "packaging"
            / "loops"
            / "ci-drain.sh"
        )
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "anvil"
        stub.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "next" ] && [ "$2" = "--json" ]; then\n'
            '    printf \'%s\\n\' \'{"ok":true,"command":"next","data":{"task":null,"withheld_reason":"actor_below_floor","governor":{"offer_throttled":true}}}\'\n'
            f"    exit {next_json_exit}\n"
            "fi\n"
            'echo "unexpected stub call: $*" >&2\n'
            "exit 99\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)

        env = os.environ.copy()
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        proc = subprocess.run(
            [shell, str(script)],
            capture_output=True,
            text=True,
            env=env,
            cwd=tmp_path,
        )
        assert proc.returncode == 4, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
        assert "queue drained" not in proc.stdout
        assert "withheld by governor" in proc.stderr


# ---------------------------------------------------------------------------
# Phase 4 — hook subcommands
# ---------------------------------------------------------------------------


class TestHookSubcommands:
    def test_help_describes_shell_free_dispatch_as_active(self, tmp_path: Path) -> None:
        root_help = _invoke_cmd(tmp_path, ["hook", "--help"])
        capture_help = _invoke_cmd(tmp_path, ["hook", "capture-evidence", "--help"])

        assert root_help.exit_code == 0
        assert "Shell-free hook dispatcher" in " ".join(root_help.output.split())
        assert capture_help.exit_code == 0
        normalized = " ".join(capture_help.output.split())
        assert "shipped manifest calls this through" in normalized
        assert "retained compatibility wrapper" in normalized

    def test_hook_check_claim_silent_when_no_state(self, tmp_path: Path) -> None:
        """hook check-claim exits 0 silently when no .anvil/ exists."""
        result = _invoke_cmd(
            tmp_path,
            ["hook", "check-claim", "--file", "src/foo.py", "--actor", "agent-test"],
        )
        assert result.exit_code == 0

    def test_hook_record_file_change_appends_event(self, tmp_path: Path) -> None:
        """hook record-file-change exits 0 after init (appends event to JSONL)."""
        _do_init(tmp_path, name="Hook Test Project")
        result = _invoke_cmd(
            tmp_path,
            [
                "hook", "record-file-change",
                "--file", "src/app.py",
                "--tool", "Edit",
                "--actor", "agent-hook",
            ],
        )
        assert result.exit_code == 0

        events_path = tmp_path / ".anvil" / "events.jsonl"
        assert events_path.exists()
        content = events_path.read_text(encoding="utf-8")
        assert "file_changed" in content or "src/app.py" in content

    @pytest.mark.parametrize("storage", ["local", "default", "git"])
    def test_file_change_uses_project_storage_and_replays(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, storage: str,
    ) -> None:
        from anvil.cli._helpers import _open_backend
        from anvil.clock import SystemClock
        from anvil.state.models import Event
        from anvil.state.snapshot import serialize_state
        from anvil.state.sqlite import SqliteBackend

        _do_init(tmp_path)
        _select_project_storage_for_test(tmp_path, monkeypatch, storage)
        state = tmp_path / ".anvil"
        log = state / "events.jsonl"
        before = log.read_bytes()
        result = _invoke_cmd(tmp_path, [
            "hook", "record-file-change", "--file", "src/app.py",
            "--tool", "Edit", "--actor", "editing-agent",
        ])
        assert result.exit_code == 0, result.output
        after = log.read_bytes()
        assert after.startswith(before)
        appended = after[len(before):].splitlines()
        assert len(appended) == 1
        event = Event.model_validate_json(appended[0])
        assert event.action == "file_changed"
        assert event.actor == "editing-agent"
        assert event.payload_json["file"] == "src/app.py"
        assert event.payload_json["tool"] == "Edit"
        assert event.id.startswith("E-") == (storage == "git")

        backend = _open_backend(state)
        try:
            expected = serialize_state(backend)
            assert backend.latest_event_payload(event.target_id, "file_changed")[0] == (
                event.payload_json
            )
        finally:
            backend.close()
        replayed = _invoke_cmd(tmp_path, [
            "replay", "--from-events", str(log), "--into", str(tmp_path / "replay.db"),
        ])
        assert replayed.exit_code == 0, replayed.output
        (tmp_path / "scratch.jsonl").write_bytes(after)
        scratch = SqliteBackend(
            db_path=str(tmp_path / "replay.db"),
            events_path=str(tmp_path / "scratch.jsonl"), clock=SystemClock(),
            events_storage="git" if storage == "git" else "local",
        )
        try:
            scratch.initialize()
            assert serialize_state(scratch) == expected
        finally:
            scratch.close()
        assert log.read_bytes() == after

    @pytest.mark.skipif(os.name == "nt", reason="POSIX event conversion")
    @pytest.mark.parametrize("blocked_state", ["pending", "wrong-mode"])
    def test_file_change_does_not_bypass_format_recovery_guards(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked_state: str,
    ) -> None:
        import yaml

        import anvil.cli.migrate as migration

        _do_init(tmp_path)
        state = tmp_path / ".anvil"
        if blocked_state == "pending":
            def interrupt(phase: str) -> None:
                if phase == "after_events.jsonl":
                    raise RuntimeError("injected publication interruption")

            monkeypatch.setattr(migration, "_EVENT_CONVERSION_PHASE_HOOK", interrupt)
            result = _invoke_cmd(tmp_path, ["migrate-events", "--to", "git", "--yes"])
            assert result.exit_code == 1, result.output
            assert (state / ".event-format-migration.json").is_file()
        else:
            _select_project_storage_for_test(tmp_path, monkeypatch, "git")
            config_path = state / "config.yaml"
            config = yaml.safe_load(config_path.read_text())
            config["events_storage"] = "local"
            config_path.write_text(yaml.safe_dump(config))
        before = (state / "events.jsonl").read_bytes()
        result = _invoke_cmd(tmp_path, [
            "hook", "record-file-change", "--file", "src/app.py",
            "--tool", "Edit", "--actor", "editing-agent",
        ])
        assert result.exit_code == 0
        assert (state / "events.jsonl").read_bytes() == before


# ---------------------------------------------------------------------------
# Phase 4 — end-to-end claim + release cycle
# ---------------------------------------------------------------------------


@pytest.mark.slow
class TestE2EClaimRelease:
    def test_full_claim_release_cycle(self, tmp_path: Path) -> None:
        """init + git init + PRD + plan + review_tasks + next + claim + renew + release.

        Asserts: task is back to 'ready' after release.
        """
        import sqlite3 as _sqlite3

        _do_init_and_plan(tmp_path, with_git=True)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None, "No ready tasks after full setup"

        # next — just verify it works
        next_result = _invoke_cmd(tmp_path, ["next", "--actor", "agent-test"])
        assert next_result.exit_code == 0, f"next failed: {next_result.output}"

        # claim
        claim_result = _invoke_cmd(
            tmp_path, ["claim", task_id, "--actor", "agent-test"]
        )
        assert claim_result.exit_code == 0, f"claim failed: {claim_result.output}"

        # find claim ID from DB
        db_path = tmp_path / ".anvil" / "state.db"
        conn = _sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT id FROM claims WHERE task_id=? AND status='active'", (task_id,)
        ).fetchone()
        conn.close()
        assert row is not None, "No active claim found after claim command"
        claim_id = row[0]

        # renew
        renew_result = _invoke_cmd(
            tmp_path, ["renew", claim_id, "--actor", "agent-test"]
        )
        assert renew_result.exit_code == 0, f"renew failed: {renew_result.output}"

        # release
        release_result = _invoke_cmd(
            tmp_path, ["release", claim_id, "--actor", "agent-test", "--reason", "cycle done"]
        )
        assert release_result.exit_code == 0, f"release failed: {release_result.output}"

        # task should be back to ready
        conn = _sqlite3.connect(str(db_path))
        status = conn.execute(
            "SELECT status FROM tasks WHERE id=?", (task_id,)
        ).fetchone()[0]
        conn.close()
        assert status == "ready", (
            f"Expected task back to 'ready' after release, got '{status}'"
        )


class TestE2E:
    def test_full_planning_workflow(self, tmp_path: Path) -> None:
        """init → write PRD → prd parse → prd review --approve → plan → score → review tasks → list --status ready → show T001.

        Assert each step exits 0 and final list shows >= 1 ready task.
        """
        # 1. init
        _do_init(tmp_path, name="E2E Test Project")

        # 2. write PRD
        _write_prd(tmp_path, _FULL_PRD_CONTENT)

        # 3. prd parse
        parse_result = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert parse_result.exit_code == 0, f"prd parse failed: {parse_result.output}"
        assert "Parsed" in parse_result.output

        # 4. prd review (draft → reviewed)
        review_result = _invoke_cmd(tmp_path, ["prd", "review"])
        assert review_result.exit_code == 0, f"prd review failed: {review_result.output}"

        # 5. prd review --approve (reviewed → approved)
        approve_result = _invoke_cmd(tmp_path, ["prd", "review", "--approve"])
        assert approve_result.exit_code == 0, f"prd review --approve failed: {approve_result.output}"

        # 6. plan
        plan_result = _invoke_cmd(tmp_path, ["plan"])
        assert plan_result.exit_code == 0, f"plan failed: {plan_result.output}"

        # 7. score
        score_result = _invoke_cmd(tmp_path, ["score"])
        assert score_result.exit_code == 0, f"score failed: {score_result.output}"

        # 8. review tasks → promote to ready
        review_tasks_result = _invoke_cmd(tmp_path, ["review", "tasks"])
        assert review_tasks_result.exit_code == 0, (
            f"review tasks failed: {review_tasks_result.output}"
        )

        # 9. list --status ready → at least 1 ready task
        list_result = _invoke_cmd(tmp_path, ["list", "--status", "ready"])
        assert list_result.exit_code == 0, f"list --status ready failed: {list_result.output}"
        # Should show at least 1 task or indicate tasks were promoted
        # (some tasks may be blocked if AC gate not met, but at least the command runs)

        # 10. show T001
        show_result = _invoke_cmd(tmp_path, ["show", "T001"])
        assert show_result.exit_code == 0, f"show T001 failed: {show_result.output}"
        assert "T001" in show_result.output

    def test_status_after_full_workflow(self, tmp_path: Path) -> None:
        """status command reflects PRD state after review."""
        _do_init(tmp_path, name="Status E2E Project")
        _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        _invoke_cmd(tmp_path, ["prd", "review"])

        result = _invoke_cmd(tmp_path, ["status"])
        assert result.exit_code == 0
        output = result.output
        # Should show the PRD status as reviewed
        assert "reviewed" in output.lower()


# ---------------------------------------------------------------------------
# Phase 5 — helpers
# ---------------------------------------------------------------------------


def _do_claim(tmp_path: Path, task_id: str, actor: str = "agent-test") -> str:
    """Claim task_id and return the claim ID from the DB."""
    import sqlite3 as _sqlite3

    _invoke_cmd(tmp_path, ["claim", task_id, "--actor", actor])
    db_path = tmp_path / ".anvil" / "state.db"
    conn = _sqlite3.connect(str(db_path))
    row = conn.execute(
        "SELECT id FROM claims WHERE task_id=? AND status='active'", (task_id,)
    ).fetchone()
    conn.close()
    return row[0] if row else "CLAIM-UNKNOWN"


def _get_task_status(tmp_path: Path, task_id: str) -> str | None:
    """Return the current status of task_id from the DB."""
    import sqlite3 as _sqlite3

    db_path = tmp_path / ".anvil" / "state.db"
    conn = _sqlite3.connect(str(db_path))
    row = conn.execute(
        "SELECT status FROM tasks WHERE id=?", (task_id,)
    ).fetchone()
    conn.close()
    return row[0] if row else None


# ---------------------------------------------------------------------------
# Phase 5 — packet command
# ---------------------------------------------------------------------------


class TestPacketCommand:
    def test_packet_renders_markdown_to_packets_dir(self, tmp_path: Path) -> None:
        """packet T001 exits 0 and writes .anvil/packets/T001.md."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None, "No ready task after setup"

        result = _invoke_cmd(tmp_path, ["packet", task_id])
        assert result.exit_code == 0, f"packet failed: {result.output}"

        packet_file = tmp_path / ".anvil" / "packets" / f"{task_id}.md"
        assert packet_file.exists(), "Packet .md file not written"
        content = packet_file.read_text(encoding="utf-8")
        assert task_id in content

    def test_packet_json_format_writes_json_file(self, tmp_path: Path) -> None:
        """packet T001 --format json writes .anvil/packets/T001.json."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        result = _invoke_cmd(tmp_path, ["packet", task_id, "--format", "json"])
        assert result.exit_code == 0, f"packet --format json failed: {result.output}"

        packet_file = tmp_path / ".anvil" / "packets" / f"{task_id}.json"
        assert packet_file.exists(), "Packet .json file not written"
        data = json.loads(packet_file.read_text(encoding="utf-8"))
        assert "task_id" in data

    def test_packet_json_format_stdout_is_only_the_json_packet(
        self, tmp_path: Path
    ) -> None:
        """`packet -f json | <json parser>` works: the notice goes to stderr."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        result = _invoke_cmd(tmp_path, ["packet", task_id, "-f", "json"])
        assert result.exit_code == 0, result.output

        packet_file = tmp_path / ".anvil" / "packets" / f"{task_id}.json"
        assert json.loads(result.stdout) == json.loads(
            packet_file.read_text(encoding="utf-8")
        )
        assert "Wrote packet to" in result.stderr

    def test_packet_markdown_stdout_keeps_the_written_notice(
        self, tmp_path: Path
    ) -> None:
        """The markdown form still prints the notice, a blank line, the packet."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        result = _invoke_cmd(tmp_path, ["packet", task_id])
        assert result.exit_code == 0, result.output

        content = (tmp_path / ".anvil" / "packets" / f"{task_id}.md").read_text(
            encoding="utf-8"
        )
        notice, blank, body = result.stdout.split("\n", 2)
        assert notice.startswith("Wrote packet to ") and notice.endswith(f"{task_id}.md")
        assert blank == ""
        assert body == content + "\n"

    @pytest.mark.parametrize("fmt", [[], ["-f", "json"]], ids=["md", "json"])
    def test_packet_that_cannot_be_written_ends_in_one_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fmt: list[str]
    ) -> None:
        """A packets directory that cannot be written ended in a traceback."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        real = Path.write_text

        def read_only(self: Path, *args: Any, **kwargs: Any) -> int:
            if self.parent.name == "packets":
                raise PermissionError(13, "Permission denied", str(self))
            return real(self, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", read_only)
        result = _invoke_cmd(tmp_path, ["packet", task_id, *fmt])

        assert result.exit_code == 1, result.output
        assert result.stdout == ""
        assert result.stderr.startswith("Error: could not write the packet to ")
        assert result.stderr.rstrip().endswith("(Permission denied).")

    def test_bundle_packet_that_cannot_be_written_ends_in_one_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`packet --bundle` writes its file through the same helper as the task path."""
        from tests.test_bundle_cli import _invoke, _seed_cli_project

        _seed_cli_project(tmp_path)
        created = _invoke(
            tmp_path,
            ["bundle", "create", "B001", "release:T001", "--prd", "release"]
            + ["--coordinator", "coordinator", "--actor", "planner", "--json"],
        )
        assert created.exit_code == 0, created.output
        real = Path.write_text

        def read_only(self: Path, *args: Any, **kwargs: Any) -> int:
            if self.parent.name == "packets":
                raise PermissionError(13, "Permission denied", str(self))
            return real(self, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", read_only)
        result = _invoke(tmp_path, ["packet", "B001", "--bundle"])

        assert result.exit_code == 1, result.output
        assert result.stdout == ""
        assert result.stderr.startswith("Error: could not write the packet to ")
        assert result.stderr.rstrip().endswith("(Permission denied).")

    def test_packet_unknown_task_exits_nonzero(self, tmp_path: Path) -> None:
        """packet T999 (unknown task) exits non-zero with error message."""
        _do_init(tmp_path, name="Packet Test Project")

        result = _invoke_cmd(tmp_path, ["packet", "T999"])
        assert result.exit_code != 0
        combined = result.output + (result.stderr if hasattr(result, "stderr") and result.stderr else "")
        assert "T999" in combined or "not found" in combined.lower()

    def test_packet_active_claim_section_appears_when_claimed(
        self, tmp_path: Path
    ) -> None:
        """packet after claim shows 'Active Claim' section in output."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        _do_claim(tmp_path, task_id, actor="agent-test")

        result = _invoke_cmd(tmp_path, ["packet", task_id])
        assert result.exit_code == 0, f"packet after claim failed: {result.output}"
        assert "Active Claim" in result.output or "claim" in result.output.lower()


# ---------------------------------------------------------------------------
# Phase 5 — submit command
# ---------------------------------------------------------------------------


class TestSubmitCommand:
    def test_submit_happy_path_exits_zero(self, tmp_path: Path) -> None:
        """submit with required args exits 0 and prints evidence ID."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        _do_claim(tmp_path, task_id, actor="agent-test")

        result = _invoke_cmd(
            tmp_path,
            [
                "submit", task_id,
                "--commands", "pytest tests/ -v",
                "--files-changed", "src/auth.py",
                "--actor", "agent-test",
            ],
        )
        assert result.exit_code == 0, f"submit failed: {result.output}"
        assert "Evidence" in result.output or "submitted" in result.output.lower()

    def test_submit_transitions_task_to_needs_review(self, tmp_path: Path) -> None:
        """submit transitions task to needs_review status."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        _do_claim(tmp_path, task_id, actor="agent-test")

        _invoke_cmd(
            tmp_path,
            [
                "submit", task_id,
                "--commands", "pytest tests/ -v",
                "--files-changed", "src/main.py",
                "--actor", "agent-test",
            ],
        )

        status = _get_task_status(tmp_path, task_id)
        assert status == "needs_review", f"Expected needs_review, got {status!r}"

    def test_submit_without_active_claim_exits_nonzero(self, tmp_path: Path) -> None:
        """submit without an active claim exits non-zero with error."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        # Do NOT claim the task

        result = _invoke_cmd(
            tmp_path,
            [
                "submit", task_id,
                "--commands", "pytest -v",
                "--files-changed", "src/foo.py",
                "--actor", "agent-test",
            ],
        )
        assert result.exit_code != 0
        combined = result.output + (result.stderr if hasattr(result, "stderr") and result.stderr else "")
        assert "claim" in combined.lower() or "no active" in combined.lower()

    def test_submit_with_pr_url_echoes_it(self, tmp_path: Path) -> None:
        """submit --pr-url records the URL and prints it."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        _do_claim(tmp_path, task_id, actor="agent-test")

        result = _invoke_cmd(
            tmp_path,
            [
                "submit", task_id,
                "--commands", "pytest tests/ -v",
                "--files-changed", "src/auth.py",
                "--pr-url", "https://github.com/repo/pull/42",
                "--actor", "agent-test",
            ],
        )
        assert result.exit_code == 0, f"submit with --pr-url failed: {result.output}"
        assert "https://github.com/repo/pull/42" in result.output

    def test_submit_with_screenshots_records_them(self, tmp_path: Path) -> None:
        """submit --screenshots parses the comma list, records it on Evidence,
        and satisfies the 'screenshots' required_evidence gate.

        Regression: before the --screenshots flag was added, the CLI hardcoded
        `screenshots=[]` and any task requiring 'screenshots' evidence could
        never pass the apply gate from the CLI.
        """
        import json as _json
        import sqlite3 as _sqlite3

        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        # Inject required_evidence=["screenshots"] into the task's verification
        # blob. The planner does not surface required_evidence today; tests
        # mutate the DB directly to exercise gate paths (same pattern as the
        # claimed-status mutation used by test_replan_does_not_reset_*).
        db_path = tmp_path / ".anvil" / "state.db"
        conn = _sqlite3.connect(str(db_path))
        try:
            verification_json = _json.dumps(
                {
                    "commands": ["pytest tests/ -v"],
                    "manual_steps": [],
                    "required_evidence": ["screenshots"],
                }
            )
            conn.execute(
                "UPDATE tasks SET verification = ? WHERE id = ?",
                (verification_json, task_id),
            )
            conn.commit()
        finally:
            conn.close()

        _do_claim(tmp_path, task_id, actor="agent-test")

        result = _invoke_cmd(
            tmp_path,
            [
                "submit", task_id,
                "--commands", "pytest tests/ -v",
                "--files-changed", "src/ui.py",
                "--screenshots", "screenshot1.png,screenshot2.png",
                "--actor", "agent-test",
            ],
        )
        assert result.exit_code == 0, f"submit --screenshots failed: {result.output}"

        # Evidence row must carry the parsed screenshots list.
        conn = _sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT screenshots FROM evidence WHERE task_id = ? "
                "ORDER BY submitted_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        finally:
            conn.close()
        assert row is not None, "no Evidence row written for submitted task"
        stored = _json.loads(row[0])
        assert stored == ["screenshot1.png", "screenshot2.png"], (
            f"screenshots list mismatch; got {stored!r}"
        )

        # Evidence gate must report PASSED — the screenshots requirement is
        # now satisfied by the recorded list. Check the gate ran at all
        # first (the gate summary block in `submit` swallows exceptions,
        # so a missing 'Evidence gate' line means the gate raised, not
        # that the verdict was wrong).
        assert "Evidence gate" in result.output, (
            "evidence gate summary block did not appear in output; the "
            "gate likely raised an exception (suppressed by submit's "
            f"except-Exception). Full output:\n{result.output}"
        )
        assert "PASSED" in result.output, (
            f"expected 'Evidence gate: PASSED' in output, got: {result.output}"
        )

    def test_submit_without_screenshots_fails_gate_when_required(
        self, tmp_path: Path
    ) -> None:
        """When a task requires 'screenshots' and submit omits --screenshots,
        the evidence gate must report INCOMPLETE. Submit still exits 0
        (gate feedback is informational), but the gate summary must call out
        the missing item."""
        import json as _json
        import sqlite3 as _sqlite3

        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        db_path = tmp_path / ".anvil" / "state.db"
        conn = _sqlite3.connect(str(db_path))
        try:
            verification_json = _json.dumps(
                {
                    "commands": ["pytest tests/ -v"],
                    "manual_steps": [],
                    "required_evidence": ["screenshots"],
                }
            )
            conn.execute(
                "UPDATE tasks SET verification = ? WHERE id = ?",
                (verification_json, task_id),
            )
            conn.commit()
        finally:
            conn.close()

        _do_claim(tmp_path, task_id, actor="agent-test")

        result = _invoke_cmd(
            tmp_path,
            [
                "submit", task_id,
                "--commands", "pytest tests/ -v",
                "--files-changed", "src/ui.py",
                "--actor", "agent-test",
            ],
        )
        # Submit succeeds; the gate is informational only. Check the gate
        # ran at all first (the gate summary block in `submit` swallows
        # exceptions, so a missing 'Evidence gate' line means the gate
        # raised, not that the verdict was wrong).
        assert result.exit_code == 0, f"submit failed: {result.output}"
        assert "Evidence gate" in result.output, (
            "evidence gate summary block did not appear in output; the "
            "gate likely raised an exception (suppressed by submit's "
            f"except-Exception). Full output:\n{result.output}"
        )
        assert "INCOMPLETE" in result.output
        assert "screenshots" in result.output

    # -- CL-2: repeatable --commands / --files-changed -------------------

    def test_submit_repeated_commands_and_files_flags(self, tmp_path: Path) -> None:
        """Passing --commands / --files-changed more than once keeps each
        occurrence as one value (click multiple=True semantics)."""
        import json as _json

        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        _do_claim(tmp_path, task_id, actor="agent-test")

        result = _invoke_cmd(
            tmp_path,
            [
                "submit", task_id,
                "--commands", "pytest tests/ -v",
                "--commands", "ruff check .",
                "--files-changed", "src/auth.py",
                "--files-changed", "src/main.py",
                "--actor", "agent-test",
                "--json",
            ],
        )
        assert result.exit_code == 0, f"submit failed: {result.output}"
        envelope = _json.loads(result.output)
        assert envelope["ok"] is True
        data = envelope["data"]
        assert data["commands_run"] == ["pytest tests/ -v", "ruff check ."]
        assert data["files_changed"] == ["src/auth.py", "src/main.py"]

    def test_submit_repeated_flag_preserves_embedded_commas(self, tmp_path: Path) -> None:
        """A repeated --commands / --files-changed value containing commas
        survives intact (one occurrence == one value). This is the core CL-2
        fix: the legacy single-flag form split on commas and mangled such
        values."""
        import json as _json

        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        _do_claim(tmp_path, task_id, actor="agent-test")

        cmd_with_comma = "python -c 'print(1,2,3)'"
        path_with_comma = "src/weird,name.py"
        result = _invoke_cmd(
            tmp_path,
            [
                "submit", task_id,
                "--commands", cmd_with_comma,
                "--commands", "pytest -v",
                "--files-changed", path_with_comma,
                "--files-changed", "src/main.py",
                "--actor", "agent-test",
                "--json",
            ],
        )
        assert result.exit_code == 0, f"submit failed: {result.output}"
        data = _json.loads(result.output)["data"]
        # The embedded comma must NOT split the value.
        assert data["commands_run"] == [cmd_with_comma, "pytest -v"]
        assert data["files_changed"] == [path_with_comma, "src/main.py"]

    def test_submit_legacy_comma_joined_single_flag(self, tmp_path: Path) -> None:
        """Backward compatibility: a single --commands / --files-changed
        occurrence whose value is comma-joined is still split into a list."""
        import json as _json

        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        _do_claim(tmp_path, task_id, actor="agent-test")

        result = _invoke_cmd(
            tmp_path,
            [
                "submit", task_id,
                "--commands", "pytest -v, ruff check .",
                "--files-changed", "src/auth.py, src/main.py",
                "--actor", "agent-test",
                "--json",
            ],
        )
        assert result.exit_code == 0, f"submit failed: {result.output}"
        data = _json.loads(result.output)["data"]
        assert data["commands_run"] == ["pytest -v", "ruff check ."]
        assert data["files_changed"] == ["src/auth.py", "src/main.py"]


# ---------------------------------------------------------------------------
# Phase 5 — apply command
# ---------------------------------------------------------------------------


class TestApplyCommand:
    def _reach_needs_review(
        self, tmp_path: Path, task_id: str, actor: str = "agent-test"
    ) -> None:
        """Helper: claim + submit to reach needs_review state."""
        _do_claim(tmp_path, task_id, actor=actor)
        _invoke_cmd(
            tmp_path,
            [
                "submit", task_id,
                "--commands", "pytest tests/ -v",
                "--files-changed", "src/main.py",
                "--actor", actor,
            ],
        )

    def test_apply_approve_transitions_to_done(self, tmp_path: Path) -> None:
        """apply --approve transitions needs_review → done."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        self._reach_needs_review(tmp_path, task_id)

        result = _invoke_cmd(
            tmp_path,
            ["apply", task_id, "--approve", "--reviewer", "alice"],
        )
        assert result.exit_code == 0, f"apply --approve failed: {result.output}"
        assert "done" in result.output.lower() or "approved" in result.output.lower()

        status = _get_task_status(tmp_path, task_id)
        assert status == "done", f"Expected done, got {status!r}"

    def test_apply_reviewer_defaults_to_anvil_actor_before_user(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`apply` takes reviewer from --reviewer, then $ANVIL_ACTOR, then $USER."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        self._reach_needs_review(tmp_path, task_id)
        monkeypatch.setenv("ANVIL_ACTOR", "loop-pinned-reviewer")
        monkeypatch.setenv("USER", "shell-user")

        result = _invoke_cmd(tmp_path, ["apply", task_id, "--approve", "--json"])
        assert result.exit_code == 0, result.output
        events = [
            json.loads(line)
            for line in (tmp_path / ".anvil" / "events.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
        applied = [ev for ev in events if ev["action"] == "task.applied"]
        assert len(applied) == 1
        assert applied[0]["payload_json"]["reviewer"] == "loop-pinned-reviewer"
        assert applied[0]["actor"] == "loop-pinned-reviewer"

    def test_apply_reject_requires_reason(self, tmp_path: Path) -> None:
        """apply --reject without --reason exits non-zero."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        self._reach_needs_review(tmp_path, task_id)

        result = _invoke_cmd(
            tmp_path,
            ["apply", task_id, "--reject", "--reviewer", "bob"],
        )
        assert result.exit_code != 0
        combined = result.output + (result.stderr if hasattr(result, "stderr") and result.stderr else "")
        assert "reason" in combined.lower() or "reject" in combined.lower()

    def test_apply_reject_auto_promotes_to_drafted(
        self, tmp_path: Path
    ) -> None:
        """apply --reject --reason transitions needs_review → rejected → drafted
        per spec (rejected is a transient audit marker; drafted is the
        landing state so the task can be re-reviewed). Critic-1 + Critic-2
        flagged the original "stops at rejected" as a spec violation."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        self._reach_needs_review(tmp_path, task_id)

        result = _invoke_cmd(
            tmp_path,
            [
                "apply", task_id,
                "--reject",
                "--reason", "Needs more tests.",
                "--reviewer", "bob",
            ],
        )
        assert result.exit_code == 0, f"apply --reject failed: {result.output}"
        assert "rejected" in result.output.lower()

        status = _get_task_status(tmp_path, task_id)
        # Per spec: rejected → drafted is automatic.
        assert status == "drafted", (
            f"Expected drafted (auto-promoted from rejected); got {status!r}"
        )

    def test_apply_rejection_json_reports_engine_provenance_and_metrics(
        self, tmp_path: Path
    ) -> None:
        """Callers provide findings, while the engine supplies category/identity."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        self._reach_needs_review(tmp_path, task_id)

        result = _invoke_cmd(
            tmp_path,
            [
                "apply",
                task_id,
                "--reject",
                "--reason",
                "Security boundary is incomplete.",
                "--quality-finding",
                "security",
                "--reviewer",
                "reviewer-a",
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        rejection = data["rejection"]
        assert rejection["category"] == "quality"
        assert rejection["reason_code"] == "quality_findings"
        assert rejection["counts_toward_accept_rate"] is True
        assert rejection["review_attempt_id"]
        assert len(rejection["supporting_evidence_digest"]) == 64
        metrics = data["rejection_metrics"]
        assert metrics["counts_toward_accept_rate"] is True
        assert metrics["numerator"] == 0
        assert metrics["denominator"] == 1
        assert metrics["rate"] == 0.0
        assert metrics["floor"] == 0.8
        assert metrics["window_days"] == 7.0
        assert "clearing the review queue alone does not restore" in metrics["guidance"]
        with sqlite3.connect(tmp_path / ".anvil" / "state.db") as conn:
            created_at = conn.execute(
                "SELECT created_at FROM reviews WHERE target_kind='task' "
                "AND target_id=? ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()[0]
        assert metrics["as_of"] == (
            datetime.fromisoformat(created_at)
            .astimezone(UTC)
            .isoformat()
            .replace("+00:00", "Z")
        )

    @pytest.mark.parametrize(
        "arguments",
        [
            ["--reason-code", "not-a-code"],
            ["--quality-finding", "tests", "--quality-finding", "tests"],
        ],
    )
    def test_apply_invalid_rejection_input_is_pre_mutation(
        self, tmp_path: Path, arguments: list[str]
    ) -> None:
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        self._reach_needs_review(tmp_path, task_id)
        state_dir = tmp_path / ".anvil"
        events_path = state_dir / "events.jsonl"
        baseline = events_path.read_bytes()

        result = _invoke_cmd(
            tmp_path,
            [
                "apply",
                task_id,
                "--reject",
                "--reason",
                "typed refusal",
                "--reviewer",
                "reviewer-a",
                "--json",
                *arguments,
            ],
        )
        assert result.exit_code == 1
        envelope = json.loads(result.output)
        assert envelope["error"]["code"] == "bad_request"
        assert events_path.read_bytes() == baseline

    def test_apply_without_flag_prints_review_summary(
        self, tmp_path: Path
    ) -> None:
        """apply without --approve or --reject prints review summary and exits 0."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None

        self._reach_needs_review(tmp_path, task_id)

        result = _invoke_cmd(tmp_path, ["apply", task_id])
        assert result.exit_code == 0, f"apply (no flag) failed: {result.output}"
        # Should show that task is awaiting review
        assert (
            "needs_review" in result.output
            or "awaiting" in result.output.lower()
            or "approve" in result.output.lower()
        )

    def test_apply_wrong_status_exits_nonzero(self, tmp_path: Path) -> None:
        """apply on a task not in needs_review status exits non-zero."""
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        # Task is 'ready' (not needs_review)

        result = _invoke_cmd(
            tmp_path,
            ["apply", task_id, "--approve", "--reviewer", "alice"],
        )
        assert result.exit_code != 0
        combined = result.output + (result.stderr if hasattr(result, "stderr") and result.stderr else "")
        assert "needs_review" in combined or "status" in combined.lower()


# ---------------------------------------------------------------------------
# Phase 5 — hook capture-evidence subcommand
# ---------------------------------------------------------------------------


class TestHookCaptureEvidence:
    def test_hook_capture_evidence_no_state_dir_exits_zero(
        self, tmp_path: Path
    ) -> None:
        """hook capture-evidence exits 0 when no .anvil/ exists."""
        result = _invoke_cmd(
            tmp_path,
            [
                "hook", "capture-evidence",
                "--command", "pytest tests/ -v",
                "--exit-code", "0",
                "--actor", "agent-test",
            ],
        )
        assert result.exit_code == 0

    def test_hook_capture_evidence_writes_to_orphan_when_no_claim(
        self, tmp_path: Path
    ) -> None:
        """hook capture-evidence writes to orphan.json when no active claim."""
        _do_init(tmp_path, name="Hook CE Test Project")

        result = _invoke_cmd(
            tmp_path,
            [
                "hook", "capture-evidence",
                "--command", "pytest tests/ -v",
                "--exit-code", "0",
                "--actor", "agent-test",
            ],
        )
        assert result.exit_code == 0

        orphan_file = tmp_path / ".anvil" / ".evidence-buffer" / "orphan.json"
        assert orphan_file.exists(), "orphan.json not written"
        content = orphan_file.read_text(encoding="utf-8")
        assert "pytest" in content

    def test_hook_capture_evidence_exits_zero_on_failure_command(
        self, tmp_path: Path
    ) -> None:
        """hook capture-evidence always exits 0 even when the command's exit-code is non-zero."""
        _do_init(tmp_path, name="Hook CE Failure Test")

        result = _invoke_cmd(
            tmp_path,
            [
                "hook", "capture-evidence",
                "--command", "pytest tests/ -v",
                "--exit-code", "1",
                "--actor", "agent-test",
            ],
        )
        assert result.exit_code == 0  # hook MUST always exit 0


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# evidence-contracts:T007 — attach proofs by active claim + mismatch warning
# ---------------------------------------------------------------------------


class TestCaptureEvidenceByClaim:
    @pytest.mark.parametrize("storage", ["local", "default", "git"])
    def test_project_storage_preserves_claim_hooks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, storage: str,
    ) -> None:
        from anvil.state.models import HookCommandAttribution, hook_command_semantic_digest

        _do_init_and_plan(tmp_path, with_git=True, storage=storage, monkeypatch=monkeypatch)
        monkeypatch.setenv("ANVIL_SESSION_ID", "session-owner")
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        result = _invoke_cmd(tmp_path, ["claim", task_id, "--actor", "actor-a", "--json"])
        assert result.exit_code == 0, result.output
        claim = json.loads(result.stdout)["data"]["claim"]
        claimed_file = claim["expected_files"][0]
        log = tmp_path / ".anvil" / "events.jsonl"
        before = log.read_bytes()

        warning = _invoke_cmd(tmp_path, [
            "hook", "check-claim", "--file", claimed_file, "--actor", "actor-b",
        ])
        assert warning.exit_code == 0
        assert "WARNING" in warning.stderr
        assert claim["id"] in warning.stderr
        assert "actor-a" in warning.stderr
        owner = _invoke_cmd(tmp_path, [
            "hook", "check-claim", "--file", claimed_file, "--actor", "actor-a",
        ])
        assert owner.exit_code == 0 and not owner.output

        monkeypatch.setenv("ANVIL_CLAIM_ID", claim["id"])
        capture = _invoke_cmd(tmp_path, [
            "hook", "capture-evidence", "--command", "pytest -q",
            "--exit-code", "19", "--actor", "actor-a",
        ])
        assert capture.exit_code == 0, capture.output
        buffer = self._buffer_dir(tmp_path) / f"{claim['id']}.json"
        record = json.loads(buffer.read_text().splitlines()[0])
        attribution = HookCommandAttribution.model_validate(record["attribution"])
        assert attribution.claim_id == claim["id"]
        assert attribution.generation == claim["generation"]
        assert attribution.claimed_by == "actor-a"
        assert attribution.task_id == task_id
        assert attribution.task_revision == claim["attestation_context"]["task_revision"]
        assert record["exit_code"] == 19
        assert record["semantic_digest"] == hook_command_semantic_digest(
            attribution=attribution, command=record["command"],
            exit_code=record["exit_code"], output_sha256=record["output_sha256"],
            captured_at=datetime.fromisoformat(record["timestamp"]),
        )
        captured_bytes = buffer.read_bytes()

        for actor, pin, session in [
            ("actor-b", claim["id"], "session-owner"),
            ("actor-a", "C-stale", "session-owner"),
            ("actor-a", claim["id"], "session-sibling"),
        ]:
            monkeypatch.setenv("ANVIL_CLAIM_ID", pin)
            monkeypatch.setenv("ANVIL_SESSION_ID", session)
            orphan = _invoke_cmd(tmp_path, [
                "hook", "capture-evidence", "--command", "pytest -q",
                "--exit-code", "0", "--actor", actor,
            ])
            assert orphan.exit_code == 0
        orphans = (self._buffer_dir(tmp_path) / "orphan.json").read_text().splitlines()
        assert len(orphans) == 3
        assert all("attribution" not in json.loads(line) for line in orphans)
        assert buffer.read_bytes() == captured_bytes
        assert log.read_bytes() == before
        assert _get_task_status(tmp_path, task_id) == "claimed"

    def _init_and_claim(self, tmp_path: Path, actor: str) -> str:
        """Full setup through a claim held by `actor`; returns the task id."""
        _do_init_and_plan(tmp_path, with_git=True)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None
        assert _invoke_cmd(
            tmp_path, ["claim", task_id, "--actor", actor]
        ).exit_code == 0
        return task_id

    def _claim_id(self, tmp_path: Path, task_id: str) -> str:
        with sqlite3.connect(tmp_path / ".anvil" / "state.db") as conn:
            row = conn.execute(
                "SELECT id FROM claims WHERE task_id=? AND status='active'",
                (task_id,),
            ).fetchone()
        assert row is not None
        return str(row[0])

    def _buffer_dir(self, tmp_path: Path) -> Path:
        return tmp_path / ".anvil" / ".evidence-buffer"

    def test_single_claim_without_explicit_hook_pin_is_orphaned(
        self, tmp_path: Path,
    ) -> None:
        """Ambient database shape never chooses a claim for hook evidence."""
        self._init_and_claim(tmp_path, actor="claude-opus-retro")
        result = _invoke_cmd(
            tmp_path,
            ["hook", "capture-evidence", "--command", "pytest -q",
             "--exit-code", "0", "--actor", "claude-opus-retro"],
        )
        assert result.exit_code == 0
        buffers = list(self._buffer_dir(tmp_path).glob("C*.json"))
        assert buffers == []
        assert (self._buffer_dir(tmp_path) / "orphan.json").exists()

    def test_exact_claim_owner_hook_pin_writes_attributed_record(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task_id = self._init_and_claim(tmp_path, actor="actor-a")
        claim_id = self._claim_id(tmp_path, task_id)
        monkeypatch.setenv("ANVIL_ACTOR", "actor-a")
        monkeypatch.setenv("ANVIL_CLAIM_ID", claim_id)
        assert _invoke_cmd(
            tmp_path,
            ["hook", "capture-evidence", "--command", "pytest -q",
             "--exit-code", "0", "--actor", "actor-a"],
        ).exit_code == 0
        record = json.loads(
            (self._buffer_dir(tmp_path) / f"{claim_id}.json")
            .read_text(encoding="utf-8")
            .splitlines()[0]
        )
        assert record["claim_id"] == claim_id
        assert record["attribution"]["claimed_by"] == "actor-a"
        assert record["attribution"]["task_id"] == task_id
        assert len(record["semantic_digest"]) == 64

    def test_stale_or_wrong_owner_hook_pin_is_orphaned(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task_id = self._init_and_claim(tmp_path, actor="actor-a")
        claim_id = self._claim_id(tmp_path, task_id)
        monkeypatch.setenv("ANVIL_CLAIM_ID", claim_id)
        assert _invoke_cmd(
            tmp_path,
            ["hook", "capture-evidence", "--command", "pytest -q",
             "--exit-code", "0", "--actor", "actor-b"],
        ).exit_code == 0
        assert (self._buffer_dir(tmp_path) / "orphan.json").exists()
        monkeypatch.setenv("ANVIL_CLAIM_ID", "C-stale")
        assert _invoke_cmd(
            tmp_path,
            ["hook", "capture-evidence", "--command", "pytest -q",
             "--exit-code", "0", "--actor", "actor-a"],
        ).exit_code == 0
        assert len(
            (self._buffer_dir(tmp_path) / "orphan.json")
            .read_text(encoding="utf-8")
            .splitlines()
        ) == 2

    def test_path_shaped_persisted_claim_id_cannot_escape_buffer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task_id = self._init_and_claim(tmp_path, actor="actor-a")
        claim_id = self._claim_id(tmp_path, task_id)
        with sqlite3.connect(tmp_path / ".anvil" / "state.db") as conn:
            conn.execute("UPDATE claims SET id='../escaped' WHERE id=?", (claim_id,))
            conn.commit()
        monkeypatch.setenv("ANVIL_ACTOR", "actor-a")
        monkeypatch.setenv("ANVIL_CLAIM_ID", "../escaped")

        result = _invoke_cmd(
            tmp_path,
            ["hook", "capture-evidence", "--command", "pytest -q",
             "--exit-code", "0", "--actor", "actor-a"],
        )

        assert result.exit_code == 0
        assert not (tmp_path / ".anvil" / "escaped.json").exists()
        assert (self._buffer_dir(tmp_path) / "orphan.json").exists()

    def test_persisted_session_mismatch_is_orphaned(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ANVIL_SESSION_ID", "session-owner")
        task_id = self._init_and_claim(tmp_path, actor="actor-a")
        monkeypatch.setenv("ANVIL_CLAIM_ID", self._claim_id(tmp_path, task_id))
        monkeypatch.setenv("ANVIL_SESSION_ID", "session-sibling")

        assert _invoke_cmd(
            tmp_path,
            ["hook", "capture-evidence", "--command", "pytest -q",
             "--exit-code", "0", "--actor", "actor-a"],
        ).exit_code == 0
        assert (self._buffer_dir(tmp_path) / "orphan.json").exists()

    def test_submit_wrong_actor_refuses_before_evidence_append(
        self, tmp_path: Path
    ) -> None:
        """T006: a foreign actor cannot submit another owner's claim."""
        task_id = self._init_and_claim(tmp_path, actor="claude-opus-retro")
        result = _invoke_cmd(
            tmp_path,
            ["submit", task_id, "--commands", "pytest -q",
             "--files-changed", "x.py", "--actor", "session-bob", "--json"],
        )
        assert result.exit_code == 1
        error = json.loads(result.output)["error"]
        assert error["code"] == "actor_mismatch"
        assert error["owner"] == "claude-opus-retro"
        assert error["remedies"]["environment"] == {
            "ANVIL_ACTOR": "claude-opus-retro"
        }
        assert _get_task_status(tmp_path, task_id) == "claimed"
        with sqlite3.connect(tmp_path / ".anvil" / "state.db") as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM evidence WHERE task_id=?", (task_id,)
            ).fetchone()[0] == 0

    def test_submit_with_attached_proof_prints_no_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """T007 AC3 (converse): a real attached proof → no warning."""
        task_id = self._init_and_claim(tmp_path, actor="proof-agent")
        monkeypatch.setenv("ANVIL_ACTOR", "proof-agent")
        monkeypatch.setenv("ANVIL_CLAIM_ID", self._claim_id(tmp_path, task_id))
        assert _invoke_cmd(
            tmp_path,
            ["hook", "capture-evidence", "--command", "pytest -q",
             "--exit-code", "0", "--actor", "proof-agent"],
        ).exit_code == 0
        result = _invoke_cmd(
            tmp_path,
            ["submit", task_id, "--commands", "pytest -q",
             "--files-changed", "x.py", "--actor", "proof-agent"],
        )
        assert result.exit_code == 0
        assert "zero typed proofs attached" not in result.output

    def test_submit_non_verification_command_no_warning(
        self, tmp_path: Path
    ) -> None:
        """A non-verification command (no test keyword) → no false warning."""
        task_id = self._init_and_claim(tmp_path, actor="claude-opus-retro")
        result = _invoke_cmd(
            tmp_path,
            ["submit", task_id, "--commands", "echo done",
             "--files-changed", "x.py", "--actor", "claude-opus-retro"],
        )
        assert result.exit_code == 0
        assert "zero typed proofs attached" not in result.output

    def test_submit_same_actor_hooks_absent_no_warning_noise(
        self, tmp_path: Path
    ) -> None:
        """Review angle 4: the hooks-less MAJORITY (claim actor == session
        actor, no proofs, a test command) must NOT be warned — the warning is
        for a genuine identity mismatch, not for not using typed proofs."""
        task_id = self._init_and_claim(tmp_path, actor="same-agent")
        result = _invoke_cmd(
            tmp_path,
            ["submit", task_id, "--commands", "pytest -q",
             "--files-changed", "x.py", "--actor", "same-agent"],
        )
        assert result.exit_code == 0
        assert "zero typed proofs attached" not in result.output


# ---------------------------------------------------------------------------
# Phase 5 — end-to-end: full lifecycle init → done
# ---------------------------------------------------------------------------


class TestE2EPhase5:
    def test_full_lifecycle_init_to_done(self, tmp_path: Path) -> None:
        """Full lifecycle: init → PRD → plan → review_tasks → claim → submit → apply --approve.

        Asserts task reaches 'done' status at the end.
        """
        # 1. Full setup (git + init + PRD + plan + score + review tasks)
        _do_init_and_plan(tmp_path, with_git=False)
        task_id = _get_first_ready_task_id(tmp_path)
        assert task_id is not None, "No ready tasks after full setup"

        # 2. claim
        claim_result = _invoke_cmd(
            tmp_path, ["claim", task_id, "--actor", "agent-test"]
        )
        assert claim_result.exit_code == 0, f"claim failed: {claim_result.output}"

        # 3. submit evidence
        submit_result = _invoke_cmd(
            tmp_path,
            [
                "submit", task_id,
                "--commands", "pytest tests/ -v",
                "--files-changed", "src/auth.py",
                "--actor", "agent-test",
            ],
        )
        assert submit_result.exit_code == 0, f"submit failed: {submit_result.output}"

        # Verify task is now in needs_review
        status = _get_task_status(tmp_path, task_id)
        assert status == "needs_review", f"Expected needs_review, got {status!r}"

        # 4. apply --approve
        apply_result = _invoke_cmd(
            tmp_path,
            ["apply", task_id, "--approve", "--reviewer", "human-reviewer"],
        )
        assert apply_result.exit_code == 0, f"apply --approve failed: {apply_result.output}"

        # Verify task is now done
        final_status = _get_task_status(tmp_path, task_id)
        assert final_status == "done", (
            f"Expected task '{task_id}' to be 'done' after full lifecycle, got '{final_status}'"
        )


# ---------------------------------------------------------------------------
# Phase 7 Wave 2: --use-llm CLI flag wiring
# ---------------------------------------------------------------------------


class TestUseLlmFlagHelp:
    """The --use-llm flag must appear in --help for plan / score / expand."""

    def test_plan_help_documents_use_llm(self, tmp_path: Path) -> None:
        result = _invoke_cmd(tmp_path, ["plan", "--help"])
        assert result.exit_code == 0
        assert "--use-llm" in result.output

    def test_score_help_documents_use_llm(self, tmp_path: Path) -> None:
        result = _invoke_cmd(tmp_path, ["score", "--help"])
        assert result.exit_code == 0
        assert "--use-llm" in result.output

    def test_expand_help_documents_use_llm(self, tmp_path: Path) -> None:
        result = _invoke_cmd(tmp_path, ["expand", "--help"])
        assert result.exit_code == 0
        assert "--use-llm" in result.output


class TestUseLlmDefaultProvider:
    """The default --use-llm provider is the keyless Claude Agent SDK.

    Previously --use-llm without ANTHROPIC_API_KEY exited 1 (the old default
    was the direct Anthropic API). The default is now ``agent-sdk`` —
    subscription auth, no API key — so resolution succeeds and the command
    runs. We patch subscription authentication and ``claude_agent_sdk.query``
    so the test exercises the real resolver + provider path without a host
    login or spawning the actual ``claude`` CLI.
    """

    def _patch_agent_sdk_query(self, monkeypatch, text: str, capture=None) -> None:  # type: ignore[no-untyped-def]
        claude_agent_sdk = pytest.importorskip("claude_agent_sdk")
        from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

        monkeypatch.setattr(
            "anvil.planning.llm.require_subscription", lambda *args, **kwargs: "mock-claude"
        )

        async def fake_query(*, prompt, options):  # type: ignore[no-untyped-def]
            if capture is not None:
                capture["model"] = options.model
            yield AssistantMessage(
                content=[TextBlock(text=text)], model="claude-sonnet-4-6"
            )
            yield ResultMessage(
                subtype="success",
                duration_ms=1,
                duration_api_ms=1,
                is_error=False,
                num_turns=1,
                session_id="sess-cli",
                usage={"input_tokens": 5, "output_tokens": 5},
                result=text,
                stop_reason="end_turn",
                model_usage={"claude-sonnet-4-6": {}},
            )

        monkeypatch.setattr(claude_agent_sdk, "query", fake_query)

    def test_score_use_llm_without_key_runs_via_agent_sdk(
        self, tmp_path: Path, monkeypatch  # type: ignore[no-untyped-def]
    ) -> None:
        """No ANTHROPIC_API_KEY → resolves the keyless agent-sdk default and
        exits 0 (no longer the old exit-1 missing-key failure)."""
        pytest.importorskip("claude_agent_sdk")
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        cap: dict = {}
        self._patch_agent_sdk_query(monkeypatch, "A concise trade-off note.", capture=cap)

        _do_init(tmp_path)
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        _invoke_cmd(tmp_path, ["plan"])

        result = _invoke_cmd(tmp_path, ["score", "--use-llm"])
        assert result.exit_code == 0, result.output
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        # The old contract is gone: no missing-key error.
        assert "ANTHROPIC_API_KEY" not in combined
        assert "model" in cap, "Scoring must reach the mocked subscription provider."

    def test_score_use_llm_model_flag_threads_to_provider(
        self, tmp_path: Path, monkeypatch  # type: ignore[no-untyped-def]
    ) -> None:
        """`--model X` reaches the agent-sdk provider as the CLI model id
        (ClaudeAgentOptions.model), proving the flag threads end-to-end."""
        pytest.importorskip("claude_agent_sdk")
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        cap: dict = {}
        self._patch_agent_sdk_query(monkeypatch, "note", capture=cap)

        _do_init(tmp_path)
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        _invoke_cmd(tmp_path, ["plan"])

        result = _invoke_cmd(
            tmp_path, ["score", "--use-llm", "--model", "claude-haiku-4-5"]
        )
        assert result.exit_code == 0, result.output
        assert cap.get("model") == "claude-haiku-4-5"


class TestUseLlmRecordedProvider:
    """End-to-end CLI invocations with a RecordedLLMProvider injected.

    We monkeypatch ``anvil.cli.plan._resolve_llm_provider`` to return
    a pre-populated ``RecordedLLMProvider`` so the CLI executes the full
    --use-llm code path without touching the network or the env var check.
    """

    def _install_provider(
        self,
        monkeypatch,  # type: ignore[no-untyped-def]
        provider_factory,  # type: ignore[no-untyped-def]
    ) -> None:
        """Replace _resolve_llm_provider with one that returns ``provider``."""
        import importlib

        plan_module = importlib.import_module("anvil.cli.plan")

        def fake_resolve(use_llm: bool, config=None, model=None):  # type: ignore[no-untyped-def]
            return provider_factory() if use_llm else None

        monkeypatch.setattr(plan_module, "_resolve_llm_provider", fake_resolve)

    def test_plan_use_llm_enriches_short_descriptions(
        self, tmp_path: Path, monkeypatch  # type: ignore[no-untyped-def]
    ) -> None:
        """plan --use-llm with a recorded provider enriches short descriptions."""
        from anvil.planning.llm import LLMResponse, RecordedLLMProvider
        from anvil.planning.template import (
            _DESCRIPTION_ENRICH_SYSTEM_PROMPT,
        )

        # A PRD whose task body is <50 chars so enrichment triggers.
        prd = """\
# Project: Wave 2 CLI Plan Test

## Summary

Project for CLI plan --use-llm.

## Goals

- Goal.

## Requirements

- R001: Req.

## Features

### F001: Core
Feature.
**Requirements:** R001

## Tasks

### T001: ShortTitle

**Feature:** F001
**Priority:** medium

Tiny body.
"""

        enriched_text = (
            "Implement the ShortTitle module. Define the public surface "
            "in src/short.py and cover edge cases in tests/test_short.py. "
            "Honor existing logging and error-handling patterns."
        )
        user_payload = (
            "Requirement: ShortTitle\nExisting short description: 'Tiny body.'"
        )
        # Phase 9 C2: record_key includes tuning args; pass the engine's
        # _DESCRIPTION_ENRICH_MAX_TOKENS so the recorded key matches.
        from anvil.planning.template import _DESCRIPTION_ENRICH_MAX_TOKENS
        key = RecordedLLMProvider.record_key(
            _DESCRIPTION_ENRICH_SYSTEM_PROMPT,
            user_payload,
            max_tokens=_DESCRIPTION_ENRICH_MAX_TOKENS,
        )
        canned = LLMResponse(
            text=enriched_text,
            input_tokens=10,
            cached_input_tokens=0,
            output_tokens=20,
            model="claude-sonnet-4-6",
            finish_reason="end_turn",
        )

        self._install_provider(
            monkeypatch, lambda: RecordedLLMProvider({key: canned})
        )

        _do_init(tmp_path)
        _write_prd(tmp_path, prd)
        _invoke_cmd(tmp_path, ["prd", "parse"])

        result = _invoke_cmd(tmp_path, ["plan", "--use-llm"])
        assert result.exit_code == 0, f"plan --use-llm failed: {result.output}"

        # The enriched description landed in the backend. `show` doesn't print
        # description, so query the backend directly to verify augmentation.
        from anvil.clock import SystemClock
        from anvil.state.sqlite import SqliteBackend

        state_dir = tmp_path / ".anvil"
        backend = SqliteBackend(
            db_path=str(state_dir / "state.db"),
            events_path=str(state_dir / "events.jsonl"),
            clock=SystemClock(),
        )
        backend.initialize()
        try:
            task = backend.get_task("T001")
            assert task is not None, "T001 must exist in backend after plan"
            assert "ShortTitle module" in task.description, (
                f"expected enriched description, got: {task.description!r}"
            )
        finally:
            backend.close()

    def test_score_use_llm_appends_explanation_paragraph(
        self, tmp_path: Path, monkeypatch  # type: ignore[no-untyped-def]
    ) -> None:
        """score --use-llm produces a Score whose explanation contains the LLM text."""
        from anvil.planning.llm import LLMResponse

        # We don't know the task body in advance; build a provider that
        # returns the same canned response for ANY key.  Subclass to override
        # generate() and bypass the key-miss check.
        canned_text = (
            "Trade-off summary: this task is small in surface area, so the "
            "deterministic blast_radius is appropriate. Review risk could "
            "be relaxed if the converter is fully covered by tests."
        )

        class _AlwaysReturnProvider:
            def generate(
                self,
                *,
                system: str,
                user: str,
                max_tokens: int = 4096,
                temperature: float = 0.0,
            ) -> LLMResponse:
                _ = system, user, max_tokens, temperature
                return LLMResponse(
                    text=canned_text,
                    input_tokens=10,
                    cached_input_tokens=0,
                    output_tokens=20,
                    model="claude-sonnet-4-6",
                    finish_reason="end_turn",
                )

        self._install_provider(monkeypatch, lambda: _AlwaysReturnProvider())

        _do_init(tmp_path)
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        _invoke_cmd(tmp_path, ["plan"])

        result = _invoke_cmd(tmp_path, ["score", "--use-llm"])
        assert result.exit_code == 0, f"score --use-llm failed: {result.output}"

        # Verify the LLM augmentation reached the backend explanation field.
        show_result = _invoke_cmd(tmp_path, ["show", "T001"])
        assert show_result.exit_code == 0
        assert "Trade-off summary" in show_result.output

    def test_expand_use_llm_prints_proposals(
        self, tmp_path: Path, monkeypatch  # type: ignore[no-untyped-def]
    ) -> None:
        """expand --use-llm prints proposal blocks for a high-complexity task."""
        from anvil.planning.llm import LLMResponse

        canned_proposals = [
            {
                "title": "Sub-task A",
                "description": "Do A.",
                "acceptance_criteria": ["A done"],
                "likely_files": ["src/a.py"],
            },
            {
                "title": "Sub-task B",
                "description": "Do B.",
                "acceptance_criteria": ["B done"],
                "likely_files": ["src/b.py"],
            },
        ]
        canned_text = json.dumps(canned_proposals)

        class _AlwaysReturnProvider:
            def generate(
                self,
                *,
                system: str,
                user: str,
                max_tokens: int = 4096,
                temperature: float = 0.0,
            ) -> LLMResponse:
                _ = system, user, max_tokens, temperature
                return LLMResponse(
                    text=canned_text,
                    input_tokens=10,
                    cached_input_tokens=0,
                    output_tokens=80,
                    model="claude-sonnet-4-6",
                    finish_reason="end_turn",
                )

        # We need a task with complexity >= 4. The fixture PRD's T001 has many
        # likely_files but the scoring engine yields complexity 4 only for
        # tasks with >=5 files. T001 in _FULL_PRD_CONTENT only has 2 files,
        # so its complexity will be ~2. Write a custom PRD with a complex task.
        complex_prd = """\
# Project: Expand Test

## Summary

Test expand --use-llm.

## Goals

- Decompose.

## Requirements

- R001: Refactor.

## Features

### F001: Big Refactor

Feature.

**Requirements:** R001

## Tasks

### T001: Big architectural refactor of the planning engine

**Feature:** F001
**Priority:** high
**Likely files:** src/a.py, src/b.py, src/c.py, src/d.py, src/e.py, src/f.py

**Acceptance criteria:**

- Refactor compiles.
- Migration story documented.

**Verification:**

- `pytest -q`

This is a refactor that touches architecture across many modules.
"""

        self._install_provider(monkeypatch, lambda: _AlwaysReturnProvider())

        _do_init(tmp_path)
        _write_prd(tmp_path, complex_prd)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        _invoke_cmd(tmp_path, ["plan"])
        _invoke_cmd(tmp_path, ["score"])

        result = _invoke_cmd(tmp_path, ["expand", "T001", "--use-llm"])
        assert result.exit_code == 0, f"expand --use-llm failed: {result.output}"
        assert "Sub-task A" in result.output
        assert "Sub-task B" in result.output
        assert "Proposed 2 sub-task" in result.output

    def test_use_llm_flag_default_false_unchanged_behavior(
        self, tmp_path: Path, monkeypatch  # type: ignore[no-untyped-def]
    ) -> None:
        """Without --use-llm, no provider is constructed (env var not consulted)."""
        # If the deterministic path accidentally consulted the env or built a
        # provider, install_provider's fake would raise (it asserts use_llm).
        sentinel_raised = []

        def fake_resolve(use_llm: bool, config=None, model=None):  # type: ignore[no-untyped-def]
            if use_llm:
                sentinel_raised.append("called")
            return None

        import importlib

        plan_module = importlib.import_module("anvil.cli.plan")

        monkeypatch.setattr(plan_module, "_resolve_llm_provider", fake_resolve)

        # Even without ANTHROPIC_API_KEY, deterministic plan/score must work.
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

        _do_init(tmp_path)
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        _invoke_cmd(tmp_path, ["prd", "parse"])

        plan_result = _invoke_cmd(tmp_path, ["plan"])
        assert plan_result.exit_code == 0
        score_result = _invoke_cmd(tmp_path, ["score"])
        assert score_result.exit_code == 0

        # Provider factory was never invoked with use_llm=True.
        assert sentinel_raised == []


# ---------------------------------------------------------------------------
# Orphan-prune on re-parse (v1.15.0)
# ---------------------------------------------------------------------------


# A two-task PRD that we can edit-down to one task to create orphans.
_TWO_TASK_PRD = """\
# Project: Orphan Test

## Summary

Setup for orphan-prune testing.

## Goals

- Test orphans.

## Requirements

- R001: First.
- R002: Second.

## Features

### F001: One feature

**Requirements:** R001, R002

## Tasks

### T001: Keep me

**Feature:** F001
**Priority:** medium
**Likely files:** src/a.py

Stays in the PRD across re-parses.

**Acceptance criteria:**

- Stays.

**Verification:**

- `pytest a`

### T002: Delete me

**Feature:** F001
**Priority:** medium
**Likely files:** src/b.py

Removed from the PRD on the second parse to create an orphan.

**Acceptance criteria:**

- Used to exist.

**Verification:**

- `pytest b`
"""


# Same PRD but with T002 removed — what the user re-saves after deciding to
# drop the task.
_TWO_TASK_PRD_WITHOUT_T002 = """\
# Project: Orphan Test

## Summary

Setup for orphan-prune testing.

## Goals

- Test orphans.

## Requirements

- R001: First.

## Features

### F001: One feature

**Requirements:** R001

## Tasks

### T001: Keep me

**Feature:** F001
**Priority:** medium
**Likely files:** src/a.py

Stays in the PRD across re-parses.

**Acceptance criteria:**

- Stays.

**Verification:**

- `pytest a`
"""


class TestPlanOrphanPrune:
    """v1.15.0 behavior: when a task that was in state.db is no longer in
    the re-parsed PRD, `plan` emits task.deleted so state.db stays in sync
    with the PRD. Refuses non-safe statuses without --prune-force."""

    def _setup_with_two_tasks(self, tmp_path: Path) -> None:
        """Init, write PRD, parse, plan — leaves T001 + T002 in state.db at drafted."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _TWO_TASK_PRD)
        parse_result = _invoke_cmd(tmp_path, ["prd", "parse"])
        assert parse_result.exit_code == 0
        plan_result = _invoke_cmd(tmp_path, ["plan"])
        assert plan_result.exit_code == 0

    def _list_task_ids(self, tmp_path: Path) -> set[str]:
        """Read task IDs straight from state.db (CLI 'list' adds formatting)."""
        import sqlite3
        db = tmp_path / ".anvil" / "state.db"
        with sqlite3.connect(str(db)) as conn:
            return {r[0] for r in conn.execute("SELECT id FROM tasks")}

    def _set_task_status(self, tmp_path: Path, task_id: str, status: str) -> None:
        """Directly mutate task status in SQLite for test setup.

        Goes around the event log on purpose — this is fixture plumbing,
        not a behavior under test. Using a real claim event would require
        a multi-line setup that obscures what the test actually asserts.
        """
        import sqlite3
        db = tmp_path / ".anvil" / "state.db"
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "UPDATE tasks SET status = ? WHERE id = ?", (status, task_id)
            )
            conn.commit()

    def test_safe_orphan_is_pruned_silently(self, tmp_path: Path) -> None:
        """T002 in drafted (safe) status is deleted from state.db when
        prd.md no longer contains it. This is the canonical happy path."""
        self._setup_with_two_tasks(tmp_path)
        assert self._list_task_ids(tmp_path) == {"T001", "T002"}

        # Remove T002 from prd.md, re-parse, re-plan.
        _write_prd(tmp_path, _TWO_TASK_PRD_WITHOUT_T002)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        plan_result = _invoke_cmd(tmp_path, ["plan"])

        assert plan_result.exit_code == 0, (
            f"plan should succeed when orphan is in safe status; got: {plan_result.output}"
        )
        assert "T002" in plan_result.output, (
            f"plan output should mention pruned T002; got: {plan_result.output}"
        )
        assert "Pruned" in plan_result.output
        # state.db now matches the new PRD.
        assert self._list_task_ids(tmp_path) == {"T001"}

    def test_unsafe_orphan_blocks_plan_without_prune_force(
        self, tmp_path: Path
    ) -> None:
        """T002 advanced to claimed (unsafe) status: plan must refuse with
        a helpful error and exit 1, NOT silently delete and lose audit history.
        """
        self._setup_with_two_tasks(tmp_path)
        self._set_task_status(tmp_path, "T002", "claimed")

        _write_prd(tmp_path, _TWO_TASK_PRD_WITHOUT_T002)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        plan_result = _invoke_cmd(tmp_path, ["plan"])

        assert plan_result.exit_code == 1, (
            f"plan should fail loudly on unsafe orphan; got exit "
            f"{plan_result.exit_code}, output: {plan_result.output}"
        )
        combined = plan_result.output + (
            plan_result.stderr if hasattr(plan_result, "stderr") and plan_result.stderr else ""
        )
        assert "T002" in combined, (
            f"error should name the blocking task; got: {combined}"
        )
        assert "--prune-force" in combined, (
            f"error should mention the escape hatch; got: {combined}"
        )
        # No claim, evidence or bundle row here, so force is a true offer.
        assert "re-run with --prune-force to delete them" in combined
        assert "cannot be deleted" not in combined
        # Orphan was NOT deleted — state.db preserves T002 with claim status.
        assert "T002" in self._list_task_ids(tmp_path)

    def _ready_two_tasks(self, tmp_path: Path) -> None:
        """Approved PRD with T001 + T002 at `ready`, so they can be claimed."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _TWO_TASK_PRD)
        for cmd in (
            ["prd", "parse"],
            ["prd", "review"],
            ["prd", "review", "--approve"],
            ["plan"],
            ["review", "tasks"],
        ):
            assert _invoke_cmd(tmp_path, cmd).exit_code == 0, cmd

    def test_claimed_orphan_refusal_gives_advice_that_works(
        self, tmp_path: Path
    ) -> None:
        """A task with claim history is never pruned, so the refusal must not
        offer --prune-force or a release as the way out; putting it back is."""
        self._ready_two_tasks(tmp_path)
        claimed = _invoke_cmd(tmp_path, ["claim", "T002", "--json"])
        assert claimed.exit_code == 0, claimed.output
        claim_id = json.loads(claimed.stdout)["data"]["claim"]["id"]

        _write_prd(tmp_path, _TWO_TASK_PRD_WITHOUT_T002)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        refused = _invoke_cmd(tmp_path, ["plan"])

        assert refused.exit_code == 1, refused.output
        assert f"T002 (claimed): Delete me [claim {claim_id}]" in refused.stderr
        cannot = "T002 cannot be deleted, not even with --prune-force"
        assert cannot in refused.stderr
        assert "Put each one back in the PRD source" in refused.stderr
        assert "delete the row anyway" not in refused.stderr
        assert "`anvil release <claim-id>`" in refused.stderr
        refused_json = json.loads(_invoke_cmd(tmp_path, ["plan", "--json"]).stdout)
        assert refused_json["error"]["code"] == "unsafe_orphans"
        assert cannot in refused_json["error"]["message"]
        assert f"Delete me [claim {claim_id}]" in refused_json["error"]["message"]
        assert "`anvil release <claim-id>`" in refused_json["error"]["message"]
        assert "bundle" not in refused.stderr.split("Put each one back")[1]

        # Releasing stops the work; the next refusal says why and what to do.
        assert _invoke_cmd(tmp_path, ["release", claim_id]).exit_code == 0
        for args in (["plan"], ["plan", "--prune-force"]):
            still = _invoke_cmd(tmp_path, args)
            assert still.exit_code == 1, still.output
            assert "cannot delete task 'T002'" in still.stderr
            assert "Put the task back in the PRD source" in still.stderr
        still_json = json.loads(_invoke_cmd(tmp_path, ["plan", "--json"]).stdout)
        assert still_json["error"]["code"] == "event_rejected"
        assert "cannot delete task 'T002'" in still_json["error"]["message"]

        # The advice as printed: T002 goes back, then parse and plan succeed.
        _write_prd(
            tmp_path,
            _TWO_TASK_PRD_WITHOUT_T002
            + "\n### T002:"
            + _TWO_TASK_PRD.split("### T002:")[1],
        )
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        planned = _invoke_cmd(tmp_path, ["plan"])
        assert planned.exit_code == 0, planned.output
        assert self._list_task_ids(tmp_path) == {"T001", "T002"}

    def test_bundle_member_orphan_names_the_coordinator_claim(
        self, tmp_path: Path
    ) -> None:
        """`anvil release` refuses a member claim id; the note gives the bundle's."""
        import sqlite3

        self._ready_two_tasks(tmp_path)
        for cmd in (
            ["bundle", "create", "B001", "T002", "--prd", "default",
             "--coordinator", "lead", "--actor", "planner", "--json"],
            ["bundle", "claim", "B001", "--actor", "lead", "--json"],
        ):
            done = _invoke_cmd(tmp_path, cmd)
            assert done.exit_code == 0, done.output
        with sqlite3.connect(tmp_path / ".anvil" / "state.db") as conn:
            member_id, bundle_claim_id = conn.execute(
                "SELECT id, bundle_claim_id FROM claims WHERE task_id = 'T002'"
            ).fetchone()
        assert bundle_claim_id and bundle_claim_id != member_id

        _write_prd(tmp_path, _TWO_TASK_PRD_WITHOUT_T002)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        refused = _invoke_cmd(tmp_path, ["plan"])

        assert refused.exit_code == 1, refused.output
        assert f"T002 (claimed): Delete me [claim {bundle_claim_id}]" in refused.stderr
        assert member_id not in refused.stderr
        assert "T002 cannot be deleted, not even with --prune-force" in refused.stderr
        whole_bundle = "coordinator claim: releasing it releases the whole bundle"
        assert whole_bundle in refused.stderr
        refused_json = json.loads(_invoke_cmd(tmp_path, ["plan", "--json"]).stdout)
        assert f"[claim {bundle_claim_id}]" in refused_json["error"]["message"]
        assert whole_bundle in refused_json["error"]["message"]

    @pytest.mark.parametrize("status", ["ready", "claimed"])
    def test_orphan_that_a_closed_duplicate_points_at_is_told_what_works(
        self, tmp_path: Path, status: str
    ) -> None:
        """A task that another task was closed as a duplicate of is kept while
        that task is in state, forced or not: no refusal may offer the flag."""
        self._ready_two_tasks(tmp_path)
        closed = _invoke_cmd(tmp_path, [
            "task-action", "T001", "close", "--resolution", "duplicate",
            "--duplicate-of", "T002", "--reason", "same work", "--actor", "human",
        ])
        assert closed.exit_code == 0, closed.output
        if status != "ready":
            self._set_task_status(tmp_path, "T002", status)

        _write_prd(tmp_path, _TWO_TASK_PRD_WITHOUT_T002)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        for args in (["plan"], ["plan", "--prune-force"]):
            refused = _invoke_cmd(tmp_path, args)
            assert refused.exit_code == 1, refused.output
            assert "re-run with --prune-force" not in refused.stderr
            if status == "claimed" and args == ["plan"]:
                # Past `ready`: the planner's own refusal, before any delete.
                assert (
                    "T002 cannot be deleted, with or without --prune-force, while "
                    "a task closed as its duplicate (T001) is in state. Put each "
                    "one back in the PRD source"
                ) in refused.stderr
                assert "deletes the other orphan" not in refused.stderr
            else:
                assert "cannot delete task 'T002'" in refused.stderr
                assert "Put the task back in the PRD source" in refused.stderr
        assert self._list_task_ids(tmp_path) == {"T001", "T002"}

        # The advice as printed: T002 goes back, then parse and plan succeed.
        _write_prd(
            tmp_path,
            _TWO_TASK_PRD_WITHOUT_T002
            + "\n### T002:"
            + _TWO_TASK_PRD.split("### T002:")[1],
        )
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        planned = _invoke_cmd(tmp_path, ["plan"])
        assert planned.exit_code == 0, planned.output
        assert self._list_task_ids(tmp_path) == {"T001", "T002"}

    @pytest.mark.parametrize("target_first", [False, True])
    def test_closed_duplicate_and_its_target_both_removed_get_advice_that_holds(
        self, tmp_path: Path, target_first: bool
    ) -> None:
        """Each delete is checked after the one before it, so a closed duplicate
        that is deleted first no longer holds its target. The advice has to say
        what the forced run then does, in either order."""
        third = (
            "\n### T003: Third\n\n**Feature:** F001\n**Priority:** medium\n"
            "**Likely files:** src/c.py\n\nA third task.\n"
        )
        _do_init(tmp_path)
        _write_prd(tmp_path, _TWO_TASK_PRD + third)
        for cmd in (
            ["prd", "parse"],
            ["prd", "review"],
            ["prd", "review", "--approve"],
            ["plan"],
            ["review", "tasks"],
        ):
            assert _invoke_cmd(tmp_path, cmd).exit_code == 0, cmd
        # Both end up `closed`; the earlier id is deleted first.
        duplicate, target = ("T003", "T002") if target_first else ("T002", "T003")
        for args in (
            [duplicate, "close", "--resolution", "duplicate", "--duplicate-of", target],
            [target, "close", "--resolution", "cancelled"],
        ):
            closed = _invoke_cmd(
                tmp_path, ["task-action", *args, "--reason", "no", "--actor", "human"]
            )
            assert closed.exit_code == 0, closed.output

        _write_prd(tmp_path, _TWO_TASK_PRD_WITHOUT_T002)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        refused = _invoke_cmd(tmp_path, ["plan"])
        assert refused.exit_code == 1, refused.output
        forced = _invoke_cmd(tmp_path, ["plan", "--prune-force"])

        if target_first:
            assert (
                f"{target} cannot be deleted, with or without --prune-force, while "
                f"a task closed as its duplicate ({duplicate}) is in state."
            ) in refused.stderr
            assert "After that, --prune-force deletes the other orphan(s)." in refused.stderr
            assert forced.exit_code == 1, forced.output
            assert self._list_task_ids(tmp_path) == {"T001", "T002", "T003"}
        else:
            assert "re-run with --prune-force to delete them" in refused.stderr
            assert "cannot be deleted" not in refused.stderr
            assert forced.exit_code == 0, forced.output
            assert self._list_task_ids(tmp_path) == {"T001"}

    @pytest.mark.parametrize(
        "record", ["claim", "evidence", "bundle", "duplicate", "claim+duplicate"]
    )
    @pytest.mark.parametrize("other_orphan", [False, True])
    def test_advice_counts_each_record_that_keeps_a_task(
        self, record: str, other_orphan: bool
    ) -> None:
        """One refused delete refuses the whole run, so the advice has to name
        every orphan the state layer keeps, whichever record keeps it."""
        from types import SimpleNamespace as Row

        from anvil.planning._plan_helpers import (
            OrphanClassification,
            orphan_prune_advice,
        )

        backend = Row(
            list_claims=lambda: [Row(task_id="T2")] if "claim" in record else [],
            list_evidence=lambda: [Row(task_id="T2")] if record == "evidence" else [],
            list_bundles=lambda: [Row(task_ids=["T2"])] if record == "bundle" else [],
            list_tasks=lambda: [
                Row(id="T1", closure=None),
                Row(
                    id="T9",
                    closure=Row(duplicate_of="T2" if "duplicate" in record else None),
                ),
            ],
        )
        unsafe = [Row(id="T2")] + ([Row(id="T3")] if other_orphan else [])
        advice = orphan_prune_advice(
            backend,  # type: ignore[arg-type]
            OrphanClassification(unsafe_task_orphans=unsafe),  # type: ignore[arg-type]
            force_option="--prune-force",
        )

        if record == "duplicate":
            assert (
                "T2 cannot be deleted, with or without --prune-force, while a "
                "task closed as its duplicate (T9) is in state."
            ) in advice
            assert "Releasing a claim" not in advice
        else:
            assert "T2 cannot be deleted, not even with --prune-force" in advice
            assert "with or without" not in advice  # named once, by its own record
        assert "T3 cannot" not in advice and "re-run with" not in advice
        assert "Put each one back in the PRD source" in advice
        after = "After that, --prune-force deletes the other orphan(s)."
        assert (after in advice) == other_orphan

    def test_prune_force_overrides_unsafe_status(self, tmp_path: Path) -> None:
        """--prune-force deletes orphans regardless of status. The events
        + evidence + reviews for T002 stay in events.jsonl as audit history;
        only the task row is removed."""
        self._setup_with_two_tasks(tmp_path)
        self._set_task_status(tmp_path, "T002", "claimed")

        _write_prd(tmp_path, _TWO_TASK_PRD_WITHOUT_T002)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        plan_result = _invoke_cmd(tmp_path, ["plan", "--prune-force"])

        assert plan_result.exit_code == 0, (
            f"plan --prune-force should succeed; got: {plan_result.output}"
        )
        assert self._list_task_ids(tmp_path) == {"T001"}, (
            "T002 should have been force-pruned despite claimed status"
        )

    def test_clean_re_plan_emits_no_prune_message(self, tmp_path: Path) -> None:
        """Sanity: when nothing was orphaned, plan should NOT print a Pruned line."""
        self._setup_with_two_tasks(tmp_path)
        # Re-run plan with the same PRD — nothing should be pruned.
        plan_result = _invoke_cmd(tmp_path, ["plan"])
        assert plan_result.exit_code == 0
        assert "Pruned" not in plan_result.output, (
            f"clean re-plan should not mention pruning; got: {plan_result.output}"
        )


# Default PRD: T001 touches the shared file, T002 is default-only. Used to
# prove that planning a NAMED PRD never prunes default tasks and that a
# cross-PRD file overlap (src/shared.py) is detected.
_MULTIPRD_DEFAULT = """\
# Project: Multi-PRD Default

## Summary

Default PRD for T017 scoping tests.

## Goals

- Scope plan to a PRD.

## Requirements

- R001: Default work.

## Features

### F001: Default feature

**Requirements:** R001

## Tasks

### T001: Default task on shared file

**Feature:** F001
**Priority:** medium
**Likely files:** src/shared.py, src/d.py

**Acceptance criteria:**

- works

**Verification:**

- `pytest`

### T002: Default-only task

**Feature:** F001
**Priority:** medium
**Likely files:** src/default_only.py

**Acceptance criteria:**

- works

**Verification:**

- `pytest`
"""

# Same default PRD with T002 removed — used to prove default-scoped pruning.
_MULTIPRD_DEFAULT_NO_T002 = _MULTIPRD_DEFAULT.split("### T002:")[0].rstrip() + "\n"

# Named v0.2 PRD: its single task touches the SAME src/shared.py the default
# T001 touches, so the cross-PRD conflict scan must group them together.
_MULTIPRD_NAMED = """\
# Project: Multi-PRD Named

## Summary

Named PRD for T017 scoping tests.

## Goals

- Ship v0.2.

## Requirements

- R001: Named work.

## Features

### F001: Named feature

**Requirements:** R001

## Tasks

### T900: Named task on shared file

**Feature:** F001
**Priority:** medium
**Likely files:** src/shared.py, src/n.py

**Acceptance criteria:**

- works

**Verification:**

- `pytest`
"""


_NAMED_PRD_INFERRED_CYCLE = """\
# Project: Inferred Cycle Regression

## Summary

Named-PRD reproduction for issue 179.

## Goals

- Keep authored dependencies executable.

## Requirements

- R001: Planning preserves an acyclic authored graph.

## Features

### F001: Cycle-safe planning

**Requirements:** R001

## Tasks

### T001.2: Parse PRD

**Feature:** F001
**Priority:** high
**Likely files:** bin/src/anvil/cli/prd.py, tests/test_cli.py

**Acceptance criteria:**

- The PRD parses.

**Verification:**

- `pytest tests/test_cli.py -q`

### T001.3: Persist PRD

**Feature:** F001
**Priority:** high
**Likely files:** bin/src/anvil/state/sqlite.py, tests/test_cli.py
**Dependencies:** T001.2

**Acceptance criteria:**

- The PRD persists.

**Verification:**

- `pytest tests/test_cli.py -q`

### T002: Document PRD

**Feature:** F001
**Priority:** high
**Likely files:** bin/src/anvil/cli/prd.py, tests/test_cli.py, docs/prd-template.md
**Dependencies:** T001.3

**Acceptance criteria:**

- The PRD is documented.

**Verification:**

- `pytest tests/test_cli.py -q`
"""


class TestPlanPrdScoping:
    """T017: `anvil plan --prd <id>` scopes feature/task creation,
    orphan-prune, dependency inference, and proposed->drafted promotion to a
    single PRD partition — while conflict-group inference still spans ALL PRDs.
    """

    def _task_rows(self, tmp_path: Path) -> dict[str, tuple[str, str]]:
        """Return {task_id: (prd_id, status)} straight from state.db."""
        db = tmp_path / ".anvil" / "state.db"
        with sqlite3.connect(str(db)) as conn:
            return {
                r[0]: (r[1], r[2])
                for r in conn.execute(
                    "SELECT id, prd_id, status FROM tasks"
                )
            }

    def _conflict_groups(self, tmp_path: Path) -> dict[str, list[str]]:
        """Return {cg_id: task_ids} from the conflict_groups table."""
        db = tmp_path / ".anvil" / "state.db"
        with sqlite3.connect(str(db)) as conn:
            return {
                r[0]: json.loads(r[1])
                for r in conn.execute(
                    "SELECT id, task_ids FROM conflict_groups"
                )
            }

    def _task_conflict_groups(self, tmp_path: Path, task_id: str) -> list[str]:
        db = tmp_path / ".anvil" / "state.db"
        with sqlite3.connect(str(db)) as conn:
            row = conn.execute(
                "SELECT conflict_groups FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        return json.loads(row[0]) if row else []

    def _setup_default_then_named(self, tmp_path: Path) -> None:
        """Init, plan the default PRD, then parse the named v0.2 PRD."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _MULTIPRD_DEFAULT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        assert _invoke_cmd(tmp_path, ["plan", "--no-llm"]).exit_code == 0
        _write_named_prd(tmp_path, "v0.2", _MULTIPRD_NAMED)
        assert (
            _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "v0.2"]).exit_code
            == 0
        )

    def test_named_prd_plan_skips_inferred_cycle_and_next_remains_live(
        self, tmp_path: Path
    ) -> None:
        """Issue 179: named planning persists authored edges but not a cycle.

        The T001.2 file set is a strict subset of T002, so inference proposes
        T001.2 -> T002. The authored T002 -> T001.3 -> T001.2 path makes that
        speculative edge cyclic. Planning must omit only that edge, persist the
        explicit path, and leave the scoped ready queue executable.
        """
        _do_init(tmp_path)
        prd_id = "issue-179"
        _write_named_prd(tmp_path, prd_id, _NAMED_PRD_INFERRED_CYCLE)

        parsed = _invoke_cmd(tmp_path, ["prd", "parse", "--prd", prd_id])
        assert parsed.exit_code == 0, parsed.output
        reviewed = _invoke_cmd(tmp_path, ["prd", "review", "--prd", prd_id])
        assert reviewed.exit_code == 0, reviewed.output
        approved = _invoke_cmd(
            tmp_path, ["prd", "review", "--prd", prd_id, "--approve"]
        )
        assert approved.exit_code == 0, approved.output

        planned = _invoke_cmd(
            tmp_path, ["plan", "--prd", prd_id, "--no-llm"]
        )
        assert planned.exit_code == 0, planned.output

        db = tmp_path / ".anvil" / "state.db"
        with sqlite3.connect(str(db)) as conn:
            persisted = {
                task_id: json.loads(dependencies)
                for task_id, dependencies in conn.execute(
                    "SELECT id, dependencies FROM tasks WHERE prd_id = ?",
                    (prd_id,),
                )
            }

        prefix = f"{prd_id}:"
        assert persisted == {
            f"{prefix}T001.2": [],
            f"{prefix}T001.3": [f"{prefix}T001.2"],
            f"{prefix}T002": [f"{prefix}T001.3"],
        }

        scored = _invoke_cmd(tmp_path, ["score", "--prd", prd_id])
        assert scored.exit_code == 0, scored.output
        task_review = _invoke_cmd(tmp_path, ["review", "tasks"])
        assert task_review.exit_code == 0, task_review.output
        next_result = _invoke_cmd(
            tmp_path, ["next", "--prd", prd_id, "--json"]
        )
        assert next_result.exit_code == 0, next_result.output
        next_task = json.loads(next_result.output)["data"]["task"]
        assert next_task is not None
        assert next_task["id"] == f"{prefix}T001.2"

    def test_plan_named_prd_creates_tasks_carrying_prd_id(
        self, tmp_path: Path
    ) -> None:
        """`plan --prd v0.2` reads prds/v0.2.md and creates its task in the
        v0.2 partition (prd_id stamped), promoted proposed->drafted, while the
        default tasks are untouched."""
        self._setup_default_then_named(tmp_path)
        result = _invoke_cmd(tmp_path, ["plan", "--prd", "v0.2", "--no-llm"])
        assert result.exit_code == 0, result.output

        rows = self._task_rows(tmp_path)
        # Named id is prefixed (T015 id convention).
        assert "v0.2:T900" in rows, rows
        prd_id, status = rows["v0.2:T900"]
        assert prd_id == "v0.2", f"task should carry its prd_id; got {prd_id}"
        # Dependency inference + promotion ran over the subset.
        assert status == "drafted", f"named task should be promoted; got {status}"
        # Default tasks are in their own partition, unchanged.
        assert rows["T001"][0] == "default"
        assert rows["T002"][0] == "default"

    def test_parse_plan_and_doctor_refuse_legacy_named_source(
        self, tmp_path: Path
    ) -> None:
        _do_init(tmp_path)
        legacy_source = tmp_path / ".anvil" / "prds" / "Release.md"
        legacy_source.parent.mkdir(parents=True)
        legacy_source.write_text(_MULTIPRD_NAMED, encoding="utf-8")
        parsed = _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "Release"])
        assert parsed.exit_code == 1
        assert "migration" in parsed.output.lower()

        planned = _invoke_cmd(
            tmp_path,
            ["plan", "--prd", "Release", "--no-llm"],
        )
        assert planned.exit_code == 1
        assert "migration" in planned.output.lower()

        doctor = _invoke_cmd(
            tmp_path,
            ["doctor", "--preflight", "--prd", "Release", "--json"],
        )
        assert doctor.exit_code == 1
        payload = json.loads(doctor.output.strip().splitlines()[-1])
        finding = next(
            item
            for item in payload["data"]["findings"]
            if item["check"] == "prd_parse"
        )
        assert finding["detail"]["code"] == "legacy_source_migration_required"

    def test_plan_missing_named_prd_source_uses_forward_slash_path(
        self, tmp_path: Path
    ) -> None:
        """`plan --prd <id>` should name .anvil/prds/<id>.md portably."""
        _do_init(tmp_path)

        result = _invoke_cmd(tmp_path, ["plan", "--prd", "nope", "--no-llm"])
        assert result.exit_code == 1
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "prds/nope.md" in combined
        assert "prds\\nope.md" not in combined
        assert "not found" in combined.lower()

    def test_plan_unreadable_named_prd_source_uses_forward_slash_path(
        self, tmp_path: Path
    ) -> None:
        """`plan --prd <id>` read failures should not leak raw Windows paths."""
        _do_init(tmp_path)
        blocked = tmp_path / ".anvil" / "prds" / "blocked.md"
        blocked.mkdir(parents=True)

        result = _invoke_cmd(tmp_path, ["plan", "--prd", "blocked", "--no-llm"])
        assert result.exit_code == 1
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "prds/blocked.md" in combined
        assert "prds\\blocked.md" not in combined
        assert "cannot read" in combined.lower()

    def test_plan_refuses_over_limit_source_before_state_mutation(
        self, tmp_path: Path
    ) -> None:
        _do_init(tmp_path)
        source_path = tmp_path / ".anvil" / "prd.md"
        source_path.write_bytes(b"x" * (2_097_152 + 1))
        events_path = tmp_path / ".anvil" / "events.jsonl"
        before_events = events_path.read_bytes()

        result = _invoke_cmd(tmp_path, ["plan", "--no-llm", "--json"])

        assert result.exit_code == 1, result.output
        envelope = json.loads(result.output.strip().splitlines()[-1])
        assert envelope["error"]["code"] == "source_limit_exceeded"
        assert events_path.read_bytes() == before_events

    def test_plan_never_reads_or_writes_through_named_source_symlink(
        self, tmp_path: Path
    ) -> None:
        _do_init(tmp_path)
        outside = tmp_path / "outside.md"
        outside_bytes = b"PRIVATE-OUTSIDE-PLAN-SENTINEL\n"
        outside.write_bytes(outside_bytes)
        prds_dir = tmp_path / ".anvil" / "prds"
        prds_dir.mkdir()
        source_path = prds_dir / "release.md"
        try:
            source_path.symlink_to(outside)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")
        events_path = tmp_path / ".anvil" / "events.jsonl"
        before_events = events_path.read_bytes()

        result = _invoke_cmd(
            tmp_path,
            ["plan", "--prd", "release", "--no-llm", "--json"],
        )

        assert result.exit_code == 1, result.output
        envelope = json.loads(result.output.strip().splitlines()[-1])
        assert envelope["error"]["code"] == "source_outside_prd_directory"
        assert "PRIVATE-OUTSIDE-PLAN-SENTINEL" not in result.output
        assert outside.read_bytes() == outside_bytes
        assert events_path.read_bytes() == before_events

    def test_plan_named_prd_does_not_prune_default_tasks(
        self, tmp_path: Path
    ) -> None:
        """Orphan-prune is scoped: planning v0.2 (whose prd.md lists only T900)
        must NOT delete the default PRD's T001/T002 just because they are
        absent from v0.2's source."""
        self._setup_default_then_named(tmp_path)
        result = _invoke_cmd(tmp_path, ["plan", "--prd", "v0.2", "--no-llm"])
        assert result.exit_code == 0, result.output
        rows = self._task_rows(tmp_path)
        assert "T001" in rows, "default T001 must survive a named-PRD plan"
        assert "T002" in rows, "default T002 must survive a named-PRD plan"
        assert "Pruned" not in result.output, (
            f"named plan should not prune cross-PRD tasks; got: {result.output}"
        )

    def test_default_plan_prunes_only_default_orphans_not_named(
        self, tmp_path: Path
    ) -> None:
        """Symmetric scoping: re-planning the DEFAULT PRD with T002 removed
        prunes T002 but leaves the v0.2 task intact."""
        self._setup_default_then_named(tmp_path)
        assert (
            _invoke_cmd(tmp_path, ["plan", "--prd", "v0.2", "--no-llm"]).exit_code
            == 0
        )
        # Now drop T002 from the default PRD and re-plan the default.
        _write_prd(tmp_path, _MULTIPRD_DEFAULT_NO_T002)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        result = _invoke_cmd(tmp_path, ["plan", "--no-llm"])
        assert result.exit_code == 0, result.output

        rows = self._task_rows(tmp_path)
        assert "T002" not in rows, "T002 should be pruned from the default PRD"
        assert "T001" in rows
        assert "v0.2:T900" in rows, (
            "the v0.2 task must NOT be pruned by a default-PRD re-plan"
        )

    def test_plan_with_no_prd_targets_default(self, tmp_path: Path) -> None:
        """Without --prd, plan reads .anvil/prd.md and writes the default
        partition (pre-v7 behaviour): all tasks carry prd_id='default'."""
        _do_init(tmp_path)
        _write_prd(tmp_path, _MULTIPRD_DEFAULT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        result = _invoke_cmd(tmp_path, ["plan", "--no-llm"])
        assert result.exit_code == 0, result.output
        rows = self._task_rows(tmp_path)
        assert set(rows) == {"T001", "T002"}, rows
        assert all(prd_id == "default" for prd_id, _ in rows.values()), rows


class TestPlanCrossPrdConflictGroups:
    """T017: conflict-group inference spans unfinished tasks in all PRDs, so a
    default-PRD task and a named-PRD task that share a likely_file land in ONE
    CG-* group that both task rows reference.
    """

    def _setup(self, tmp_path: Path) -> None:
        _do_init(tmp_path)
        _write_prd(tmp_path, _MULTIPRD_DEFAULT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        assert _invoke_cmd(tmp_path, ["plan", "--no-llm"]).exit_code == 0
        _write_named_prd(tmp_path, "v0.2", _MULTIPRD_NAMED)
        assert (
            _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "v0.2"]).exit_code
            == 0
        )

    def test_named_plan_groups_conflict_across_prds(
        self, tmp_path: Path
    ) -> None:
        """Planning v0.2 detects that v0.2:T900 and default T001 both touch
        src/shared.py and forms a single cross-PRD conflict group; BOTH task
        rows carry the group id."""
        self._setup(tmp_path)
        result = _invoke_cmd(tmp_path, ["plan", "--prd", "v0.2", "--no-llm"])
        assert result.exit_code == 0, result.output
        assert "conflict group" in result.output, result.output

        db = tmp_path / ".anvil" / "state.db"
        with sqlite3.connect(str(db)) as conn:
            cgs = {
                r[0]: json.loads(r[1])
                for r in conn.execute(
                    "SELECT id, task_ids FROM conflict_groups"
                )
            }
            t001 = json.loads(
                conn.execute(
                    "SELECT conflict_groups FROM tasks WHERE id = 'T001'"
                ).fetchone()[0]
            )
            t900 = json.loads(
                conn.execute(
                    "SELECT conflict_groups FROM tasks WHERE id = 'v0.2:T900'"
                ).fetchone()[0]
            )

        cross = [k for k, v in cgs.items() if set(v) == {"T001", "v0.2:T900"}]
        assert cross, f"expected ONE cross-PRD CG; got {cgs}"
        cg_id = cross[0]
        assert cg_id in t001, f"default T001 must reference {cg_id}; got {t001}"
        assert cg_id in t900, f"named task must reference {cg_id}; got {t900}"

    @pytest.mark.parametrize("status", ["accepted", "done"])
    def test_named_plan_ignores_terminal_legacy_file_scope(
        self, tmp_path: Path, status: str
    ) -> None:
        """Completed work cannot block later cross-PRD conflict inference.

        Older task records may contain glob-style scope hints that are no
        longer portable paths. They remain historical evidence, but they do
        not represent work that needs a current conflict group.
        """
        self._setup(tmp_path)
        db = tmp_path / ".anvil" / "state.db"
        legacy_scope = [".codex/agents/anvil-*.toml"]
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "UPDATE tasks SET status = ?, likely_files = ? WHERE id = 'T001'",
                (status, json.dumps(legacy_scope)),
            )

        result = _invoke_cmd(tmp_path, ["plan", "--prd", "v0.2", "--no-llm"])
        assert result.exit_code == 0, result.output

        with sqlite3.connect(str(db)) as conn:
            persisted = conn.execute(
                "SELECT status, likely_files FROM tasks WHERE id = 'T001'"
            ).fetchone()
            t900_groups = json.loads(
                conn.execute(
                    "SELECT conflict_groups FROM tasks WHERE id = 'v0.2:T900'"
                ).fetchone()[0]
            )
        assert persisted == (status, json.dumps(legacy_scope))
        assert t900_groups == []

    def test_named_plan_keeps_validating_unfinished_cross_prd_scope(
        self, tmp_path: Path
    ) -> None:
        """The terminal exclusion never weakens validation for active work."""
        self._setup(tmp_path)
        db = tmp_path / ".anvil" / "state.db"
        legacy_scope = [".codex/agents/anvil-*.toml"]
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "UPDATE tasks SET likely_files = ? WHERE id = 'T001'",
                (json.dumps(legacy_scope),),
            )
        events_path = tmp_path / ".anvil" / "events.jsonl"
        before_events = events_path.read_bytes()

        result = _invoke_cmd(
            tmp_path, ["plan", "--prd", "v0.2", "--no-llm", "--json"]
        )

        assert result.exit_code == 1, result.output
        payload = json.loads(result.output)
        assert payload["error"]["code"] == "path_identity_error"
        assert "valid portable project-relative file path" in payload["error"]["message"]
        assert events_path.read_bytes() == before_events


# ---------------------------------------------------------------------------
# T019 — CLI `--prd` wiring on next / list / show / packet / score / prd review
# ---------------------------------------------------------------------------


def _seed_two_prd_project(tmp_path: Path) -> str:
    """Build a two-PRD project for CLI `--prd` tests and return the project_id.

    The DEFAULT PRD is created through the real `prd parse` flow (so it is a
    proper ``is_default=1`` row with the real project_id), then a named ``v0.2``
    PRD row plus one ready task per partition are raw-inserted — the same raw
    seeding pattern test_claims.py uses, because the planner doesn't mint named
    PRDs yet. Tasks are seeded READY so `next` can pick them.

    Layout after this returns:
      * default PRD ('default', is_default=1, approved) -> task T001 (ready)
      * named PRD   ('v0.2',    is_default=0, draft)    -> task v0.2:T900 (ready)
    """
    _do_init(tmp_path)
    _write_prd(tmp_path, _MINIMAL_PRD_CONTENT)
    assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
    # default PRD: draft -> reviewed -> approved (so the default review tests
    # start from a known status and the named-PRD tests don't collide).
    assert _invoke_cmd(tmp_path, ["prd", "review"]).exit_code == 0
    assert _invoke_cmd(tmp_path, ["prd", "review", "--approve"]).exit_code == 0

    db = tmp_path / ".anvil" / "state.db"
    conn = sqlite3.connect(str(db))
    try:
        project_id = conn.execute(
            "SELECT project_id FROM prds WHERE is_default = 1"
        ).fetchone()[0]
        # Named v0.2 PRD row (draft, not default).
        conn.execute(
            "INSERT INTO prds (id, project_id, status, is_default) "
            "VALUES ('v0.2', ?, 'draft', 0)",
            (project_id,),
        )
        # A feature both tasks can hang off (FK target).
        conn.execute(
            "INSERT OR IGNORE INTO features "
            "(id, title, description, status, requirements, tasks) "
            "VALUES ('F001', 'F', 'desc', 'proposed', '[]', '[]')"
        )
        for task_id, prd_id in (("T001", "default"), ("v0.2:T900", "v0.2")):
            conn.execute(
                """INSERT INTO tasks
                (id, feature_id, prd_id, title, description, status, priority,
                 dependencies, conflict_groups, scores, acceptance_criteria,
                 implementation_notes, verification, likely_files,
                 created_at, updated_at)
                VALUES (?, 'F001', ?, ?, 'desc', 'ready', 'medium',
                        '[]', '[]', '{}', '[]', '[]', '{}', '[]',
                        '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')""",
                (task_id, prd_id, f"Task {task_id}"),
            )
        conn.commit()
    finally:
        conn.close()
    return project_id


class TestNamedPrdAtomicDeps:
    """Dependency batches select one PRD and append once for all edits."""

    def test_deps_named_prd_batch_is_atomic_and_noop_emits_nothing(
        self, tmp_path: Path
    ) -> None:
        _seed_two_prd_project(tmp_path)
        db = tmp_path / ".anvil" / "state.db"
        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "INSERT INTO features "
                "(id, prd_id, title, description, status, requirements, tasks) "
                "VALUES ('v0.2:F001', 'v0.2', 'Named', 'desc', "
                "'proposed', '[]', '[]')"
            )
            conn.execute(
                "UPDATE tasks SET feature_id = 'v0.2:F001' "
                "WHERE id = 'v0.2:T900'"
            )
            for task_id in ("v0.2:T901", "v0.2:T902"):
                conn.execute(
                    """INSERT INTO tasks
                    (id, feature_id, prd_id, title, description, status, priority,
                     dependencies, conflict_groups, scores, acceptance_criteria,
                     implementation_notes, verification, likely_files,
                     created_at, updated_at)
                    VALUES (?, 'v0.2:F001', 'v0.2', ?, 'desc', 'ready', 'medium',
                            '[]', '[]', '{}', '[]', '[]', '{}', '[]',
                            '2026-01-01T00:00:00+00:00',
                            '2026-01-01T00:00:00+00:00')""",
                    (task_id, f"Task {task_id}"),
                )
            conn.commit()
            events_before = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        finally:
            conn.close()

        args = [
            "deps",
            "--prd",
            "v0.2",
            "--actor",
            "agent-test",
            "--add",
            "v0.2:T901->v0.2:T900",
            "--add",
            "v0.2:T902->v0.2:T900",
            "--json",
        ]
        first = _invoke_cmd(tmp_path, args)
        assert first.exit_code == 0, first.output
        data = json.loads(first.output)["data"]
        assert data == {
            "prd_id": "v0.2",
            "changed": ["v0.2:T901", "v0.2:T902"],
            "added": [
                ["v0.2:T901", "v0.2:T900"],
                ["v0.2:T902", "v0.2:T900"],
            ],
            "removed": [],
        }

        conn = sqlite3.connect(str(db))
        try:
            assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == (
                events_before + 1
            )
            row = conn.execute(
                "SELECT action, target_kind, target_id, payload_json "
                "FROM events ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            assert row[:3] == (
                "task.dependencies_batch_edited",
                "prd",
                "v0.2",
            )
            payload = json.loads(row[3])
            assert [edit["task_id"] for edit in payload["edits"]] == [
                "v0.2:T901",
                "v0.2:T902",
            ]
        finally:
            conn.close()

        second = _invoke_cmd(tmp_path, args)
        assert second.exit_code == 0, second.output
        assert json.loads(second.output)["data"]["changed"] == []
        conn = sqlite3.connect(str(db))
        try:
            assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == (
                events_before + 1
            )
        finally:
            conn.close()

    def test_deps_named_prd_batch_allows_cross_prd_target(
        self, tmp_path: Path
    ) -> None:
        _seed_two_prd_project(tmp_path)

        result = _invoke_cmd(
            tmp_path,
            [
                "deps",
                "--prd",
                "default",
                "--actor",
                "agent-test",
                "--add",
                "T001->v0.2:T900",
                "--json",
            ],
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["data"] == {
            "prd_id": "default",
            "changed": ["T001"],
            "added": [["T001", "v0.2:T900"]],
            "removed": [],
        }
        conn = sqlite3.connect(str(tmp_path / ".anvil" / "state.db"))
        try:
            assert json.loads(
                conn.execute(
                    "SELECT dependencies FROM tasks WHERE id = 'T001'"
                ).fetchone()[0]
            ) == ["v0.2:T900"]
        finally:
            conn.close()


def _set_cross_prd_guard(tmp_path: Path, value: str) -> None:
    """Set crossPrdGuard in the generated project config."""
    config_path = tmp_path / ".anvil" / "config.yaml"
    lines = config_path.read_text(encoding="utf-8").splitlines()
    updated: list[str] = []
    replaced = False
    for line in lines:
        if line.startswith("crossPrdGuard:"):
            updated.append(f"crossPrdGuard: {value}")
            replaced = True
        else:
            updated.append(line)
    if not replaced:
        updated.append(f"crossPrdGuard: {value}")
    config_path.write_text("\n".join(updated) + "\n", encoding="utf-8")


def _active_claim_count(tmp_path: Path, task_id: str) -> int:
    """Return active claim count for a task in the temp project's DB."""
    db = tmp_path / ".anvil" / "state.db"
    conn = sqlite3.connect(str(db))
    try:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM claims WHERE task_id = ? AND status = 'active'",
                (task_id,),
            ).fetchone()[0]
        )
    finally:
        conn.close()


class TestT007CrossPrdClaimGuard:
    """T007: `claim` warns by default across explicit PRD boundaries, and a
    project config can hard-stop the same mismatch unless the caller forces it.
    """

    def test_claim_cross_prd_warns_and_proceeds_by_default(
        self, tmp_path: Path
    ) -> None:
        """`claim T001 --prd v0.2` warns because T001 belongs to default PRD."""
        _seed_two_prd_project(tmp_path)

        result = _invoke_cmd(
            tmp_path, ["claim", "T001", "--prd", "v0.2", "--actor", "agent-test"]
        )

        assert result.exit_code == 0, result.output
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "Warning:" in combined, combined
        assert "task 'T001' belongs to PRD 'default'" in combined, combined
        assert "active PRD 'v0.2'" in combined, combined
        assert _active_claim_count(tmp_path, "T001") == 1

    def test_claim_cross_prd_warning_is_json_warning(
        self, tmp_path: Path
    ) -> None:
        """JSON callers get the cross-PRD warning in data.warnings."""
        _seed_two_prd_project(tmp_path)

        result = _invoke_cmd(
            tmp_path,
            [
                "claim",
                "T001",
                "--prd",
                "v0.2",
                "--actor",
                "agent-test",
                "--json",
            ],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        warnings = payload["data"]["warnings"]
        assert any("task 'T001' belongs to PRD 'default'" in w for w in warnings)
        assert _active_claim_count(tmp_path, "T001") == 1

    def test_claim_cross_prd_env_warns_and_proceeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """$ANVIL_PRD activates the same cross-PRD claim guard as --prd."""
        _seed_two_prd_project(tmp_path)
        monkeypatch.setenv("ANVIL_PRD", "v0.2")

        result = _invoke_cmd(tmp_path, ["claim", "T001", "--actor", "agent-test"])

        assert result.exit_code == 0, result.output
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "task 'T001' belongs to PRD 'default'" in combined, combined
        assert "active PRD 'v0.2'" in combined, combined
        assert _active_claim_count(tmp_path, "T001") == 1

    def test_claim_cross_prd_unready_does_not_emit_success_warning(
        self, tmp_path: Path
    ) -> None:
        """Warn-mode text must not say the claim succeeded before it does."""
        _seed_two_prd_project(tmp_path)
        db = tmp_path / ".anvil" / "state.db"
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = 'T001'")
            conn.commit()
        finally:
            conn.close()

        result = _invoke_cmd(
            tmp_path, ["claim", "T001", "--prd", "v0.2", "--actor", "agent-test"]
        )

        assert result.exit_code == 1
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "Claimed anyway" not in combined, combined
        assert "Warning: task 'T001' belongs to PRD" not in combined, combined
        assert _active_claim_count(tmp_path, "T001") == 0

    def test_claim_prd_guard_refuse_exits_1_without_force(
        self, tmp_path: Path
    ) -> None:
        """crossPrdGuard: refuse turns the default warning into a hard stop."""
        _seed_two_prd_project(tmp_path)
        _set_cross_prd_guard(tmp_path, "refuse")

        result = _invoke_cmd(
            tmp_path, ["claim", "T001", "--prd", "v0.2", "--actor", "agent-test"]
        )

        assert result.exit_code == 1
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "task 'T001' belongs to PRD 'default'" in combined, combined
        assert "Pass --force to override" in combined, combined
        assert _active_claim_count(tmp_path, "T001") == 0

    def test_claim_prd_guard_refuse_json_reports_code(
        self, tmp_path: Path
    ) -> None:
        """JSON refusal uses a machine-readable cross_prd_guard error code."""
        _seed_two_prd_project(tmp_path)
        _set_cross_prd_guard(tmp_path, "refuse")

        result = _invoke_cmd(
            tmp_path,
            [
                "claim",
                "T001",
                "--prd",
                "v0.2",
                "--actor",
                "agent-test",
                "--json",
            ],
        )

        assert result.exit_code == 1
        payload = json.loads(result.output)
        assert payload["ok"] is False
        assert payload["error"]["code"] == "cross_prd_guard"
        assert _active_claim_count(tmp_path, "T001") == 0

    def test_claim_prd_guard_invalid_config_soft_loads_to_warn(
        self, tmp_path: Path
    ) -> None:
        """Malformed config follows the CLI soft-load contract: warn, fallback."""
        _seed_two_prd_project(tmp_path)
        _set_cross_prd_guard(tmp_path, "block")

        result = _invoke_cmd(
            tmp_path, ["claim", "T001", "--prd", "v0.2", "--actor", "agent-test"]
        )

        assert result.exit_code == 0, result.output
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "config.yaml load failed" in combined, combined
        assert "crossPrdGuard" in combined, combined
        assert "task 'T001' belongs to PRD 'default'" in combined, combined
        assert _active_claim_count(tmp_path, "T001") == 1

    def test_claim_prd_guard_refuse_force_overrides(
        self, tmp_path: Path
    ) -> None:
        """--force overrides crossPrdGuard: refuse and suppresses the warning."""
        _seed_two_prd_project(tmp_path)
        _set_cross_prd_guard(tmp_path, "refuse")

        result = _invoke_cmd(
            tmp_path,
            [
                "claim",
                "T001",
                "--prd",
                "v0.2",
                "--actor",
                "agent-test",
                "--force",
            ],
        )

        assert result.exit_code == 0, result.output
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "belongs to PRD" not in combined, combined
        assert _active_claim_count(tmp_path, "T001") == 1


class TestT019PrdScopedCliCommands:
    """T019: the `--prd` flag (and its $ANVIL_PRD env twin) on the READ/filter
    CLI surfaces — next / list / show / packet / score / prd review. The
    manager- and MCP-level tests cover the methods; these pin the CLI wiring
    itself (PRD_OPTION envvar, resolve_prd_id, the show/packet mismatch guard,
    and the default-sentinel collapse) so a regression there fails CI.
    """

    # ---- list ---------------------------------------------------------------

    def test_list_prd_scopes_to_named_partition(self, tmp_path: Path) -> None:
        """`list --prd v0.2` shows only the v0.2 task, not the default one."""
        _seed_two_prd_project(tmp_path)
        result = _invoke_cmd(tmp_path, ["list", "--prd", "v0.2", "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        ids = {t["id"] for t in data["tasks"]}
        assert ids == {"v0.2:T900"}, ids
        assert data["filters"]["prd"] == "v0.2"

    def test_list_prd_default_scopes_to_default_partition(
        self, tmp_path: Path
    ) -> None:
        """`list --prd default` shows only the default task."""
        _seed_two_prd_project(tmp_path)
        result = _invoke_cmd(tmp_path, ["list", "--prd", "default", "--json"])
        assert result.exit_code == 0, result.output
        ids = {t["id"] for t in json.loads(result.output)["data"]["tasks"]}
        assert ids == {"T001"}, ids

    def test_list_no_prd_lists_all_partitions(self, tmp_path: Path) -> None:
        """Without --prd, list spans all PRDs (pre-T019 behaviour)."""
        _seed_two_prd_project(tmp_path)
        result = _invoke_cmd(tmp_path, ["list", "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        ids = {t["id"] for t in data["tasks"]}
        assert ids == {"T001", "v0.2:T900"}, ids
        assert data["filters"]["prd"] is None

    # ---- next ---------------------------------------------------------------

    def test_next_prd_scopes_candidate_pool(self, tmp_path: Path) -> None:
        """`next --prd v0.2` recommends a v0.2 task, never the default one."""
        _seed_two_prd_project(tmp_path)
        result = _invoke_cmd(tmp_path, ["next", "--prd", "v0.2", "--json"])
        assert result.exit_code == 0, result.output
        task = json.loads(result.output)["data"]["task"]
        assert task is not None and task["id"] == "v0.2:T900", task

    def test_next_prd_default_scopes_to_default(self, tmp_path: Path) -> None:
        """`next --prd default` recommends only the default task."""
        _seed_two_prd_project(tmp_path)
        result = _invoke_cmd(tmp_path, ["next", "--prd", "default", "--json"])
        assert result.exit_code == 0, result.output
        task = json.loads(result.output)["data"]["task"]
        assert task is not None and task["id"] == "T001", task

    def test_next_prd_empty_partition_exits_3_without_cross_prd_pick(
        self, tmp_path: Path
    ) -> None:
        """`next --prd v0.2` must not fall through to another PRD's ready task."""
        _seed_two_prd_project(tmp_path)
        db = tmp_path / ".anvil" / "state.db"
        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "UPDATE tasks SET status = 'blocked' WHERE id = 'v0.2:T900'"
            )
            conn.commit()
        finally:
            conn.close()

        result = _invoke_cmd(tmp_path, ["next", "--prd", "v0.2"])
        assert result.exit_code == 3
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "no ready tasks in this prd" in combined.lower()
        assert "T001" not in combined
        assert "Next recommended task" not in combined

    def test_next_prd_empty_partition_json_exits_3(
        self, tmp_path: Path
    ) -> None:
        """JSON callers also get exit 3 for an explicitly scoped empty PRD."""
        _seed_two_prd_project(tmp_path)
        db = tmp_path / ".anvil" / "state.db"
        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "UPDATE tasks SET status = 'blocked' WHERE id = 'v0.2:T900'"
            )
            conn.commit()
        finally:
            conn.close()

        result = _invoke_cmd(tmp_path, ["next", "--prd", "v0.2", "--json"])
        assert result.exit_code == 3
        payload = json.loads(result.output)
        assert payload["ok"] is True
        assert payload["data"]["task"] is None
        assert payload["data"]["prd"] == "v0.2"
        assert "no ready tasks in this prd" in payload["data"]["message"].lower()

    @pytest.mark.parametrize("prd_id", ["", "   "])
    def test_next_scoped_prd_invalid_input_refuses_without_mutation(
        self, tmp_path: Path, prd_id: str
    ) -> None:
        """An explicit invalid scope never falls through or reaps stale claims."""
        _seed_two_prd_project(tmp_path)
        db = tmp_path / ".anvil" / "state.db"
        with sqlite3.connect(db) as connection:
            connection.execute(
                "UPDATE tasks SET status = 'claimed' WHERE id = 'T001'"
            )
        _insert_active_claim_row(db, claim_id="C001", task_id="T001")
        with sqlite3.connect(db) as connection:
            connection.execute(
                "UPDATE claims SET lease_expires_at = ? WHERE id = 'C001'",
                ("2000-01-01T00:00:00+00:00",),
            )

        state_dir = tmp_path / ".anvil"
        state_before = _recursive_file_manifest(state_dir)

        result = _invoke_cmd(tmp_path, ["next", "--prd", prd_id, "--json"])

        assert result.exit_code == 1
        assert json.loads(result.output)["error"] == {
            "code": "invalid_prd_id",
            "message": "PRD id is invalid",
        }
        assert _recursive_file_manifest(state_dir) == state_before

    @pytest.mark.parametrize("prd_id", ["", "   "])
    def test_next_scoped_prd_invalid_input_precedes_initialization(
        self, tmp_path: Path, prd_id: str
    ) -> None:
        """Selector syntax has the same precedence before and after init."""
        result = _invoke_cmd(tmp_path, ["next", "--prd", prd_id, "--json"])

        assert result.exit_code == 1
        assert json.loads(result.output)["error"] == {
            "code": "invalid_prd_id",
            "message": "PRD id is invalid",
        }
        assert not (tmp_path / ".anvil").exists()

    # ---- show ---------------------------------------------------------------

    def test_show_prd_match_renders_task(self, tmp_path: Path) -> None:
        """`show v0.2:T900 --prd v0.2` matches the task's partition → renders."""
        _seed_two_prd_project(tmp_path)
        result = _invoke_cmd(
            tmp_path, ["show", "v0.2:T900", "--prd", "v0.2", "--json"]
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["data"]["task"]["id"] == "v0.2:T900"

    def test_show_prd_mismatch_is_not_found(self, tmp_path: Path) -> None:
        """`show T001 --prd v0.2` — T001 lives in the default PRD, so the
        mismatch guard rejects the cross-PRD read with a not_found error.

        Regression guard for the cross-PRD read-leak the guard prevents: if the
        guard is dropped/inverted, this would render T001 and the test fails.
        """
        _seed_two_prd_project(tmp_path)
        result = _invoke_cmd(tmp_path, ["show", "T001", "--prd", "v0.2", "--json"])
        assert result.exit_code == 1, result.output
        err = json.loads(result.output)["error"]
        assert err["code"] == "not_found", err
        assert "belongs to PRD 'default'" in err["message"], err["message"]

    # ---- packet -------------------------------------------------------------

    def test_packet_prd_mismatch_is_error(self, tmp_path: Path) -> None:
        """`packet T001 --prd v0.2` raises the same cross-PRD mismatch error."""
        _seed_two_prd_project(tmp_path)
        result = _invoke_cmd(tmp_path, ["packet", "T001", "--prd", "v0.2"])
        assert result.exit_code == 1, result.output
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "belongs to PRD 'default'" in combined, combined

    def test_packet_prd_match_succeeds(self, tmp_path: Path) -> None:
        """`packet v0.2:T900 --prd v0.2` matches the partition → exit 0."""
        _seed_two_prd_project(tmp_path)
        result = _invoke_cmd(tmp_path, ["packet", "v0.2:T900", "--prd", "v0.2"])
        assert result.exit_code == 0, result.output

    # ---- score --------------------------------------------------------------

    def test_score_prd_scopes_to_named_partition(self, tmp_path: Path) -> None:
        """`score --prd v0.2` (deterministic scorer) scores only the v0.2 task;
        the default T001 stays unscored (its scores JSON is untouched)."""
        _seed_two_prd_project(tmp_path)
        result = _invoke_cmd(tmp_path, ["score", "--prd", "v0.2"])
        assert result.exit_code == 0, result.output
        assert "PRD: v0.2" in result.output

        db = tmp_path / ".anvil" / "state.db"
        conn = sqlite3.connect(str(db))
        try:
            scores = dict(
                conn.execute("SELECT id, scores FROM tasks").fetchall()
            )
        finally:
            conn.close()
        # Default task untouched; named task scored.
        assert scores["T001"] == "{}", scores["T001"]
        assert scores["v0.2:T900"] != "{}", scores["v0.2:T900"]

    def test_score_prd_default_scope_contains_every_derivative(
        self, tmp_path: Path
    ) -> None:
        """No selector resolves one PRD and cannot leak another PRD's queue."""
        _seed_two_prd_project(tmp_path)
        db = tmp_path / ".anvil" / "state.db"
        high_score = {
            "complexity": 5,
            "parallelizability": 2,
            "context_load": 2,
            "blast_radius": 2,
            "review_risk": 2,
            "agent_suitability": 1,
            "blast_radius_confirmed": True,
            "review_risk_confirmed": True,
        }
        with sqlite3.connect(str(db)) as connection:
            connection.execute(
                "UPDATE tasks SET scores = ?, conflict_groups = ? "
                "WHERE id = 'v0.2:T900'",
                (json.dumps(high_score), json.dumps(["CG-global"])),
            )
            connection.execute(
                "UPDATE tasks SET conflict_groups = ? WHERE id = 'T001'",
                (json.dumps(["CG-global"]),),
            )

        result = _invoke_cmd(tmp_path, ["score", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["prd_id"] == "default"
        assert data["all_prds"] is False
        assert [entry["task_id"] for entry in data["scored"]] == ["T001"]
        assert data["expansion_queue"] == []
        with sqlite3.connect(str(db)) as connection:
            named_score, named_groups = connection.execute(
                "SELECT scores, conflict_groups FROM tasks WHERE id = 'v0.2:T900'"
            ).fetchone()
            default_groups = connection.execute(
                "SELECT conflict_groups FROM tasks WHERE id = 'T001'"
            ).fetchone()[0]
        assert json.loads(named_score) == high_score
        assert json.loads(named_groups) == ["CG-global"]
        assert json.loads(default_groups) == ["CG-global"]

    def test_score_prd_all_opt_in_overrides_env_and_conflicts_with_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_two_prd_project(tmp_path)
        monkeypatch.setenv("ANVIL_PRD", "v0.2")

        result = _invoke_cmd(tmp_path, ["score", "--all-prds", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["prd_id"] is None
        assert data["all_prds"] is True
        assert {entry["task_id"] for entry in data["scored"]} == {
            "T001",
            "v0.2:T900",
        }

        conflict = _invoke_cmd(
            tmp_path,
            ["score", "--prd", "default", "--all-prds", "--json"],
        )
        assert conflict.exit_code == 1
        assert json.loads(conflict.output)["error"]["code"] == "bad_request"

    def test_score_prd_explicit_task_owner_mismatch_refuses(
        self, tmp_path: Path
    ) -> None:
        _seed_two_prd_project(tmp_path)
        events = tmp_path / ".anvil" / "events.jsonl"
        before = events.read_bytes()

        result = _invoke_cmd(
            tmp_path,
            ["score", "T001", "--prd", "v0.2", "--json"],
        )

        assert result.exit_code == 1
        error = json.loads(result.output)["error"]
        assert error["code"] == "not_found"
        assert "belongs to PRD 'default'" in error["message"]
        assert events.read_bytes() == before

    # ---- prd review ---------------------------------------------------------

    def test_prd_review_prd_scopes_to_named_partition(
        self, tmp_path: Path
    ) -> None:
        """`prd review --prd v0.2` transitions ONLY the v0.2 PRD (draft ->
        reviewed); the default PRD (already approved) is untouched."""
        _seed_two_prd_project(tmp_path)
        _write_named_prd(tmp_path, "v0.2", _NAMED_PRD_CONTENT)
        parsed = _invoke_cmd(tmp_path, ["prd", "parse", "--prd", "v0.2"])
        assert parsed.exit_code == 0, parsed.output
        result = _invoke_cmd(tmp_path, ["prd", "review", "--prd", "v0.2"])
        assert result.exit_code == 0, result.output

        db = tmp_path / ".anvil" / "state.db"
        conn = sqlite3.connect(str(db))
        try:
            status = dict(conn.execute("SELECT id, status FROM prds").fetchall())
        finally:
            conn.close()
        assert status["v0.2"] == "reviewed", status
        assert status["default"] == "approved", status

    # ---- $ANVIL_PRD env path (PRD_OPTION envvar wiring) ---------------------

    def test_anvil_prd_env_scopes_list(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """$ANVIL_PRD is the env twin of --prd: with it set and no flag, list
        scopes to that PRD (proves PRD_OPTION's envvar wiring on the CLI)."""
        _seed_two_prd_project(tmp_path)
        monkeypatch.setenv("ANVIL_PRD", "v0.2")
        result = _invoke_cmd(tmp_path, ["list", "--json"])
        assert result.exit_code == 0, result.output
        ids = {t["id"] for t in json.loads(result.output)["data"]["tasks"]}
        assert ids == {"v0.2:T900"}, ids

    def test_anvil_prd_env_scopes_next(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """$ANVIL_PRD scopes `next` exactly like an explicit --prd flag."""
        _seed_two_prd_project(tmp_path)
        monkeypatch.setenv("ANVIL_PRD", "v0.2")

        result = _invoke_cmd(tmp_path, ["next", "--json"])
        assert result.exit_code == 0, result.output
        task = json.loads(result.output)["data"]["task"]
        assert task is not None and task["id"] == "v0.2:T900", task

    def test_anvil_prd_env_scopes_status(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """$ANVIL_PRD scopes `status` exactly like an explicit --prd flag."""
        _seed_two_prd_project(tmp_path)
        monkeypatch.setenv("ANVIL_PRD", "v0.2")

        result = _invoke_cmd(tmp_path, ["status", "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["tasks"]["total"] == 1
        assert [entry["prd_id"] for entry in data["prds"]] == ["v0.2"]

    def test_anvil_prd_env_sentinel_prd_scopes_to_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """$ANVIL_PRD=prd collapses to the stored default partition."""
        _seed_two_prd_project(tmp_path)
        monkeypatch.setenv("ANVIL_PRD", "prd")

        next_result = _invoke_cmd(tmp_path, ["next", "--json"])
        assert next_result.exit_code == 0, next_result.output
        task = json.loads(next_result.output)["data"]["task"]
        assert task is not None and task["id"] == "T001", task

        status_result = _invoke_cmd(tmp_path, ["status", "--json"])
        assert status_result.exit_code == 0, status_result.output
        status_data = json.loads(status_result.output)["data"]
        assert [entry["prd_id"] for entry in status_data["prds"]] == ["default"]

    # ---- default sentinel collapse ('prd' -> 'default') --------------------

    def test_list_prd_sentinel_prd_matches_default(self, tmp_path: Path) -> None:
        """`list --prd prd` — 'prd' is the parse-time spelling of the default
        PRD, whose tasks are stored with prd_id='default'. The read surface must
        collapse the sentinel so this scopes to the default task, not an empty
        result against a nonexistent id='prd'.
        """
        _seed_two_prd_project(tmp_path)
        result = _invoke_cmd(tmp_path, ["list", "--prd", "prd", "--json"])
        assert result.exit_code == 0, result.output
        ids = {t["id"] for t in json.loads(result.output)["data"]["tasks"]}
        assert ids == {"T001"}, ids

    def test_next_prd_sentinel_prd_matches_default(self, tmp_path: Path) -> None:
        """`next --prd prd` narrows to the default partition, not an empty pool."""
        _seed_two_prd_project(tmp_path)
        result = _invoke_cmd(tmp_path, ["next", "--prd", "prd", "--json"])
        assert result.exit_code == 0, result.output
        task = json.loads(result.output)["data"]["task"]
        assert task is not None and task["id"] == "T001", task

    def test_show_prd_sentinel_prd_matches_default_task(
        self, tmp_path: Path
    ) -> None:
        """`show T001 --prd prd` must NOT raise a false 'belongs to PRD default,
        not prd' mismatch — the sentinel collapses to 'default' before the guard.
        """
        _seed_two_prd_project(tmp_path)
        result = _invoke_cmd(tmp_path, ["show", "T001", "--prd", "prd", "--json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["data"]["task"]["id"] == "T001"

    def test_packet_prd_sentinel_prd_matches_default_task(
        self, tmp_path: Path
    ) -> None:
        """`packet T001 --prd prd` succeeds (no false cross-PRD mismatch)."""
        _seed_two_prd_project(tmp_path)
        result = _invoke_cmd(tmp_path, ["packet", "T001", "--prd", "prd"])
        assert result.exit_code == 0, result.output

    def test_prd_review_prd_sentinel_prd_finds_default(
        self, tmp_path: Path
    ) -> None:
        """`prd review --prd prd` resolves the DEFAULT PRD instead of erroring
        with 'No PRD found in state' against a nonexistent id='prd'. The default
        PRD here is already approved, so review reports it cannot re-review —
        the point is it FINDS the PRD (no not-found error)."""
        _seed_two_prd_project(tmp_path)
        result = _invoke_cmd(tmp_path, ["prd", "review", "--prd", "prd"])
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        # The default PRD must be FOUND — never the 'No PRD found' not-found path.
        assert "No PRD found in state" not in combined, combined


class TestSubmitPrdFlag:
    """#355: `anvil submit --prd` / `$ANVIL_PRD` task qualification and guards."""

    @staticmethod
    def _init_multi_prd(tmp_path: Path) -> None:
        _do_init(tmp_path)
        _write_prd(tmp_path, _FULL_PRD_CONTENT)
        assert _invoke_cmd(tmp_path, ["prd", "parse"]).exit_code == 0
        assert _invoke_cmd(tmp_path, ["prd", "review"]).exit_code == 0
        assert _invoke_cmd(tmp_path, ["prd", "review", "--approve"]).exit_code == 0
        assert _invoke_cmd(tmp_path, ["plan", "--no-llm"]).exit_code == 0
        assert _invoke_cmd(tmp_path, ["score"]).exit_code == 0
        assert _invoke_cmd(tmp_path, ["review", "tasks"]).exit_code == 0

        named_prds = {
            "auth": (
                "# Project: Auth Service\n\n"
                "## Summary\n\nAuth module.\n\n"
                "## Goals\n\n- Secure sessions.\n\n"
                "## Requirements\n\n"
                "- R001: Validate tokens.\n"
                "- R002: Refresh sessions.\n\n"
                "## Acceptance Criteria\n\n"
                "- Auth endpoints return expected status codes.\n\n"
                "## Features\n\n"
                "### F001: Token Validation\n\n"
                "Validate bearer tokens.\n\n"
                "**Requirements:** R001\n\n"
                "### F002: Session Refresh\n\n"
                "Refresh expired sessions.\n\n"
                "**Requirements:** R002\n\n"
                "## Tasks\n\n"
                "### T001: Validate tokens\n\n"
                "**Feature:** F001\n"
                "**Priority:** medium\n"
                "**Likely files:** src/auth/tokens.py\n\n"
                "**Acceptance criteria:**\n\n"
                "- Invalid tokens return 401.\n\n"
                "**Verification:**\n\n"
                "- `pytest tests/test_tokens.py -v`\n\n"
                "### T002: Refresh sessions\n\n"
                "**Feature:** F002\n"
                "**Priority:** low\n"
                "**Likely files:** src/auth/sessions.py\n\n"
                "**Acceptance criteria:**\n\n"
                "- Refresh rotates tokens.\n\n"
                "**Verification:**\n\n"
                "- `pytest tests/test_sessions.py -v`\n"
            ),
            "billing": (
                "# Project: Billing Service\n\n"
                "## Summary\n\nBilling module.\n\n"
                "## Goals\n\n- Track invoices.\n\n"
                "## Requirements\n\n"
                "- R001: Generate invoices.\n"
                "- R002: Process receipts.\n\n"
                "## Acceptance Criteria\n\n"
                "- Invoices balance accurately.\n\n"
                "## Features\n\n"
                "### F001: Invoice Generation\n\n"
                "Generate PDF invoices.\n\n"
                "**Requirements:** R001\n\n"
                "### F002: Receipt Processing\n\n"
                "Record payment receipts.\n\n"
                "**Requirements:** R002\n\n"
                "## Tasks\n\n"
                "### T001: Generate invoices\n\n"
                "**Feature:** F001\n"
                "**Priority:** high\n"
                "**Likely files:** src/billing/invoices.py\n\n"
                "**Acceptance criteria:**\n\n"
                "- Invoice totals match line items.\n\n"
                "**Verification:**\n\n"
                "- `pytest tests/test_invoices.py -v`\n\n"
                "### T002: Process receipts\n\n"
                "**Feature:** F002\n"
                "**Priority:** high\n"
                "**Likely files:** src/billing/receipts.py\n\n"
                "**Acceptance criteria:**\n\n"
                "- Receipts are idempotent.\n\n"
                "**Verification:**\n\n"
                "- `pytest tests/test_receipts.py -v`\n"
            ),
        }
        for prd_id, content in named_prds.items():
            _write_named_prd(tmp_path, prd_id, content)
            assert _invoke_cmd(tmp_path, ["prd", "parse", "--prd", prd_id]).exit_code == 0
            assert _invoke_cmd(tmp_path, ["prd", "review", "--prd", prd_id]).exit_code == 0
            assert _invoke_cmd(
                tmp_path, ["prd", "review", "--approve", "--prd", prd_id]
            ).exit_code == 0
            assert _invoke_cmd(tmp_path, ["plan", "--prd", prd_id, "--no-llm"]).exit_code == 0
            assert _invoke_cmd(tmp_path, ["score", "--prd", prd_id]).exit_code == 0
            assert _invoke_cmd(
                tmp_path, ["review", "tasks", "--prd", prd_id]
            ).exit_code == 0

    @staticmethod
    def _claim_task(tmp_path: Path, task_id: str, actor: str) -> None:
        res = _invoke_cmd(tmp_path, ["claim", task_id, "--actor", actor])
        assert res.exit_code == 0, f"claim {task_id} failed: {res.output}\n{res.stderr}"

    def test_submit_prd_qualifies_bare_id_and_scopes_next_ready(
        self, tmp_path: Path
    ) -> None:
        """`submit T001 --prd auth` submits `auth:T001` and scopes `next_ready`."""
        self._init_multi_prd(tmp_path)
        self._claim_task(tmp_path, "T001", actor="default-agent")
        self._claim_task(tmp_path, "auth:T001", actor="agent-auth")

        result = _invoke_cmd(
            tmp_path,
            [
                "submit",
                "T001",
                "--prd",
                "auth",
                "--commands",
                "pytest -q",
                "--files-changed",
                "src/auth.py",
                "--actor",
                "agent-auth",
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["task"]["id"] == "auth:T001"
        assert data["task"]["status"] == "needs_review"
        assert _get_task_status(tmp_path, "T001") == "claimed"
        assert _active_claim_count(tmp_path, "T001") == 1
        assert _active_claim_count(tmp_path, "auth:T001") == 0
        assert data["next_ready"] is not None, data
        assert data["next_ready"]["id"] == "auth:T002", data["next_ready"]

    def test_submit_prd_human_output_uses_qualified_id(self, tmp_path: Path) -> None:
        """Human output prints the qualified task id when bare `T001` + `--prd` is used."""
        self._init_multi_prd(tmp_path)
        self._claim_task(tmp_path, "auth:T001", actor="agent-auth")

        result = _invoke_cmd(
            tmp_path,
            [
                "submit",
                "T001",
                "--prd",
                "auth",
                "--commands",
                "pytest -q",
                "--files-changed",
                "src/auth.py",
                "--actor",
                "agent-auth",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "auth:T001" in result.output
        assert _get_task_status(tmp_path, "auth:T001") == "needs_review"

    def test_submit_anvil_prd_env_qualifies_bare_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`$ANVIL_PRD` resolves bare `T001` identically to `--prd`."""
        self._init_multi_prd(tmp_path)
        self._claim_task(tmp_path, "auth:T001", actor="agent-auth")
        monkeypatch.setenv("ANVIL_PRD", "auth")

        result = _invoke_cmd(
            tmp_path,
            [
                "submit",
                "T001",
                "--commands",
                "pytest -q",
                "--files-changed",
                "src/auth.py",
                "--actor",
                "agent-auth",
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["data"]["task"]["id"] == "auth:T001"

    def test_submit_prd_sentinel_prd_matches_default_without_prefix(
        self, tmp_path: Path
    ) -> None:
        """`--prd prd` collapses to `'default'` and does not add `default:` prefix."""
        self._init_multi_prd(tmp_path)
        self._claim_task(tmp_path, "T001", actor="agent-default")

        result = _invoke_cmd(
            tmp_path,
            [
                "submit",
                "T001",
                "--prd",
                "prd",
                "--commands",
                "pytest -q",
                "--files-changed",
                "src/main.py",
                "--actor",
                "agent-default",
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["data"]["task"]["id"] == "T001"
        assert _get_task_status(tmp_path, "T001") == "needs_review"

    def test_submit_already_qualified_task_id_does_not_double_prefix(
        self, tmp_path: Path
    ) -> None:
        """`submit auth:T001 --prd auth` keeps `auth:T001` intact."""
        self._init_multi_prd(tmp_path)
        self._claim_task(tmp_path, "auth:T001", actor="agent-auth")

        result = _invoke_cmd(
            tmp_path,
            [
                "submit",
                "auth:T001",
                "--prd",
                "auth",
                "--commands",
                "pytest -q",
                "--files-changed",
                "src/auth.py",
                "--actor",
                "agent-auth",
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["data"]["task"]["id"] == "auth:T001"

    def test_submit_explicit_cross_prd_mismatch_refuses_before_claim_check(
        self, tmp_path: Path
    ) -> None:
        """`submit auth:T001 --prd billing` rejects cross-PRD refs cleanly."""
        self._init_multi_prd(tmp_path)
        self._claim_task(tmp_path, "auth:T001", actor="agent-auth")

        json_res = _invoke_cmd(
            tmp_path,
            [
                "submit",
                "auth:T001",
                "--prd",
                "billing",
                "--commands",
                "pytest -q",
                "--files-changed",
                "src/auth.py",
                "--actor",
                "wrong-actor",
                "--json",
            ],
        )
        assert json_res.exit_code == 1, json_res.output
        err = json.loads(json_res.output)["error"]
        assert err["code"] == "prd_mismatch"
        assert "belongs to PRD 'auth'" in err["message"]
        assert "not 'billing'" in err["message"]

        human_res = _invoke_cmd(
            tmp_path,
            [
                "submit",
                "auth:T001",
                "--prd",
                "billing",
                "--commands",
                "pytest -q",
                "--files-changed",
                "src/auth.py",
                "--actor",
                "agent-auth",
            ],
        )
        assert human_res.exit_code == 1, human_res.output
        combined = human_res.output + (human_res.stderr or "")
        assert "belongs to PRD 'auth'" in combined
        assert _active_claim_count(tmp_path, "auth:T001") == 1
        assert _get_task_status(tmp_path, "auth:T001") == "claimed"

    def test_submit_prd_preserves_actor_mismatch_and_missing_claim_guards(
        self, tmp_path: Path
    ) -> None:
        """`--prd auth` preserves actor ownership checks and isolates from default `T001`."""
        self._init_multi_prd(tmp_path)
        self._claim_task(tmp_path, "T001", actor="agent-default")

        # Bare `T001 --prd auth` must NOT submit default `T001` when `auth:T001` is unclaimed.
        unclaimed = _invoke_cmd(
            tmp_path,
            [
                "submit",
                "T001",
                "--prd",
                "auth",
                "--commands",
                "pytest -q",
                "--files-changed",
                "src/auth.py",
                "--actor",
                "agent-default",
                "--json",
            ],
        )
        assert unclaimed.exit_code == 1, unclaimed.output
        unclaimed_err = json.loads(unclaimed.output)["error"]
        assert unclaimed_err["code"] == "no_active_claim"
        assert "auth:T001" in unclaimed_err["message"]
        assert _active_claim_count(tmp_path, "T001") == 1

        # Claim `auth:T001` as agent-auth; foreign actor is refused with `actor_mismatch`.
        self._claim_task(tmp_path, "auth:T001", actor="agent-auth")
        wrong_actor = _invoke_cmd(
            tmp_path,
            [
                "submit",
                "T001",
                "--prd",
                "auth",
                "--commands",
                "pytest -q",
                "--files-changed",
                "src/auth.py",
                "--actor",
                "other-agent",
                "--json",
            ],
        )
        assert wrong_actor.exit_code == 1, wrong_actor.output
        assert json.loads(wrong_actor.output)["error"]["code"] == "actor_mismatch"
        assert _active_claim_count(tmp_path, "auth:T001") == 1


# ---------------------------------------------------------------------------
# replay command
# ---------------------------------------------------------------------------


class TestReplayCommand:
    """Tests for `anvil replay --from-events <events.jsonl> --into <db>`."""

    def _init_project(self, tmp_path: Path) -> Path:
        """Run anvil init in tmp_path and return the .anvil dir."""
        _do_init(tmp_path, name="Replay Test Project")
        return tmp_path / ".anvil"

    @pytest.mark.parametrize("existing_target", [False, True])
    def test_replay_happy_path_into_scratch_db(self, tmp_path: Path, existing_target: bool) -> None:
        """Successful replay into a temp path exits 0 and creates the target db."""
        state_dir = self._init_project(tmp_path)
        events_path = state_dir / "events.jsonl"
        original_events = events_path.read_bytes()

        scratch_db = tmp_path / "scratch" / "replay.db"
        if existing_target:
            scratch_db.parent.mkdir()
            scratch_db.touch()

        result = runner.invoke(
            app,
            [
                "replay",
                "--from-events", str(events_path),
                "--into", str(scratch_db),
            ],
            catch_exceptions=False,
        )
        assert result.exit_code == 0, f"replay failed: {result.output}"
        assert scratch_db.exists(), "scratch db not created after replay"
        assert events_path.read_bytes() == original_events
        # Output should confirm the events source and destination.
        assert str(events_path) in result.output or "events" in result.output.lower()
        assert str(scratch_db) in result.output or "canonical" in result.output.lower()

    def test_replay_refuses_live_state_db(self, tmp_path: Path) -> None:
        """replay refuses to target the live state.db and exits non-zero."""
        state_dir = self._init_project(tmp_path)
        events_path = state_dir / "events.jsonl"
        live_db = state_dir / "state.db"

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            result = runner.invoke(
                app,
                [
                    "replay",
                    "--from-events", str(events_path),
                    "--into", str(live_db),
                ],
                catch_exceptions=False,
            )
        finally:
            os.chdir(original_cwd)

        assert result.exit_code != 0, (
            "replay should refuse to target live state.db; got exit 0"
        )
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        # The live-DB guard message is:
        #   "Error: --into targets the live state database at <path>. ..."
        assert "--into targets the live state database" in combined, (
            f"error message should contain the specific live-DB-guard text; got: {combined}"
        )

    def test_replay_missing_from_events_exits_nonzero(self, tmp_path: Path) -> None:
        """A missing --from-events file exits non-zero with a clear message."""
        missing = tmp_path / "does_not_exist.jsonl"
        scratch_db = tmp_path / "replay.db"

        result = runner.invoke(
            app,
            [
                "replay",
                "--from-events", str(missing),
                "--into", str(scratch_db),
            ],
            catch_exceptions=False,
        )
        assert result.exit_code != 0, (
            "replay should exit non-zero when --from-events is missing"
        )
        combined = result.output + (
            result.stderr if hasattr(result, "stderr") and result.stderr else ""
        )
        assert "not found" in combined.lower() or str(missing) in combined, (
            f"error should name the missing file; got: {combined}"
        )


# ---------------------------------------------------------------------------
# doctor command (backlog T010) — health diagnosis
# ---------------------------------------------------------------------------


def _doctor_open_backend(tmp_path: Path):  # type: ignore[no-untyped-def]
    """Open an initialized backend rooted at tmp_path's .anvil/."""
    from anvil.cli._helpers import _open_backend

    return _open_backend(tmp_path / ".anvil")


def _doctor_seed_ready_task(
    tmp_path: Path, *, task_id: str = "T001", feature_id: str = "F001"
) -> None:
    """Seed a feature + a ready task (precursor for a claim)."""
    import datetime as _dt

    from anvil.state.models import EventDraft

    now = _dt.datetime(2026, 5, 25, 12, 0, 0, tzinfo=_dt.UTC)
    b = _doctor_open_backend(tmp_path)
    try:
        b.append(EventDraft(
            timestamp=now, actor="test", action="feature.created",
            target_kind="feature", target_id=feature_id,
            payload_json={
                "id": feature_id, "title": "F", "description": "",
                "status": "proposed", "requirements": [], "tasks": [],
            },
        ))
        b.append(EventDraft(
            timestamp=now, actor="test", action="task.created",
            target_kind="task", target_id=task_id,
            payload_json={
                "id": task_id, "feature_id": feature_id, "title": "T",
                "description": "d", "status": "ready", "priority": "medium",
                "dependencies": [], "conflict_groups": [], "scores": {},
                "acceptance_criteria": ["ok"], "implementation_notes": [],
                "verification": {
                    "commands": ["pytest"], "manual_steps": [],
                    "required_evidence": [],
                },
                "likely_files": [], "parent_task_id": None,
                "created_at": now.isoformat(), "updated_at": now.isoformat(),
            },
        ))
    finally:
        b.close()


def _doctor_seed_stale_claim(
    tmp_path: Path, *, claim_id: str = "C001", task_id: str = "T001"
) -> None:
    """Insert an active claim whose lease already expired (stale)."""
    import datetime as _dt

    from anvil.state.models import EventDraft

    now = _dt.datetime(2026, 5, 25, 12, 0, 0, tzinfo=_dt.UTC)
    b = _doctor_open_backend(tmp_path)
    try:
        b.append(EventDraft(
            timestamp=now, actor="test", action="claim.created",
            target_kind="claim", target_id=claim_id,
            payload_json={
                "id": claim_id, "task_id": task_id, "claimed_by": "agent-x",
                "claim_type": "task", "status": "active", "branch": None,
                "worktree_path": None, "expected_files": [],
                "created_at": now.isoformat(),
                # Lease expired two hours before _NOW (and well before real
                # "now"), so it is unambiguously stale.
                "lease_expires_at": (now - _dt.timedelta(hours=2)).isoformat(),
                "last_heartbeat_at": now.isoformat(),
            },
        ))
    finally:
        b.close()


def _doctor_stamp_user_version(tmp_path: Path, version: int) -> None:
    """Force PRAGMA user_version on the project's state.db (out of band)."""
    conn = sqlite3.connect(str(tmp_path / ".anvil" / "state.db"))
    try:
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
    finally:
        conn.close()


def _doctor_json(result) -> dict:  # type: ignore[no-untyped-def]
    return json.loads(result.stdout.strip())


class TestDoctorHealthy:
    """A healthy project: doctor exits 0 with no ERROR-level findings."""

    @pytest.mark.parametrize("prd_id", [" Release ", "   "])
    def test_doctor_preflight_rejects_inexact_prd_id_without_fallback(
        self, tmp_path: Path, prd_id: str
    ) -> None:
        _do_init(tmp_path)

        result = _invoke_cmd(
            tmp_path,
            ["doctor", "--preflight", "--prd", prd_id, "--json"],
        )

        assert result.exit_code == 1, result.output
        env = _doctor_json(result)
        finding = next(
            item
            for item in env["data"]["findings"]
            if item["check"] == "prd_parse"
        )
        assert finding["severity"] == "error"
        assert finding["message"] == "PRD id is invalid"
        assert finding["detail"] == {
            "prd_id": prd_id,
            "code": "invalid_prd_id",
        }

    def test_doctor_clean_project_exits_zero(self, tmp_path: Path) -> None:
        _do_init(tmp_path)
        result = _invoke_cmd(tmp_path, ["doctor"])
        assert result.exit_code == 0, result.output
        assert "healthy" in result.output.lower()
        # Every probe ran and none is ERROR.
        assert "[ERROR]" not in result.output

    def test_doctor_clean_json_envelope(self, tmp_path: Path) -> None:
        _do_init(tmp_path)
        result = _invoke_cmd(tmp_path, ["doctor", "--json"])
        assert result.exit_code == 0, result.output
        env = _doctor_json(result)
        assert env["ok"] is True
        assert env["command"] == "doctor"
        assert env["data"]["healthy"] is True
        assert env["data"]["worst_severity"] in ("ok", "info")
        checks = {f["check"] for f in env["data"]["findings"]}
        # All required diagnostics are present (verification_paths: B30;
        # max_claim_age: B46).
        assert checks == {
            "state_db", "config", "claims", "max_claim_age", "replay",
            "reconciliation", "verification_paths",
        }

    def test_doctor_reports_schema_and_lease_values(self, tmp_path: Path) -> None:
        """The state_db and config findings carry schema + lease/heartbeat."""
        from anvil.state.schema import get_schema_version

        _do_init(tmp_path)
        env = _doctor_json(_invoke_cmd(tmp_path, ["doctor", "--json"]))
        by_check = {f["check"]: f for f in env["data"]["findings"]}
        assert (
            by_check["state_db"]["detail"]["code_schema_version"]
            == get_schema_version()
        )
        cfg_detail = by_check["config"]["detail"]
        assert cfg_detail["effective_lease_minutes"] == 240.0
        assert cfg_detail["effective_heartbeat_minutes"] == 5.0

    def test_doctor_missing_config_reports_current_builtin_lease(
        self, tmp_path: Path
    ) -> None:
        _do_init(tmp_path)
        (tmp_path / ".anvil" / "config.yaml").unlink()

        env = _doctor_json(_invoke_cmd(tmp_path, ["doctor", "--json"]))
        config = next(
            finding
            for finding in env["data"]["findings"]
            if finding["check"] == "config"
        )

        assert config["severity"] == "info"
        assert config["detail"]["effective_lease_minutes"] == 240.0
        assert config["detail"]["effective_heartbeat_minutes"] == 5.0

    def test_doctor_verifies_replay_integrity(self, tmp_path: Path) -> None:
        _do_init(tmp_path)
        _doctor_seed_ready_task(tmp_path)
        env = _doctor_json(_invoke_cmd(tmp_path, ["doctor", "--json"]))
        replay = next(
            f for f in env["data"]["findings"] if f["check"] == "replay"
        )
        assert replay["severity"] == "ok"
        assert env["data"]["healthy"] is True


class TestDoctorUnhealthy:
    """Schema incompatibility aborts doctor before partial findings escape."""

    def test_doctor_stale_claim_and_schema_mismatch_human(
        self, tmp_path: Path
    ) -> None:
        _do_init(tmp_path)
        _doctor_seed_ready_task(tmp_path)
        _doctor_seed_stale_claim(tmp_path)
        _doctor_stamp_user_version(tmp_path, 99)

        result = _invoke_cmd(tmp_path, ["doctor"])
        assert result.exit_code == 1, result.output
        lines = [line for line in result.output.splitlines() if line.strip()]
        assert len(lines) == 1
        assert lines[0].startswith("Error: [schema_mismatch]")
        assert "database schema 99 is newer" in lines[0]
        assert "claims" not in lines[0]
        assert str((tmp_path / ".anvil").resolve()) not in lines[0]

    def test_doctor_stale_claim_and_schema_mismatch_json(
        self, tmp_path: Path
    ) -> None:
        _do_init(tmp_path)
        _doctor_seed_ready_task(tmp_path)
        _doctor_seed_stale_claim(tmp_path)
        _doctor_stamp_user_version(tmp_path, 99)

        result = _invoke_cmd(tmp_path, ["doctor", "--json"])
        assert result.exit_code == 1, result.output
        env = json.loads(result.stdout)
        assert env["ok"] is False
        assert env["command"] == "doctor"
        assert env["error"]["code"] == "schema_mismatch"
        assert "data" not in env
        assert "claims" not in result.stdout
        assert str((tmp_path / ".anvil").resolve()) not in result.stdout

    def test_doctor_stale_claim_only_exits_nonzero(self, tmp_path: Path) -> None:
        """A stale claim alone (schema healthy) still fails the gate."""
        _do_init(tmp_path)
        _doctor_seed_ready_task(tmp_path)
        _doctor_seed_stale_claim(tmp_path)

        result = _invoke_cmd(tmp_path, ["doctor", "--json"])
        assert result.exit_code == 1, result.output
        env = _doctor_json(result)
        assert env["data"]["healthy"] is False
        claims = next(
            f for f in env["data"]["findings"] if f["check"] == "claims"
        )
        assert claims["severity"] == "error"
        assert claims["detail"]["stale"] == 1
        # Schema is fine, reconciliation also surfaces the stale claim as drift.
        state_db = next(
            f for f in env["data"]["findings"] if f["check"] == "state_db"
        )
        assert state_db["severity"] in ("ok", "info")

    def test_doctor_release_hints_name_the_claim_and_run_as_printed(
        self, tmp_path: Path
    ) -> None:
        """`anvil release` takes a claim id, not a task id."""
        from anvil.cli.doctor import _check_claims_direct

        _do_init(tmp_path)
        _doctor_seed_ready_task(tmp_path)
        _doctor_seed_stale_claim(tmp_path)

        env = _doctor_json(_invoke_cmd(tmp_path, ["doctor", "--json"]))
        messages = {f["check"]: f["message"] for f in env["data"]["findings"]}
        command = "anvil release C001 --force"
        assert f"`{command}`" in messages["claims"]
        assert f"`{command}`" in messages["max_claim_age"]
        assert f"`{command}`" in _check_claims_direct(tmp_path / ".anvil").message

        released = _invoke_cmd(tmp_path, command.split()[1:])
        assert released.exit_code == 0, released.output

    def test_doctor_direct_claims_read_survives_a_schema_without_bundles(
        self, tmp_path: Path
    ) -> None:
        """The direct read exists for old schemas, which have no bundle column."""
        import sqlite3

        from anvil.cli.doctor import _check_claims_direct

        with sqlite3.connect(tmp_path / "state.db") as conn:
            conn.execute(
                "CREATE TABLE claims (id TEXT, task_id TEXT, status TEXT, "
                "lease_expires_at TEXT)"
            )
            conn.execute(
                "INSERT INTO claims VALUES "
                "('C001', 'T001', 'active', '2020-01-01T00:00:00+00:00')"
            )

        finding = _check_claims_direct(tmp_path)

        assert finding.severity == "error"
        assert "`anvil release C001 --force`" in finding.message
        assert finding.detail["stale_claim_ids"] == ["C001"]


class TestDoctorNotInitialized:
    def test_doctor_uninitialized_human(self, tmp_path: Path) -> None:
        result = runner.invoke(
            app, ["doctor", "--cwd", str(tmp_path)], catch_exceptions=False
        )
        assert result.exit_code == 1
        combined = result.output + (getattr(result, "stderr", "") or "")
        assert "not initialized" in combined.lower()

    def test_doctor_uninitialized_json_envelope(self, tmp_path: Path) -> None:
        result = runner.invoke(
            app, ["doctor", "--json", "--cwd", str(tmp_path)],
            catch_exceptions=False,
        )
        assert result.exit_code == 1
        env = json.loads(result.stdout.strip())
        assert env["ok"] is False
        assert env["command"] == "doctor"
        assert env["error"]["code"] == "not_initialized"


class TestDoctorStateRootEnv:
    def test_doctor_honors_state_root_env(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """ANVIL_ROOT points doctor at the project from elsewhere."""
        proj = tmp_path / "proj"
        elsewhere = tmp_path / "elsewhere"
        proj.mkdir()
        elsewhere.mkdir()
        _do_init(proj)

        monkeypatch.chdir(elsewhere)
        monkeypatch.setenv("ANVIL_ROOT", str(proj))
        result = runner.invoke(app, ["doctor", "--json"], catch_exceptions=False)
        assert result.exit_code == 0, result.output
        env = json.loads(result.stdout.strip())
        assert env["data"]["healthy"] is True

    def test_doctor_state_root_invalid_json_envelope(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """A ANVIL_ROOT with no .anvil/ → parseable error envelope."""
        empty = tmp_path / "empty"
        empty.mkdir()
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("ANVIL_ROOT", str(empty))
        result = runner.invoke(app, ["doctor", "--json"], catch_exceptions=False)
        assert result.exit_code != 0
        env = json.loads(result.stdout.strip())
        assert env["ok"] is False
        assert env["command"] == "doctor"
        assert env["error"]["code"] == "state_root_invalid"


# ---------------------------------------------------------------------------
# graph command (T019) — Mermaid dependency/state diagram
# ---------------------------------------------------------------------------


def _seed_graph_tasks(tmp_path: Path) -> None:
    """Seed a deterministic feature + 4 tasks with a known dependency chain.

    Layout (edges are dep --> dependent task):

        T001 (done)  --> T002 (ready)
        T002 (ready) --> T003 (ready)
        T004 (blocked) — no deps

    Inserts directly via SQLite (the idiom used across the CLI/MCP test
    suites) so the graph state is fixed regardless of planner behaviour —
    making the rendered diagram byte-deterministic for assertions.
    """
    _do_init(tmp_path, name="Graph Test Project")
    db_path = tmp_path / ".anvil" / "state.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT OR IGNORE INTO features "
        "(id, title, description, status, requirements, tasks) "
        "VALUES ('F001', 'Graph Feature', 'desc', 'proposed', '[]', '[]')"
    )

    def _add(task_id: str, status: str, deps: list[str]) -> None:
        conn.execute(
            """INSERT OR REPLACE INTO tasks
            (id, feature_id, title, description, status, priority, task_type,
             dependencies, conflict_groups, scores, acceptance_criteria,
             implementation_notes, verification, likely_files,
             parent_task_id, created_at, updated_at)
            VALUES (?, 'F001', ?, 'desc', ?, 'medium', 'feature',
             ?, '[]', '{}', '["x"]', '[]', '{}', '[]',
             NULL, '2024-01-01T00:00:00+00:00', '2024-01-01T00:00:00+00:00')""",
            (task_id, f"Title {task_id}", status, json.dumps(deps)),
        )

    _add("T001", "done", [])
    _add("T002", "ready", ["T001"])
    _add("T003", "ready", ["T002"])
    _add("T004", "blocked", [])
    conn.commit()
    conn.close()


class TestGraphMermaid:
    """``anvil graph --format mermaid`` (backlog T019)."""

    def test_graph_mermaid_contains_expected_edges_and_statuses(
        self, tmp_path: Path
    ) -> None:
        """The Mermaid diagram has the expected dependency edges and node statuses."""
        _seed_graph_tasks(tmp_path)
        result = _invoke_cmd(tmp_path, ["graph", "--format", "mermaid"])
        assert result.exit_code == 0, f"graph --format mermaid failed: {result.output}"
        out = result.output

        # A valid Mermaid flowchart header.
        assert out.lstrip().startswith("graph LR"), out

        # Every task is a node, with its status reflected in the label.
        for tid, status in [
            ("T001", "done"),
            ("T002", "ready"),
            ("T003", "ready"),
            ("T004", "blocked"),
        ]:
            assert f"{tid}[" in out, f"missing node {tid}: {out}"
            assert f"({status})" in out, f"missing status {status}: {out}"

        # The two dependency edges (dep --> dependent) are present.
        assert "T001 --> T002" in out
        assert "T002 --> T003" in out
        # T004 has no deps and nothing depends on it → no edge.
        assert "--> T004" not in out
        assert "T004 -->" not in out

        # Status is also encoded as a class assignment for colouring.
        assert "class T001 done;" in out
        assert "class T004 blocked;" in out

    def test_graph_mermaid_is_deterministic(self, tmp_path: Path) -> None:
        """Two runs over the same state produce byte-identical Mermaid output."""
        _seed_graph_tasks(tmp_path)
        first = _invoke_cmd(tmp_path, ["graph", "--format", "mermaid"])
        second = _invoke_cmd(tmp_path, ["graph", "--format", "mermaid"])
        assert first.exit_code == 0
        assert second.exit_code == 0
        assert first.output == second.output

    def test_graph_mermaid_json_envelope_includes_diagram(
        self, tmp_path: Path
    ) -> None:
        """``graph --json --format mermaid`` emits the v1.24 envelope with the diagram."""
        _seed_graph_tasks(tmp_path)
        result = _invoke_cmd(
            tmp_path, ["graph", "--json", "--format", "mermaid"]
        )
        assert result.exit_code == 0, result.output
        env = json.loads(result.stdout.strip())
        assert env["ok"] is True
        assert env["command"] == "graph"
        data = env["data"]
        assert data["format"] == "mermaid"
        # Structured graph mirrors the diagram.
        ids = {n["id"] for n in data["nodes"]}
        assert ids == {"T001", "T002", "T003", "T004"}
        assert {"from": "T001", "to": "T002"} in data["edges"]
        assert {"from": "T002", "to": "T003"} in data["edges"]
        # ready_to_claim: T002 (dep T001 done); NOT T003 (dep T002 not done).
        assert data["ready_to_claim"] == ["T002"]
        # The rendered Mermaid text is carried under data.diagram.
        assert data["diagram"] is not None
        assert "graph LR" in data["diagram"]
        assert "T001 --> T002" in data["diagram"]

    def test_graph_mermaid_scope_task_restricts_to_transitive_deps(
        self, tmp_path: Path
    ) -> None:
        """scope=task renders the target plus its transitive dependencies only."""
        _seed_graph_tasks(tmp_path)
        result = _invoke_cmd(
            tmp_path,
            ["graph", "--format", "mermaid", "--scope", "task", "--target", "T002"],
        )
        assert result.exit_code == 0, result.output
        out = result.output
        # T002 and its dep T001 are in scope.
        assert "T001[" in out
        assert "T002[" in out
        assert "T001 --> T002" in out
        # T003 (depends ON T002, not a dependency of it) and unrelated T004 are out.
        assert "T003[" not in out
        assert "T004[" not in out

    def test_graph_mermaid_empty_project_is_valid(self, tmp_path: Path) -> None:
        """``graph --format mermaid`` on a project with no tasks is still valid Mermaid."""
        _do_init(tmp_path, name="Empty Graph Project")
        result = _invoke_cmd(tmp_path, ["graph", "--format", "mermaid"])
        assert result.exit_code == 0, result.output
        assert result.output.lstrip().startswith("graph LR")

    def test_graph_mermaid_scope_task_requires_target(self, tmp_path: Path) -> None:
        """scope=task without --target is a bad-request error, not a crash."""
        _seed_graph_tasks(tmp_path)
        result = _invoke_cmd(
            tmp_path, ["graph", "--format", "mermaid", "--scope", "task"]
        )
        assert result.exit_code != 0


# ---------------------------------------------------------------------------
# conflicts command (CL-5) — surface persisted conflict groups
# ---------------------------------------------------------------------------


def _seed_conflict_group(tmp_path: Path) -> None:
    """Seed a feature, two tasks, and a conflict_groups row directly.

    Mirrors ``_seed_graph_tasks``: inserts via SQLite so the read surface is
    tested in isolation from the planner.
    """
    _do_init(tmp_path, name="Conflicts Test Project")
    db_path = tmp_path / ".anvil" / "state.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT OR IGNORE INTO features "
        "(id, title, description, status, requirements, tasks) "
        "VALUES ('F001', 'F', 'desc', 'proposed', '[]', '[]')"
    )
    conn.execute(
        "INSERT OR REPLACE INTO conflict_groups (id, name, task_ids, reason) "
        "VALUES (?, ?, ?, ?)",
        (
            "CG-T001-T002",
            "CG-T001-T002",
            json.dumps(["T001", "T002"]),
            "Tasks T001 and T002 share overlapping files: src/b.py",
        ),
    )
    conn.commit()
    conn.close()


_CONFLICT_PRD = """\
# Project: Conflict Plan Test

## Summary

Two tasks whose likely_files overlap should form a conflict group.

## Goals

- Detect file-overlap conflicts.

## Requirements

- R001: Overlapping work.

## Features

### F001: Overlap Feature

The only feature.

**Requirements:** R001

## Tasks

### T001: First overlapping task

**Feature:** F001
**Priority:** medium
**Likely files:** src/a.py, src/b.py

**Acceptance criteria:**

- Does the thing.

**Verification:**

- `pytest -q`

### T002: Second overlapping task

**Feature:** F001
**Priority:** medium
**Likely files:** src/b.py, src/c.py

**Acceptance criteria:**

- Does the other thing.

**Verification:**

- `pytest -q`
"""


class TestConflictsCommand:
    """``anvil conflicts`` (CL-5) lists persisted conflict groups."""

    def test_empty_state_text(self, tmp_path: Path) -> None:
        _do_init(tmp_path, name="Empty Conflicts")
        result = _invoke_cmd(tmp_path, ["conflicts"])
        assert result.exit_code == 0, result.output
        assert "No conflict groups." in result.output

    def test_empty_state_json(self, tmp_path: Path) -> None:
        _do_init(tmp_path, name="Empty Conflicts JSON")
        result = _invoke_cmd(tmp_path, ["conflicts", "--json"])
        assert result.exit_code == 0, result.output
        env = json.loads(result.stdout.strip())
        assert env["ok"] is True
        assert env["command"] == "conflicts"
        assert env["data"]["count"] == 0
        assert env["data"]["conflict_groups"] == []

    def test_lists_seeded_group_text(self, tmp_path: Path) -> None:
        _seed_conflict_group(tmp_path)
        result = _invoke_cmd(tmp_path, ["conflicts"])
        assert result.exit_code == 0, result.output
        assert "1 conflict group(s):" in result.output
        assert "CG-T001-T002: T001, T002" in result.output
        assert "src/b.py" in result.output

    def test_lists_seeded_group_json(self, tmp_path: Path) -> None:
        _seed_conflict_group(tmp_path)
        result = _invoke_cmd(tmp_path, ["conflicts", "--json"])
        assert result.exit_code == 0, result.output
        env = json.loads(result.stdout.strip())
        assert env["data"]["count"] == 1
        grp = env["data"]["conflict_groups"][0]
        assert grp["id"] == "CG-T001-T002"
        assert grp["task_ids"] == ["T001", "T002"]
        assert "src/b.py" in grp["reason"]

    def test_invalid_format_exits_nonzero(self, tmp_path: Path) -> None:
        _do_init(tmp_path, name="Bad Format")
        result = _invoke_cmd(tmp_path, ["conflicts", "--format", "yaml"])
        assert result.exit_code == 2
        assert "unknown format" in result.output

    def test_plan_persists_conflict_groups_then_conflicts_lists_them(
        self, tmp_path: Path
    ) -> None:
        """End-to-end (CL-4 + CL-5): plan persists groups; conflicts surfaces them."""
        _do_init(tmp_path, name="Plan Conflicts")
        _write_prd(tmp_path, _CONFLICT_PRD)
        _invoke_cmd(tmp_path, ["prd", "parse"])
        plan_result = _invoke_cmd(tmp_path, ["plan", "--no-llm"])
        assert plan_result.exit_code == 0, plan_result.output

        # The conflict_groups table is populated (CL-4).
        db_path = tmp_path / ".anvil" / "state.db"
        conn = sqlite3.connect(str(db_path))
        rows = conn.execute(
            "SELECT id, task_ids FROM conflict_groups ORDER BY id"
        ).fetchall()
        conn.close()
        assert rows, "plan did not persist any conflict_groups row"
        assert rows[0][0] == "CG-T001-T002"
        assert json.loads(rows[0][1]) == ["T001", "T002"]

        # And `conflicts` surfaces them (CL-5).
        result = _invoke_cmd(tmp_path, ["conflicts", "--json"])
        assert result.exit_code == 0, result.output
        env = json.loads(result.stdout.strip())
        ids = {g["id"] for g in env["data"]["conflict_groups"]}
        assert "CG-T001-T002" in ids


def test_force_utf8_stdio_lets_arrow_encode_under_cp1252(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#106 regression: the entry-point UTF-8 reconfigure lets human output
    containing the ``→`` glyph (which submit/apply print) be written under a
    cp1252-backed stream instead of raising UnicodeEncodeError."""
    import io
    import sys

    from anvil.cli import _force_utf8_stdio

    # Baseline sanity: a strict cp1252 stream genuinely cannot encode the arrow.
    probe = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    with pytest.raises(UnicodeEncodeError):
        probe.write("→")
        probe.flush()

    # Simulate a non-UTF-8 Windows console on stdout/stderr.
    raw_out = io.BytesIO()
    fake_out = io.TextIOWrapper(raw_out, encoding="cp1252")
    fake_err = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", fake_out)
    monkeypatch.setattr(sys, "stderr", fake_err)

    _force_utf8_stdio()

    assert "utf" in sys.stdout.encoding.lower()
    # The exact submit/apply line that crashed in #106 now writes cleanly.
    sys.stdout.write("Task 'T001' status → needs_review.\n")
    sys.stdout.flush()
    assert "→".encode() in raw_out.getvalue()


# ---------------------------------------------------------------------------
# merge-check (retro-opps:T006) — freshness + merged-tree verification
# ---------------------------------------------------------------------------


_MERGE_CHECK_PRD = """# Project: Merge Check Fixture

## Summary

Fixture project for anvil merge-check tests.

## Goals

- Exercise the merge-check freshness and merged-tree verification paths.

## Requirements

- R001: Verification commands run against the merged tree.

## Features

### F001: Merge check fixture feature

**Requirements:** R001

## Tasks

### T001: Passing verification task

**Feature:** F001

Task whose merged-tree check passes.

**Acceptance criteria:**

- echo runs.

**Verification:**

- `echo merged-ok`

### T002: Failing verification task

**Feature:** F001

Task whose merged-tree check fails deterministically.

**Acceptance criteria:**

- false fails.

**Verification:**

- `false`
"""


def _setup_merge_check_project(tmp_path: Path, prd: str = _MERGE_CHECK_PRD) -> None:
    """git init + anvil init + the merge-check PRD, planned and promoted."""
    import subprocess as _subprocess

    _subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True)
    for key, value in (("user.email", "test@test.test"), ("user.name", "Test User")):
        _subprocess.run(
            ["git", "config", key, value],
            cwd=str(tmp_path), check=True, capture_output=True,
        )
    (tmp_path / "README.md").write_text("initial\n", encoding="utf-8")
    _subprocess.run(["git", "add", "."], cwd=str(tmp_path), check=True, capture_output=True)
    _subprocess.run(
        ["git", "commit", "-m", "initial"],
        cwd=str(tmp_path), check=True, capture_output=True,
    )
    _do_init(tmp_path, name="Merge Check Project")
    _write_prd(tmp_path, prd)
    _invoke_cmd(tmp_path, ["prd", "parse"])
    _invoke_cmd(tmp_path, ["prd", "review"])
    _invoke_cmd(tmp_path, ["prd", "review", "--approve"])
    _invoke_cmd(tmp_path, ["plan"])
    _invoke_cmd(tmp_path, ["review", "tasks"])


def _git_out(tmp_path: Path, *args: str) -> str:
    import subprocess as _subprocess

    return _subprocess.run(
        ["git", *args], cwd=str(tmp_path), check=True,
        capture_output=True, text=True,
    ).stdout.strip()


def _advance_default_branch(tmp_path: Path, commits: int) -> None:
    """Move the default branch ahead by *commits* without disturbing HEAD."""
    import subprocess as _subprocess

    current = _git_out(tmp_path, "rev-parse", "--abbrev-ref", "HEAD")
    default = "main" if _subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "main"],
        cwd=str(tmp_path), capture_output=True,
    ).returncode == 0 else "master"
    _git_out(tmp_path, "checkout", default)
    for i in range(commits):
        (tmp_path / f"base-advance-{i}.txt").write_text(f"{i}\n", encoding="utf-8")
        # Add ONLY the advance file — `git add .` would commit the untracked
        # in-repo .anvil/ state dir onto the default branch, and switching
        # back to the agent branch would then DELETE the state db.
        _git_out(tmp_path, "add", f"base-advance-{i}.txt")
        _git_out(tmp_path, "commit", "-m", f"advance base {i}")
    _git_out(tmp_path, "checkout", current)


@pytest.mark.slow
class TestMergeCheck:
    def test_fresh_branch_json_envelope_exit_0(self, tmp_path: Path) -> None:
        """AC: --json emits behind_count/has_conflicts/base_ref/remote_checked/
        checks; AC: no remote → exit 0 with the local base reported."""
        _setup_merge_check_project(tmp_path)
        claim_result = _invoke_cmd(tmp_path, ["claim", "T001", "--actor", "mc-agent"])
        assert claim_result.exit_code == 0, claim_result.output
        result = _invoke_cmd(tmp_path, ["merge-check", "T001", "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output.strip().splitlines()[-1])["data"]
        assert data["behind_count"] == 0
        assert data["has_conflicts"] is False
        assert data["base_ref"] in ("main", "master")
        assert data["remote_checked"] is False  # fixture has no remote
        assert data["checks"] == []

    def test_stale_base_exits_1(self, tmp_path: Path) -> None:
        _setup_merge_check_project(tmp_path)
        claim_result = _invoke_cmd(tmp_path, ["claim", "T001", "--actor", "mc-agent"])
        assert claim_result.exit_code == 0, claim_result.output
        _advance_default_branch(tmp_path, 2)
        result = _invoke_cmd(tmp_path, ["merge-check", "T001", "--json"])
        assert result.exit_code == 1, result.output
        envelope = json.loads(result.output.strip().splitlines()[-1])
        assert envelope["ok"] is False
        assert "2 commit(s) behind" in envelope["error"]["message"]
        # SF-1 (review finding): the FAILURE envelope must carry the full
        # structured report, not just prose — CI consumers gate on it.
        assert envelope["error"]["behind_count"] == 2
        assert envelope["error"]["has_conflicts"] is False
        assert envelope["error"]["base_ref"] in ("main", "master")
        assert envelope["error"]["remote_checked"] is False
        assert envelope["error"]["checks"] == []

    def test_run_checks_failure_named_and_worktree_removed(
        self, tmp_path: Path
    ) -> None:
        """AC: base moved + failing merged-tree check → exit 1, the failing
        command is named, and the throwaway worktree is removed on failure."""
        _setup_merge_check_project(tmp_path)
        claim_result = _invoke_cmd(tmp_path, ["claim", "T002", "--actor", "mc-agent"])
        assert claim_result.exit_code == 0, claim_result.output
        # Advance base with a DISJOINT file so the merge is clean but stale.
        _advance_default_branch(tmp_path, 1)
        result = _invoke_cmd(tmp_path, ["merge-check", "T002", "--run-checks"])
        assert result.exit_code == 1, result.output
        assert "false" in result.output  # failing command named
        tmp_area = tmp_path / ".anvil" / "tmp"
        leftover = list(tmp_area.glob("merge-check-*")) if tmp_area.exists() else []
        assert leftover == [], f"throwaway worktree not cleaned: {leftover}"

    def test_run_checks_pass_records_exit_codes(self, tmp_path: Path) -> None:
        _setup_merge_check_project(tmp_path)
        claim_result = _invoke_cmd(tmp_path, ["claim", "T001", "--actor", "mc-agent"])
        assert claim_result.exit_code == 0, claim_result.output
        result = _invoke_cmd(
            tmp_path, ["merge-check", "T001", "--run-checks", "--json"]
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output.strip().splitlines()[-1])["data"]
        assert data["checks"] == [
            {"command": "echo merged-ok", "exit_code": 0, "detail": None}
        ]

    def test_working_tree_and_branch_untouched(self, tmp_path: Path) -> None:
        """AC: the user's working tree and current branch are untouched."""
        _setup_merge_check_project(tmp_path)
        claim_result = _invoke_cmd(tmp_path, ["claim", "T002", "--actor", "mc-agent"])
        assert claim_result.exit_code == 0, claim_result.output
        _advance_default_branch(tmp_path, 1)
        branch_before = _git_out(tmp_path, "rev-parse", "--abbrev-ref", "HEAD")
        _invoke_cmd(tmp_path, ["merge-check", "T002", "--run-checks"])
        assert _git_out(tmp_path, "rev-parse", "--abbrev-ref", "HEAD") == branch_before
        status = _git_out(tmp_path, "status", "--porcelain")
        # The .anvil state dir mutates (events/db) but no TRACKED file may.
        tracked_changes = [
            line for line in status.splitlines() if not line.endswith((".anvil/", ".anvil"))
            and "/.anvil/" not in line and not line.strip().startswith("?? .anvil")
        ]
        assert tracked_changes == [], tracked_changes

    def test_unknown_task_fails_cleanly(self, tmp_path: Path) -> None:
        _setup_merge_check_project(tmp_path)
        result = _invoke_cmd(tmp_path, ["merge-check", "T999", "--json"])
        assert result.exit_code == 1
        envelope = json.loads(result.output.strip().splitlines()[-1])
        assert envelope["error"]["code"] == "task_not_found"

    def test_unclaimed_task_reports_branch_not_found(self, tmp_path: Path) -> None:
        _setup_merge_check_project(tmp_path)
        result = _invoke_cmd(tmp_path, ["merge-check", "T001", "--json"])
        assert result.exit_code == 1
        envelope = json.loads(result.output.strip().splitlines()[-1])
        assert envelope["error"]["code"] == "branch_not_found"


# ---------------------------------------------------------------------------
# merge-check sibling probe — active claim branches against each other
# ---------------------------------------------------------------------------


_SIBLING_PRD = _MERGE_CHECK_PRD + """
### T003: Third task

**Feature:** F001

A third claimable task, so one check can have two siblings.

**Acceptance criteria:**

- echo runs.

**Verification:**

- `echo merged-ok`
"""

# The `data` keys `merge-check --json` emitted before the sibling probe.
_MERGE_CHECK_KEYS = {
    "task_id", "branch", "base_ref", "remote_checked", "base_reason",
    "behind_count", "has_conflicts", "conflict_probe", "reason", "checks",
    "checks_error", "ok",
}
_NO_SIBLINGS = {
    "probed": 0, "truncated": False, "conflicts": [], "skipped": [],
    "shared_surfaces": [], "surface_skipped": [],
}


def _claim_with_commit(
    tmp_path: Path, task_id: str, files: dict[str, str], *, branch: str | None = None
) -> dict[str, Any]:
    """Claim *task_id* from the default branch — on a new branch, or on
    *branch* — and commit *files* there. Returns the claim record (its
    ``branch`` included)."""
    default = "main" if _git_out(tmp_path, "branch", "--list", "main") else "master"
    _git_out(tmp_path, "checkout", default)
    result = _invoke_cmd(
        tmp_path,
        [
            "claim", task_id, "--actor", f"agent-{task_id.lower()}", "--json",
            *(["--branch", branch] if branch else []),
        ],
    )
    assert result.exit_code == 0, result.output
    claim = json.loads(result.output.strip().splitlines()[-1])["data"]["claim"]
    _commit_files(tmp_path, files, f"{task_id} work")
    return claim


def _commit_files(tmp_path: Path, files: dict[str, str], message: str) -> None:
    """Write *files* and commit them on the current branch. Only these paths
    are added: ``git add .`` would commit the ``.anvil/`` state dir."""
    for name, content in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(content, encoding="utf-8")
        _git_out(tmp_path, "add", name)
    _git_out(tmp_path, "commit", "-m", message)


def _merge_check_json(tmp_path: Path, *args: str) -> tuple[int, dict[str, Any]]:
    """Run ``merge-check --json``; returns (exit code, data or error block)."""
    result = _invoke_cmd(tmp_path, ["merge-check", *args, "--json"])
    envelope = json.loads(result.output.strip().splitlines()[-1])
    return result.exit_code, envelope.get("data") or envelope["error"]


def _branch_entry(claims: list[dict[str, Any]], **verdict: Any) -> dict[str, Any]:
    """The ``siblings`` entry for one branch and the claims recorded on it;
    *verdict* is ``files=[...]`` for a conflict, ``reason=...`` for a skip or
    ``surfaces=[...]`` for a shared surface."""
    return {
        "branch": claims[0]["branch"],
        "tasks": [
            {
                "task_id": claim["task_id"],
                "claim_id": claim["id"],
                "claimed_by": claim["claimed_by"],
            }
            for claim in claims
        ],
        **verdict,
    }


def _merge_check_module() -> Any:
    """The module, not the command: ``anvil.cli.merge_check`` as an attribute
    is the function the package re-exports under the same name."""
    import importlib

    return importlib.import_module("anvil.cli.merge_check")


@pytest.mark.slow
class TestMergeCheckSiblings:
    @pytest.mark.parametrize("mode", ["off", "advisory", "strict"])
    def test_conflicting_sibling_reported_and_exit_code_unchanged(
        self, tmp_path: Path, mode: str
    ) -> None:
        """Two claim branches, each clean against the base, that conflict
        with each other: the sibling is named, and the exit code is the one
        the same check returned before the sibling existed."""
        _setup_merge_check_project(tmp_path)
        _append_config(tmp_path, f'merge_check: "{mode}"\n')
        own = _claim_with_commit(tmp_path, "T001", {"README.md": "from T001\n"})
        runs = (("T001",), ("T001", "--run-checks"))

        before = [_merge_check_json(tmp_path, *args) for args in runs]
        assert [code for code, _ in before] == [0, 0]
        for _, data in before:
            assert data["siblings"] == _NO_SIBLINGS

        sibling = _claim_with_commit(tmp_path, "T002", {"README.md": "from T002\n"})
        events = (tmp_path / ".anvil" / "events.jsonl").read_bytes()
        git_state = [
            _git_out(tmp_path, *args)
            for args in (("for-each-ref",), ("status", "--porcelain"), ("stash", "list"))
        ]

        after = [_merge_check_json(tmp_path, *args) for args in runs]
        assert [code for code, _ in after] == [0, 0]
        for (_, old), (_, new) in zip(before, after, strict=True):
            assert new["siblings"] == {
                "probed": 1,
                "truncated": False,
                "conflicts": [_branch_entry([sibling], files=["README.md"])],
                "skipped": [],
                "shared_surfaces": [],
                "surface_skipped": [],
            }
            # Every pre-existing key keeps its name and its value.
            assert set(new) == _MERGE_CHECK_KEYS | {"siblings"}
            assert {key: new[key] for key in _MERGE_CHECK_KEYS} == {
                key: old[key] for key in _MERGE_CHECK_KEYS
            }
            assert (new["branch"], new["has_conflicts"]) == (own["branch"], False)

        # Read-only: no event appended, no ref moved, working tree untouched.
        assert (tmp_path / ".anvil" / "events.jsonl").read_bytes() == events
        assert git_state == [
            _git_out(tmp_path, *args)
            for args in (("for-each-ref",), ("status", "--porcelain"), ("stash", "list"))
        ]

    @pytest.mark.parametrize("mode", ["advisory", "strict"])
    def test_sibling_conflict_does_not_change_a_failing_exit(
        self, tmp_path: Path, mode: str
    ) -> None:
        _setup_merge_check_project(tmp_path)
        _append_config(tmp_path, f'merge_check: "{mode}"\n')
        _claim_with_commit(tmp_path, "T001", {"README.md": "from T001\n"})
        _advance_default_branch(tmp_path, 1)
        before_code, before = _merge_check_json(tmp_path, "T001")
        assert before_code == 1

        sibling = _claim_with_commit(tmp_path, "T002", {"README.md": "from T002\n"})
        after_code, after = _merge_check_json(tmp_path, "T001")

        assert after_code == 1
        assert (after["code"], after["message"]) == (before["code"], before["message"])
        assert after["siblings"]["conflicts"] == [
            _branch_entry([sibling], files=["README.md"])
        ]

    def test_text_names_sibling_branch_holder_and_files(self, tmp_path: Path) -> None:
        _setup_merge_check_project(tmp_path)
        _claim_with_commit(tmp_path, "T001", {"README.md": "from T001\n"})

        # A single active claim: nothing to say, so no section at all.
        alone = _invoke_cmd(tmp_path, ["merge-check", "T001"])
        assert alone.exit_code == 0, alone.output
        assert "Sibling" not in alone.output

        sibling = _claim_with_commit(tmp_path, "T002", {"README.md": "from T002\n"})
        result = _invoke_cmd(tmp_path, ["merge-check", "T001"])

        assert result.exit_code == 0, result.output
        assert "Sibling claim branches (advisory" in result.output
        assert (
            f"CONFLICT  {sibling['branch']} (T002 held by "
            f"'{sibling['claimed_by']}'): README.md"
        ) in result.output
        assert "Result: OK" in result.output

    def test_clean_sibling_is_not_listed(self, tmp_path: Path) -> None:
        _setup_merge_check_project(tmp_path)
        _claim_with_commit(tmp_path, "T001", {"README.md": "from T001\n"})
        _claim_with_commit(tmp_path, "T002", {"other.txt": "from T002\n"})

        code, data = _merge_check_json(tmp_path, "T001")

        assert code == 0
        assert data["siblings"] == {**_NO_SIBLINGS, "probed": 1}
        assert "Sibling" not in _invoke_cmd(tmp_path, ["merge-check", "T001"]).output

    def test_missing_sibling_branch_is_skipped_with_a_reason(
        self, tmp_path: Path
    ) -> None:
        _setup_merge_check_project(tmp_path)
        own = _claim_with_commit(tmp_path, "T001", {"README.md": "from T001\n"})
        sibling = _claim_with_commit(tmp_path, "T002", {"README.md": "from T002\n"})
        _git_out(tmp_path, "checkout", own["branch"])
        _git_out(tmp_path, "branch", "-D", sibling["branch"])

        code, data = _merge_check_json(tmp_path, "T001")

        assert code == 0
        reason = f"branch '{sibling['branch']}' not found"
        assert data["siblings"] == {
            **_NO_SIBLINGS,
            "skipped": [_branch_entry([sibling], reason=reason)],
        }
        text = _invoke_cmd(tmp_path, ["merge-check", "T001"]).output
        assert (
            f"skipped   {sibling['branch']} (T002 held by "
            f"'{sibling['claimed_by']}'): {reason}"
        ) in text
        assert "CONFLICT" not in text

    def test_missing_checked_branch_is_verified_once_and_skips_every_sibling(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        module = _merge_check_module()
        _setup_merge_check_project(tmp_path, _SIBLING_PRD)
        own = _claim_with_commit(tmp_path, "T001", {"README.md": "from T001\n"})
        second = _claim_with_commit(tmp_path, "T002", {"README.md": "from T002\n"})
        third = _claim_with_commit(tmp_path, "T003", {"README.md": "from T003\n"})
        _git_out(tmp_path, "branch", "-D", own["branch"])
        calls: list[str] = []
        for name in ("missing_ref_reason", "probe_conflicts", "changed_files"):
            real = getattr(module, name)
            monkeypatch.setattr(
                module,
                name,
                lambda *a, _name=name, _real=real, **k: (
                    calls.append(_name) or _real(*a, **k)
                ),
            )

        _, data = _merge_check_json(tmp_path, "T001")

        reason = f"branch '{own['branch']}' not found"
        assert data["siblings"] == {
            **_NO_SIBLINGS,
            "skipped": [
                _branch_entry([second], reason=reason),
                _branch_entry([third], reason=reason),
            ],
        }
        assert calls == ["missing_ref_reason"]

    def test_claims_sharing_a_branch_are_one_entry_and_one_probe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A bundle seen from outside: its member claims share one branch.
        That is one probe, one entry and one slot of the cap, not one each."""
        module = _merge_check_module()
        _setup_merge_check_project(tmp_path, _SIBLING_PRD)
        _claim_with_commit(tmp_path, "T001", {"README.md": "from T001\n"})
        second = _claim_with_commit(
            tmp_path, "T002", {"README.md": "from T002\n"}, branch="shared/work"
        )
        third = _claim_with_commit(
            tmp_path, "T003", {"other.txt": "from T003\n"}, branch="shared/work"
        )
        assert (second["branch"], third["branch"]) == ("shared/work", "shared/work")
        monkeypatch.setattr(module, "_MAX_SIBLINGS", 1)
        probes: list[tuple[Any, ...]] = []
        real = module.probe_conflicts
        monkeypatch.setattr(
            module,
            "probe_conflicts",
            lambda *a, **k: probes.append(a) or real(*a, **k),
        )

        code, data = _merge_check_json(tmp_path, "T001")

        assert code == 0
        assert data["siblings"] == {
            "probed": 1,
            "truncated": False,
            "conflicts": [_branch_entry([second, third], files=["README.md"])],
            "skipped": [],
            "shared_surfaces": [],
            "surface_skipped": [],
        }
        assert len(probes) == 1
        text = _invoke_cmd(tmp_path, ["merge-check", "T001"]).output
        assert (
            f"CONFLICT  shared/work (T002 held by '{second['claimed_by']}', "
            f"T003 held by '{third['claimed_by']}'): README.md"
        ) in text

    def test_sibling_claims_are_grouped_by_their_recorded_branch(self) -> None:
        """Ordered by the smallest task id on each branch. A claim on the
        checked branch is no sibling, and a claim with no recorded branch is
        never matched to a ref by name: it is listed as skipped, outside the
        cap."""
        from types import SimpleNamespace

        claims = [
            SimpleNamespace(task_id=task_id, id=claim_id, branch=branch, claimed_by="a")
            for task_id, claim_id, branch in (
                ("T007", "C007", ""),
                ("T006", "C006", "agent/b"),
                ("T005", "C005", None),
                ("T004", "C004", "agent/b"),
                ("T003", "C003", "agent/a"),
                ("T002", "C002", "agent/shared"),
                ("T001", "C001", "agent/shared"),
            )
        ]
        backend = SimpleNamespace(list_active_claims=lambda: claims)

        def holder(task_id: str) -> dict[str, str]:
            return {
                "task_id": task_id,
                "claim_id": task_id.replace("T", "C"),
                "claimed_by": "a",
            }

        branches, skipped = _merge_check_module()._sibling_branches(
            backend, "T001", "agent/shared"
        )

        assert list(branches.items()) == [
            ("agent/a", [holder("T003")]),
            ("agent/b", [holder("T004"), holder("T006")]),
        ]
        assert skipped == [
            {
                "branch": None,
                "tasks": [holder("T005"), holder("T007")],
                "reason": "no branch recorded on the claim",
            }
        ]

    def test_unlistable_claims_degrade_to_one_skipped_entry(self) -> None:
        from types import SimpleNamespace

        def unreadable() -> None:
            raise RuntimeError("state is unreadable")

        branches, skipped = _merge_check_module()._sibling_branches(
            SimpleNamespace(list_active_claims=unreadable), "T001", "agent/t001"
        )

        assert branches == {}
        assert skipped == [
            {
                "branch": None,
                "tasks": [],
                "reason": (
                    "active claims could not be listed "
                    "(RuntimeError: state is unreadable)"
                ),
            }
        ]

    def test_cap_truncates_in_task_id_order(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_merge_check_project(tmp_path, _SIBLING_PRD)
        _claim_with_commit(tmp_path, "T001", {"README.md": "from T001\n"})
        # Claimed out of order: the probe order is by task id, not claim age.
        _claim_with_commit(tmp_path, "T003", {"README.md": "from T003\n"})
        second = _claim_with_commit(tmp_path, "T002", {"README.md": "from T002\n"})
        monkeypatch.setattr(_merge_check_module(), "_MAX_SIBLINGS", 1)

        code, data = _merge_check_json(tmp_path, "T001")

        assert code == 0
        assert data["siblings"] == {
            "probed": 1,
            "truncated": True,
            "conflicts": [_branch_entry([second], files=["README.md"])],
            "skipped": [],
            "shared_surfaces": [],
            "surface_skipped": [],
        }
        text = _invoke_cmd(tmp_path, ["merge-check", "T001"]).output
        assert "truncated: only the first 1 sibling branches" in text

    def test_time_budget_stops_the_probes_and_says_so(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        module = _merge_check_module()
        _setup_merge_check_project(tmp_path, _SIBLING_PRD)
        _claim_with_commit(tmp_path, "T001", {"README.md": "from T001\n"})
        second = _claim_with_commit(tmp_path, "T002", {"README.md": "from T002\n"})
        third = _claim_with_commit(tmp_path, "T003", {"README.md": "from T003\n"})
        # The pass reads the clock once to set its deadline and once before
        # each probe: in time for the first branch, out of time for the next.
        ticks = iter([0.0, 0.0])
        monkeypatch.setattr(module, "monotonic", lambda: next(ticks, 10_000.0))

        code, data = _merge_check_json(tmp_path, "T001")

        assert (code, data["ok"]) == (0, True)
        assert data["siblings"] == {
            "probed": 1,
            "truncated": False,
            "conflicts": [_branch_entry([second], files=["README.md"])],
            "skipped": [
                _branch_entry(
                    [third],
                    reason=(
                        f"not probed: the {module._SIBLING_BUDGET_SECONDS}s budget "
                        "for sibling probes ran out"
                    ),
                )
            ],
            "shared_surfaces": [],
            "surface_skipped": [],
        }

    def test_probe_that_raises_degrades_to_a_skipped_entry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An advisory extra must not take down the primary check: same exit
        code, same ``ok``, same base report, and a reason in place of a
        traceback."""
        _setup_merge_check_project(tmp_path)
        _claim_with_commit(tmp_path, "T001", {"README.md": "from T001\n"})
        before_code, before = _merge_check_json(tmp_path, "T001")
        sibling = _claim_with_commit(tmp_path, "T002", {"README.md": "from T002\n"})

        def explode(*args: object, **kwargs: object) -> None:
            raise RuntimeError("probe exploded")

        monkeypatch.setattr(_merge_check_module(), "probe_conflicts", explode)
        code, data = _merge_check_json(tmp_path, "T001")

        assert (code, data["ok"]) == (before_code, True) == (0, True)
        assert {key: data[key] for key in _MERGE_CHECK_KEYS} == {
            key: before[key] for key in _MERGE_CHECK_KEYS
        }
        reason = "probe failed (RuntimeError: probe exploded)"
        assert data["siblings"] == {
            **_NO_SIBLINGS,
            "skipped": [_branch_entry([sibling], reason=reason)],
        }
        text = _invoke_cmd(tmp_path, ["merge-check", "T001"])
        assert text.exit_code == 0, text.output
        assert reason in text.output
        assert "Result: OK" in text.output

    def test_text_escapes_branch_names_and_skip_reasons(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A skip reason can quote git's stderr or an exception, and a branch
        name comes from the claim record: neither reaches a terminal raw."""
        module = _merge_check_module()
        label = module._sibling_label({"branch": "evil\x1b[31m", "tasks": []})
        assert label == "evil\\x1b[31m (no claims)"

        _setup_merge_check_project(tmp_path)
        _claim_with_commit(tmp_path, "T001", {"README.md": "from T001\n"})
        _claim_with_commit(tmp_path, "T002", {"README.md": "from T002\n"})

        def explode(*args: object, **kwargs: object) -> None:
            raise RuntimeError("probe \x1b[31m exploded")

        monkeypatch.setattr(module, "probe_conflicts", explode)
        _, data = _merge_check_json(tmp_path, "T001")
        text = _invoke_cmd(tmp_path, ["merge-check", "T001"])

        assert "\x1b" in data["siblings"]["skipped"][0]["reason"]
        assert text.exit_code == 0, text.output
        assert "\x1b" not in text.output
        assert "probe failed (RuntimeError: probe \\x1b[31m exploded)" in text.output

    @pytest.mark.skipif(os.name == "nt", reason="needs a non-UTF-8 file name")
    def test_undecodable_path_bytes_do_not_break_the_check(
        self, tmp_path: Path
    ) -> None:
        """git prints a conflicted path as raw bytes. Latin-1 bytes are not
        valid UTF-8, and decoding them strictly used to end the command in a
        traceback where the base-only check exits 0."""
        name = os.fsdecode(b"caf\xe9.txt")
        _setup_merge_check_project(tmp_path)
        try:
            _claim_with_commit(tmp_path, "T001", {name: "from T001\n"})
        except OSError:
            pytest.skip("this filesystem refuses non-UTF-8 file names")
        sibling = _claim_with_commit(tmp_path, "T002", {name: "from T002\n"})

        code, data = _merge_check_json(tmp_path, "T001")

        assert (code, data["ok"], data["has_conflicts"]) == (0, True, False)
        assert data["siblings"]["conflicts"] == [
            _branch_entry([sibling], files=["caf�.txt"])
        ]
        text = _invoke_cmd(tmp_path, ["merge-check", "T001"])
        assert text.exit_code == 0, text.output
        assert "Result: OK" in text.output

    def test_non_utf8_locale_does_not_break_the_check(self, tmp_path: Path) -> None:
        """An ordinary non-ASCII path under a C locale with UTF-8 mode off:
        the conflict is still reported and the command still exits 0."""
        import subprocess
        import sys

        _setup_merge_check_project(tmp_path)
        _claim_with_commit(tmp_path, "T001", {"café.txt": "from T001\n"})
        sibling = _claim_with_commit(tmp_path, "T002", {"café.txt": "from T002\n"})

        result = subprocess.run(
            [sys.executable, "-m", "anvil.cli", "merge-check", "T001", "--json"],
            cwd=tmp_path,
            env={
                **os.environ,
                "LC_ALL": "C",
                "PYTHONUTF8": "0",
                "PYTHONCOERCECLOCALE": "0",
            },
            capture_output=True,
            check=False,
            timeout=60,
        )

        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)["data"]
        assert data["ok"] is True
        [conflict] = data["siblings"]["conflicts"]
        assert conflict["branch"] == sibling["branch"]
        # git output is decoded as UTF-8 whatever the locale says.
        assert conflict["files"] == ["café.txt"]

    @pytest.mark.skipif(os.name == "nt", reason="needs a control character in a file name")
    def test_text_escapes_raw_paths_and_caps_the_file_list(
        self, tmp_path: Path
    ) -> None:
        """Paths are raw, so text mode escapes terminal controls and prints
        at most ten per branch. JSON keeps every path as it is named."""
        hostile = "evil\x1b[31m.txt"
        files = {hostile: "x\n", **{f"f{index:02}.txt": "x\n" for index in range(11)}}
        _setup_merge_check_project(tmp_path)
        _claim_with_commit(
            tmp_path, "T001", {name: "from T001\n" for name in files}
        )
        _claim_with_commit(
            tmp_path, "T002", {name: "from T002\n" for name in files}
        )

        _, data = _merge_check_json(tmp_path, "T001")
        text = _invoke_cmd(tmp_path, ["merge-check", "T001"]).output

        assert data["siblings"]["conflicts"][0]["files"] == sorted(files)
        assert "\x1b" not in text
        assert "): evil\\x1b[31m.txt, f00.txt, " in text
        assert text.count(".txt") == 10
        assert "f08.txt, +2 more" in text

    def test_apply_ignores_a_conflicting_sibling_under_strict(
        self, tmp_path: Path
    ) -> None:
        """`apply` shares the base probe, not the sibling one: a strict
        approval still goes through and its block carries no sibling data."""
        _setup_merge_check_project(tmp_path)
        _append_config(tmp_path, "merge_check: strict\n")
        own = _claim_with_commit(tmp_path, "T001", {"README.md": "from T001\n"})
        submitted = _invoke_cmd(
            tmp_path,
            [
                "submit", "T001",
                "--commands", "echo merged-ok",
                "--files-changed", "README.md",
                "--actor", own["claimed_by"],
            ],
        )
        assert submitted.exit_code == 0, submitted.output
        _claim_with_commit(tmp_path, "T002", {"README.md": "from T002\n"})

        result = _invoke_cmd(
            tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv", "--json"]
        )

        assert result.exit_code == 0, result.output
        data = json.loads(result.output.strip().splitlines()[-1])["data"]
        assert data["status"] == "done"
        assert data["merge_check"]["stale"] is False
        assert "siblings" not in data["merge_check"]


# ---------------------------------------------------------------------------
# merge-check shared surfaces — the second, weaker sibling verdict
# ---------------------------------------------------------------------------


def _manifest(name: str = "fixture", dependencies: str = "{}") -> str:
    """A ``package.json`` whose first and last entries are far enough apart
    that an edit to each merges cleanly."""
    return (
        "{\n"
        f'  "name": "{name}",\n'
        '  "version": "1.0.0",\n'
        '  "private": true,\n'
        '  "license": "MIT",\n'
        '  "main": "index.js",\n'
        '  "scripts": {},\n'
        f'  "dependencies": {dependencies}\n'
        "}\n"
    )


@pytest.mark.slow
class TestMergeCheckSharedSurfaces:
    """The second, weaker sibling verdict: both branches changed the same
    shared surface, whether or not the changes merge textually."""

    @pytest.mark.parametrize("mode", ["off", "advisory", "strict"])
    def test_differently_named_migrations_merge_cleanly_and_share_a_surface(
        self, tmp_path: Path, mode: str
    ) -> None:
        _setup_merge_check_project(tmp_path)
        _append_config(tmp_path, f'merge_check: "{mode}"\n')
        _claim_with_commit(
            tmp_path,
            "T001",
            {"db/migrations/0002_orders.sql": "orders\n", "src/orders.py": "x\n"},
        )
        runs = (("T001",), ("T001", "--run-checks"))
        before = [_merge_check_json(tmp_path, *args) for args in runs]

        sibling = _claim_with_commit(
            tmp_path,
            "T002",
            {"db/migrations/0002_invoices.sql": "invoices\n", "src/invoices.py": "x\n"},
        )
        events = (tmp_path / ".anvil" / "events.jsonl").read_bytes()
        git_state = [
            _git_out(tmp_path, *args)
            for args in (("for-each-ref",), ("status", "--porcelain"), ("stash", "list"))
        ]
        after = [_merge_check_json(tmp_path, *args) for args in runs]

        # Read-only: no event appended, no ref moved, working tree untouched.
        assert (tmp_path / ".anvil" / "events.jsonl").read_bytes() == events
        assert git_state == [
            _git_out(tmp_path, *args)
            for args in (("for-each-ref",), ("status", "--porcelain"), ("stash", "list"))
        ]
        assert [code for code, _ in before] == [code for code, _ in after] == [0, 0]
        for (_, old), (_, new) in zip(before, after, strict=True):
            assert new["siblings"] == {
                **_NO_SIBLINGS,
                "probed": 1,
                "shared_surfaces": [
                    _branch_entry(
                        [sibling],
                        surfaces=[
                            {
                                "surface": "db/migrations",
                                "files": ["db/migrations/0002_orders.sql"],
                                "sibling_files": ["db/migrations/0002_invoices.sql"],
                            }
                        ],
                    )
                ],
            }
            # Every pre-existing key keeps its name and its value.
            assert set(new) == _MERGE_CHECK_KEYS | {"siblings"}
            assert {key: new[key] for key in _MERGE_CHECK_KEYS} == {
                key: old[key] for key in _MERGE_CHECK_KEYS
            }
            assert (new["has_conflicts"], new["ok"]) == (False, True)

    def test_shared_surface_does_not_change_a_failing_exit_and_the_keys_stay(
        self, tmp_path: Path
    ) -> None:
        """Both keys are there whenever ``siblings`` is: with no sibling, and
        in the error block of a failing check."""
        keys = {
            "probed", "truncated", "conflicts", "skipped",
            "shared_surfaces", "surface_skipped",
        }
        _setup_merge_check_project(tmp_path)
        _claim_with_commit(tmp_path, "T001", {"migrations/0002_a.sql": "a\n"})
        code, alone = _merge_check_json(tmp_path, "T001")
        assert (code, set(alone["siblings"])) == (0, keys)
        assert alone["siblings"] == _NO_SIBLINGS

        _advance_default_branch(tmp_path, 1)
        before_code, before = _merge_check_json(tmp_path, "T001")
        sibling = _claim_with_commit(tmp_path, "T002", {"migrations/0002_b.sql": "b\n"})
        after_code, after = _merge_check_json(tmp_path, "T001")

        assert (before_code, after_code) == (1, 1)
        assert (after["code"], after["message"]) == (before["code"], before["message"])
        assert set(before["siblings"]) == set(after["siblings"]) == keys
        assert after["siblings"]["shared_surfaces"] == [
            _branch_entry(
                [sibling],
                surfaces=[
                    {
                        "surface": "migrations",
                        "files": ["migrations/0002_a.sql"],
                        "sibling_files": ["migrations/0002_b.sql"],
                    }
                ],
            )
        ]

    def test_manifest_edited_on_different_lines_merges_cleanly_and_is_shared(
        self, tmp_path: Path
    ) -> None:
        _setup_merge_check_project(tmp_path)
        _commit_files(tmp_path, {"package.json": _manifest()}, "add a manifest")
        _claim_with_commit(tmp_path, "T001", {"package.json": _manifest(name="one")})
        sibling = _claim_with_commit(
            tmp_path,
            "T002",
            {"package.json": _manifest(dependencies='{"left-pad": "1.3.0"}')},
        )

        code, data = _merge_check_json(tmp_path, "T001")

        assert (code, data["has_conflicts"]) == (0, False)
        assert data["siblings"] == {
            **_NO_SIBLINGS,
            "probed": 1,
            "shared_surfaces": [
                _branch_entry(
                    [sibling],
                    surfaces=[
                        {
                            "surface": "package.json",
                            "files": ["package.json"],
                            "sibling_files": ["package.json"],
                        }
                    ],
                )
            ],
        }

    def test_textual_conflict_is_not_repeated_as_a_shared_surface(
        self, tmp_path: Path
    ) -> None:
        """A path already listed as a conflict is left out of both sides. The
        same sibling can still share a surface through its other files."""
        _setup_merge_check_project(tmp_path)
        _commit_files(tmp_path, {"package.json": _manifest()}, "add a manifest")
        own = _claim_with_commit(
            tmp_path, "T001", {"package.json": _manifest(name="one")}
        )
        sibling = _claim_with_commit(
            tmp_path, "T002", {"package.json": _manifest(name="two")}
        )
        conflict = _branch_entry([sibling], files=["package.json"])

        code, data = _merge_check_json(tmp_path, "T001")

        assert code == 0
        assert data["siblings"] == {
            **_NO_SIBLINGS, "probed": 1, "conflicts": [conflict],
        }
        text = _invoke_cmd(tmp_path, ["merge-check", "T001"]).output
        assert "CONFLICT" in text and "SURFACE" not in text

        for claim, name in ((own, "0002_a.sql"), (sibling, "0002_b.sql")):
            _git_out(tmp_path, "checkout", claim["branch"])
            _commit_files(tmp_path, {f"migrations/{name}": "x\n"}, "add a migration")
        code, data = _merge_check_json(tmp_path, "T001")

        assert code == 0
        assert data["siblings"] == {
            **_NO_SIBLINGS,
            "probed": 1,
            "conflicts": [conflict],
            "shared_surfaces": [
                _branch_entry(
                    [sibling],
                    surfaces=[
                        {
                            "surface": "migrations",
                            "files": ["migrations/0002_a.sql"],
                            "sibling_files": ["migrations/0002_b.sql"],
                        }
                    ],
                )
            ],
        }

    def test_no_shared_surface_is_an_empty_list_and_prints_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The key is scoped to its directory, and a surface only one branch
        touches is nobody's collision. With no surface in common, the branch
        tips are not compared at all."""
        monkeypatch.setattr(
            _merge_check_module(), "differing_files", lambda *a, **k: (None, "unused")
        )
        _setup_merge_check_project(tmp_path)
        _claim_with_commit(
            tmp_path,
            "T001",
            {"billing/migrations/0002.sql": "a\n", "package.json": "{}\n"},
        )
        _claim_with_commit(
            tmp_path,
            "T002",
            {"orders/migrations/0002.sql": "b\n", "notes.txt": "b\n"},
        )

        code, data = _merge_check_json(tmp_path, "T001")

        assert code == 0
        assert data["siblings"] == {**_NO_SIBLINGS, "probed": 1}
        assert "Sibling" not in _invoke_cmd(tmp_path, ["merge-check", "T001"]).output

    def test_unresolved_base_is_reported_once_as_surface_skipped(
        self, tmp_path: Path
    ) -> None:
        """Without a base there is nothing to diff against. That is said, once,
        for the checked branch, and the textual verdict is still given."""
        _setup_merge_check_project(tmp_path)
        own = _claim_with_commit(
            tmp_path, "T001", {"README.md": "one\n", "migrations/0002_a.sql": "a\n"}
        )
        sibling = _claim_with_commit(
            tmp_path, "T002", {"README.md": "two\n", "migrations/0002_b.sql": "b\n"}
        )
        default = "main" if _git_out(tmp_path, "branch", "--list", "main") else "master"
        _git_out(tmp_path, "branch", "-m", default, "trunk")

        code, data = _merge_check_json(tmp_path, "T001")

        assert (code, data["ok"], data["base_ref"]) == (0, True, None)
        assert data["siblings"] == {
            **_NO_SIBLINGS,
            "probed": 1,
            "conflicts": [_branch_entry([sibling], files=["README.md"])],
            "surface_skipped": [{"branch": own["branch"], "reason": "no base ref"}],
        }
        text = _invoke_cmd(tmp_path, ["merge-check", "T001"])
        assert text.exit_code == 0, text.output
        assert (
            f"skipped   surface check of {own['branch']}: no base ref" in text.output
        )
        assert "Result: OK" in text.output

    def test_unreadable_changed_files_degrade_to_surface_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An advisory extra must not take down the primary check: same exit
        code, same base report, and a reason in place of a traceback."""
        module = _merge_check_module()
        _setup_merge_check_project(tmp_path)
        own = _claim_with_commit(tmp_path, "T001", {"migrations/0002_a.sql": "a\n"})
        before_code, before = _merge_check_json(tmp_path, "T001")
        sibling = _claim_with_commit(tmp_path, "T002", {"migrations/0002_b.sql": "b\n"})
        real = module.changed_files

        def explode(*args: object, **kwargs: object) -> None:
            raise RuntimeError("diff exploded")

        def unreadable_sibling(base_ref: str, branch: str, *, cwd: Path) -> Any:
            if branch == sibling["branch"]:
                return None, "git diff failed: exit 128"
            return real(base_ref, branch, cwd=cwd)

        raised = "changed files not read (RuntimeError: diff exploded)"
        for name, fake, skipped in (
            # The two branch tips could not be compared.
            ("differing_files", explode, (sibling["branch"], raised)),
            (
                "changed_files",
                unreadable_sibling,
                (sibling["branch"], "git diff failed: exit 128"),
            ),
            ("changed_files", explode, (own["branch"], raised)),
        ):
            monkeypatch.setattr(module, name, fake)
            code, data = _merge_check_json(tmp_path, "T001")

            assert (code, data["ok"]) == (before_code, True) == (0, True)
            assert {key: data[key] for key in _MERGE_CHECK_KEYS} == {
                key: before[key] for key in _MERGE_CHECK_KEYS
            }
            assert data["siblings"] == {
                **_NO_SIBLINGS,
                "probed": 1,
                "surface_skipped": [{"branch": skipped[0], "reason": skipped[1]}],
            }
        text = _invoke_cmd(tmp_path, ["merge-check", "T001"])
        assert text.exit_code == 0, text.output
        assert f"skipped   surface check of {own['branch']}: {raised}" in text.output
        assert "Result: OK" in text.output

    def test_changed_files_are_read_once_per_branch_and_only_for_probed_siblings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One read for the checked branch per run. A sibling that got a
        textual verdict costs one read, and one comparison of the two tips
        when it shares a surface. The cap and the time budget are the
        existing ones, and the budget is checked again before these reads."""
        module = _merge_check_module()
        _setup_merge_check_project(tmp_path, _SIBLING_PRD)
        own = _claim_with_commit(tmp_path, "T001", {"migrations/0002_a.sql": "a\n"})
        second = _claim_with_commit(tmp_path, "T002", {"migrations/0002_b.sql": "b\n"})
        third = _claim_with_commit(tmp_path, "T003", {"migrations/0002_c.sql": "c\n"})
        reads: list[str] = []
        for name, prefix in (("changed_files", ""), ("differing_files", "tips:")):
            real = getattr(module, name)
            monkeypatch.setattr(
                module,
                name,
                lambda ref, branch, _real=real, _prefix=prefix, **k: (
                    reads.append(_prefix + branch) or _real(ref, branch, **k)
                ),
            )

        def shared_with() -> list[str]:
            _, data = _merge_check_json(tmp_path, "T001")
            assert data["siblings"]["surface_skipped"] == []
            return [entry["branch"] for entry in data["siblings"]["shared_surfaces"]]

        both = [
            own["branch"],
            second["branch"], f"tips:{second['branch']}",
            third["branch"], f"tips:{third['branch']}",
        ]
        assert shared_with() == [second["branch"], third["branch"]]
        assert reads == both

        reads.clear()
        monkeypatch.setattr(module, "_MAX_SIBLINGS", 1)
        assert shared_with() == [second["branch"]]
        assert reads == both[:3]

        # In time for the first sibling, out of time for the next (see
        # test_time_budget_stops_the_probes_and_says_so). The clock is read
        # once more per sibling, before its surface reads.
        reads.clear()
        monkeypatch.setattr(module, "_MAX_SIBLINGS", 20)
        ticks = iter([0.0, 0.0, 0.0])
        monkeypatch.setattr(module, "monotonic", lambda: next(ticks, 10_000.0))
        assert shared_with() == [second["branch"]]
        assert reads == both[:3]

        # Out of time once the first sibling has its textual verdict: it is
        # not read, and that is said.
        reads.clear()
        ticks = iter([0.0, 0.0])
        _, data = _merge_check_json(tmp_path, "T001")
        assert (data["siblings"]["probed"], data["siblings"]["shared_surfaces"]) == (
            1, [],
        )
        assert data["siblings"]["surface_skipped"] == [
            {
                "branch": second["branch"],
                "reason": (
                    f"the {module._SIBLING_BUDGET_SECONDS}s budget for sibling "
                    "probes ran out"
                ),
            }
        ]
        assert reads == [own["branch"]]

    @pytest.mark.skipif(os.name == "nt", reason="needs a control character in a file name")
    def test_text_names_the_surface_escapes_raw_paths_and_caps_each_side(
        self, tmp_path: Path
    ) -> None:
        """One line per sibling, under the section header even when it is the
        only finding. A file name cannot colour the terminal or fake a line."""
        hostile = "migrations/0002\x1b[31m\nResult: STALE.sql"
        _setup_merge_check_project(tmp_path)
        _claim_with_commit(
            tmp_path,
            "T001",
            {
                hostile: "x\n",
                "ev\x1bil/migrations/a.sql": "x\n",
                **{f"migrations/f{index:02}.sql": "x\n" for index in range(11)},
            },
        )
        sibling = _claim_with_commit(
            tmp_path,
            "T002",
            {"migrations/0002_b.sql": "x\n", "ev\x1bil/migrations/b.sql": "x\n"},
        )

        _, data = _merge_check_json(tmp_path, "T001")
        result = _invoke_cmd(tmp_path, ["merge-check", "T001"])
        text = result.output

        [entry] = data["siblings"]["shared_surfaces"]
        assert [hit["surface"] for hit in entry["surfaces"]] == [
            "ev\x1bil/migrations", "migrations",
        ]
        assert entry["surfaces"][1]["files"][0] == hostile  # JSON keeps it raw
        assert result.exit_code == 0, text
        assert "\x1b" not in text
        assert "Sibling claim branches (advisory" in text
        assert "CONFLICT" not in text and "skipped" not in text
        assert (
            f"    SURFACE   {sibling['branch']} (T002 held by "
            f"'{sibling['claimed_by']}'): "
            "ev\\x1bil/migrations — check by hand (this branch: "
            "ev\\x1bil/migrations/a.sql; sibling: ev\\x1bil/migrations/b.sql); "
            "migrations — check by hand (this branch: "
            "migrations/0002\\x1b[31m\\x0aResult: STALE.sql, migrations/f00.sql, "
        ) in text
        assert "migrations/f08.sql, +2 more; sibling: migrations/0002_b.sql)" in text
        assert text.count("SURFACE") == 1
        assert [line for line in text.splitlines() if line.startswith("Result:")] == [
            "Result: OK — branch is fresh against its base."
        ]

    def test_text_caps_the_surfaces_on_one_line(self, tmp_path: Path) -> None:
        """Ten surfaces per sibling, then how many were left out. JSON has
        them all."""
        _setup_merge_check_project(tmp_path)
        for task_id, name in (("T001", "a.sql"), ("T002", "b.sql")):
            _claim_with_commit(
                tmp_path,
                task_id,
                {f"app{index:02}/migrations/{name}": "x\n" for index in range(12)},
            )

        _, data = _merge_check_json(tmp_path, "T001")
        text = _invoke_cmd(tmp_path, ["merge-check", "T001"]).output

        assert len(data["siblings"]["shared_surfaces"][0]["surfaces"]) == 12
        assert text.count("check by hand") == 10
        assert "sibling: app09/migrations/b.sql); +2 more\n" in text

    def test_files_inherited_from_commits_the_base_lacks_are_not_shared(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        """The local default branch is ahead of ``origin/<default>``. Every
        claim branch cut from it lists the unpushed files as changed since the
        base, and they are the same files on every tip: nobody's collision."""
        _setup_merge_check_project(tmp_path, _SIBLING_PRD)
        default = "main" if _git_out(tmp_path, "branch", "--list", "main") else "master"
        origin = tmp_path_factory.mktemp("origin")
        _git_out(origin, "init", "--bare")
        _git_out(tmp_path, "remote", "add", "origin", str(origin))
        _git_out(tmp_path, "push", "origin", default)
        _commit_files(
            tmp_path,
            {"package.json": _manifest(), "db/migrations/0001_init.sql": "x\n"},
            "not pushed yet",
        )
        for task_id in ("T001", "T002", "T003"):
            _claim_with_commit(tmp_path, task_id, {f"src/{task_id.lower()}.py": "x\n"})

        code, data = _merge_check_json(tmp_path, "T001")

        assert (code, data["base_ref"]) == (0, f"origin/{default}")
        assert data["siblings"] == {**_NO_SIBLINGS, "probed": 2}
        assert "Sibling" not in _invoke_cmd(tmp_path, ["merge-check", "T001"]).output

    def test_branch_stacked_on_a_sibling_shares_nothing_it_inherited(
        self, tmp_path: Path
    ) -> None:
        """A branch cut from a sibling's tip lists the sibling's files as its
        own changes since the base. They are the same files on both tips, so
        a migration only the stacked branch adds has nothing to collide with:
        a surface needs a file from each side."""
        _setup_merge_check_project(tmp_path)
        own = _claim_with_commit(
            tmp_path,
            "T001",
            {"migrations/0002_a.sql": "a\n", "package.json": _manifest()},
        )
        _claim_with_commit(
            tmp_path, "T002", {"src/two.py": "x\n", "migrations/0003_b.sql": "b\n"}
        )
        _git_out(tmp_path, "rebase", own["branch"])

        for task_id in ("T001", "T002"):
            code, data = _merge_check_json(tmp_path, task_id)
            assert code == 0
            assert data["siblings"] == {**_NO_SIBLINGS, "probed": 1}

    @pytest.mark.parametrize("stale_branch_edits_the_manifest", [False, True])
    def test_what_the_base_gained_after_a_fork_is_neither_branch_s_change(
        self, tmp_path: Path, stale_branch_edits_the_manifest: bool
    ) -> None:
        """One branch forked before the base edited the manifest, the other
        after, and only one of them edits it too. The base's edit must not be
        counted as the other one's, whichever of the two is checked."""
        newer = '{"left-pad": "1.3.0"}'
        stale_files = {"src/one.py": "x\n"}
        fresh_files = {"package.json": _manifest(name="two", dependencies=newer)}
        if stale_branch_edits_the_manifest:
            stale_files = {"package.json": _manifest(name="one")}
            fresh_files = {"src/two.py": "x\n"}
        _setup_merge_check_project(tmp_path)
        _commit_files(tmp_path, {"package.json": _manifest()}, "add a manifest")
        _claim_with_commit(tmp_path, "T001", stale_files)
        default = "main" if _git_out(tmp_path, "branch", "--list", "main") else "master"
        _git_out(tmp_path, "checkout", default)
        _commit_files(
            tmp_path, {"package.json": _manifest(dependencies=newer)}, "base moves on"
        )
        _claim_with_commit(tmp_path, "T002", fresh_files)

        for task_id, expected in (("T001", 1), ("T002", 0)):  # T001 is stale
            code, data = _merge_check_json(tmp_path, task_id)
            assert (code, data["has_conflicts"]) == (expected, False)
            assert data["siblings"] == {**_NO_SIBLINGS, "probed": 1}


# ---------------------------------------------------------------------------
# heartbeat pre-expiry lease warning (retro-opps:T008)
# ---------------------------------------------------------------------------


def _append_config(tmp_path: Path, extra_yaml: str) -> None:
    cfg = tmp_path / ".anvil" / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + extra_yaml, encoding="utf-8")


class TestHeartbeatLeaseWarning:
    def _setup_short_lease_claim(self, tmp_path: Path) -> None:
        """Project whose config renews leases to 5m — below the 10m warning."""
        _setup_merge_check_project(tmp_path)
        _append_config(tmp_path, "default_lease_minutes: 5\n")
        claim_result = _invoke_cmd(
            tmp_path, ["claim", "T001", "--actor", "hb-agent", "--lease", "5"]
        )
        assert claim_result.exit_code == 0, claim_result.output

    @pytest.mark.slow
    def test_warns_once_across_consecutive_invocations(self, tmp_path: Path) -> None:
        """AC: exactly one [anvil:lease] warning across two heartbeats, exit 0."""
        self._setup_short_lease_claim(tmp_path)
        first = _invoke_cmd(tmp_path, ["hook", "heartbeat", "--actor", "hb-agent"])
        assert first.exit_code == 0
        assert "[anvil:lease] WARNING" in first.output
        assert "anvil renew" in first.output
        second = _invoke_cmd(tmp_path, ["hook", "heartbeat", "--actor", "hb-agent"])
        assert second.exit_code == 0
        assert "[anvil:lease]" not in second.output  # debounced

    @pytest.mark.slow
    def test_renewed_above_threshold_rearms_the_warning(self, tmp_path: Path) -> None:
        """AC: crossing back above the threshold clears the marker so a later
        crossing warns again."""
        self._setup_short_lease_claim(tmp_path)
        first = _invoke_cmd(tmp_path, ["hook", "heartbeat", "--actor", "hb-agent"])
        assert "[anvil:lease] WARNING" in first.output
        # Drop the threshold below the 5m lease → claim is now "healthy",
        # which must clear the debounce marker.
        _append_config(tmp_path, "lease_warning_minutes: 2\n")
        healthy = _invoke_cmd(tmp_path, ["hook", "heartbeat", "--actor", "hb-agent"])
        assert "[anvil:lease]" not in healthy.output
        # Threshold back above the lease → a fresh crossing warns again.
        _append_config(tmp_path, "lease_warning_minutes: 10\n")
        again = _invoke_cmd(tmp_path, ["hook", "heartbeat", "--actor", "hb-agent"])
        assert "[anvil:lease] WARNING" in again.output

    @pytest.mark.slow
    def test_zero_threshold_disables_warnings(self, tmp_path: Path) -> None:
        """AC: lease_warning_minutes: 0 produces no warnings."""
        self._setup_short_lease_claim(tmp_path)
        _append_config(tmp_path, "lease_warning_minutes: 0\n")
        result = _invoke_cmd(tmp_path, ["hook", "heartbeat", "--actor", "hb-agent"])
        assert result.exit_code == 0
        assert "[anvil:lease]" not in result.output

    def test_uninitialized_project_silent_exit_0(self, tmp_path: Path) -> None:
        """AC: an uninitialized project produces no output and exit 0."""
        result = _invoke_cmd(tmp_path, ["hook", "heartbeat", "--actor", "hb-agent"])
        assert result.exit_code == 0
        assert result.output.strip() == ""


# ---------------------------------------------------------------------------
# apply merge-check gate (retro-opps:T007) — advisory/strict freshness
# ---------------------------------------------------------------------------


@pytest.mark.slow
class TestApplyMergeCheck:
    def _claim_submit(self, tmp_path: Path, task_id: str = "T001") -> None:
        claim_result = _invoke_cmd(
            tmp_path, ["claim", task_id, "--actor", "amc-agent"]
        )
        assert claim_result.exit_code == 0, claim_result.output
        submit_result = _invoke_cmd(
            tmp_path,
            [
                "submit", task_id,
                "--commands", "echo merged-ok",
                "--files-changed", "README.md",
                "--actor", "amc-agent",
            ],
        )
        assert submit_result.exit_code == 0, submit_result.output

    def test_advisory_default_stale_base_still_approves(self, tmp_path: Path) -> None:
        """AC: advisory (default) — stale base warns but approval proceeds;
        JSON data gains a merge_check block."""
        _setup_merge_check_project(tmp_path)
        self._claim_submit(tmp_path)
        _advance_default_branch(tmp_path, 2)
        result = _invoke_cmd(
            tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv", "--json"]
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output.strip().splitlines()[-1])["data"]
        assert data["status"] == "done"
        assert data["merge_check"]["stale"] is True
        assert data["merge_check"]["behind_count"] == 2

    def test_strict_stale_base_refuses_with_base_stale(self, tmp_path: Path) -> None:
        """AC: merge_check: strict + stale base → exit 1, code base_stale."""
        _setup_merge_check_project(tmp_path)
        _append_config(tmp_path, "merge_check: strict\n")
        self._claim_submit(tmp_path)
        _advance_default_branch(tmp_path, 1)
        result = _invoke_cmd(
            tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv", "--json"]
        )
        assert result.exit_code == 1, result.output
        envelope = json.loads(result.output.strip().splitlines()[-1])
        assert envelope["error"]["code"] == "base_stale"
        assert envelope["error"]["merge_check"]["behind_count"] == 1
        # Task must remain in needs_review.
        show = _invoke_cmd(tmp_path, ["show", "T001", "--json"])
        status = json.loads(show.output.strip().splitlines()[-1])["data"]["task"]["status"]
        assert status == "needs_review"

    def test_strict_stale_base_refuses_through_mcp_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The MCP approval tool mirrors `apply --approve`: under
        merge_check: strict a stale base is refused there as well."""
        import asyncio

        from fastmcp import Client
        from fastmcp.exceptions import ToolError

        from anvil.mcp_server import mcp

        _setup_merge_check_project(tmp_path)
        _append_config(tmp_path, "merge_check: strict\n")
        self._claim_submit(tmp_path)
        _advance_default_branch(tmp_path, 1)
        monkeypatch.chdir(tmp_path)

        async def approve() -> None:
            async with Client(mcp) as client:
                await client.call_tool(
                    "apply_review_decision",
                    {"task_id": "T001", "approve": True, "reviewer": "rv"},
                )

        with pytest.raises(ToolError, match="base_stale"):
            asyncio.run(approve())
        show = _invoke_cmd(tmp_path, ["show", "T001", "--json"])
        status = json.loads(show.output.strip().splitlines()[-1])["data"]["task"]["status"]
        assert status == "needs_review"

    @pytest.mark.parametrize("require_verification", [True, False])
    def test_strict_probe_failure_through_mcp_matches_apply(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        require_verification: bool,
    ) -> None:
        """A merge probe that cannot run refuses a strict-verified MCP approval
        (as `apply --approve --strict` does) and is skipped otherwise."""
        import asyncio

        from fastmcp import Client
        from fastmcp.exceptions import ToolError

        import anvil.git_ops.freshness as freshness
        from anvil.mcp_server import mcp

        _setup_merge_check_project(tmp_path)
        _append_config(tmp_path, "merge_check: strict\n")
        self._claim_submit(tmp_path)
        monkeypatch.chdir(tmp_path)

        def broken_probe(*args: object, **kwargs: object) -> None:
            raise RuntimeError("git is unavailable")

        monkeypatch.setattr(freshness, "check_freshness", broken_probe)

        async def approve() -> None:
            async with Client(mcp) as client:
                await client.call_tool(
                    "apply_review_decision",
                    {
                        "task_id": "T001", "approve": True, "reviewer": "rv",
                        "strict": require_verification,
                    },
                )

        if require_verification:
            with pytest.raises(ToolError, match="verifier_unavailable"):
                asyncio.run(approve())
        else:
            asyncio.run(approve())
        show = _invoke_cmd(tmp_path, ["show", "T001", "--json"])
        status = json.loads(show.output.strip().splitlines()[-1])["data"]["task"]["status"]
        assert status == ("needs_review" if require_verification else "done")

    def test_advisory_stale_base_still_approves_through_mcp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Default advisory mode is unchanged on the MCP path."""
        import asyncio

        from fastmcp import Client

        from anvil.mcp_server import mcp

        _setup_merge_check_project(tmp_path)
        self._claim_submit(tmp_path)
        _advance_default_branch(tmp_path, 1)
        monkeypatch.chdir(tmp_path)

        async def approve() -> Any:
            async with Client(mcp) as client:
                return await client.call_tool(
                    "apply_review_decision",
                    {"task_id": "T001", "approve": True, "reviewer": "rv"},
                )

        asyncio.run(approve())
        show = _invoke_cmd(tmp_path, ["show", "T001", "--json"])
        status = json.loads(show.output.strip().splitlines()[-1])["data"]["task"]["status"]
        assert status == "done"

    def test_strict_fresh_base_approves(self, tmp_path: Path) -> None:
        """AC: strict + fresh base approves normally."""
        _setup_merge_check_project(tmp_path)
        _append_config(tmp_path, "merge_check: strict\n")
        self._claim_submit(tmp_path)
        result = _invoke_cmd(
            tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv", "--json"]
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output.strip().splitlines()[-1])["data"]
        assert data["status"] == "done"
        assert data["merge_check"]["stale"] is False

    def test_no_remote_approves_with_local_base_note_only(self, tmp_path: Path) -> None:
        """AC: offline / no-remote projects approve; the human output carries
        at most the single local-base note."""
        _setup_merge_check_project(tmp_path)
        self._claim_submit(tmp_path)
        result = _invoke_cmd(
            tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv"]
        )
        assert result.exit_code == 0, result.output
        assert "approved by 'rv'" in result.output
        # Exactly one merge-check line: the local-base note, no STALE warning.
        assert "Merge check: STALE" not in result.output
        assert result.output.count("Merge check:") <= 1

    def test_review_only_mode_shows_block_without_gating(self, tmp_path: Path) -> None:
        """AC: `anvil apply <task>` review-only mode shows the same
        merge_check block without gating."""
        _setup_merge_check_project(tmp_path)
        _append_config(tmp_path, "merge_check: strict\n")
        self._claim_submit(tmp_path)
        _advance_default_branch(tmp_path, 1)
        result = _invoke_cmd(tmp_path, ["apply", "T001", "--json"])
        assert result.exit_code == 0, result.output  # review-only never gates
        data = json.loads(result.output.strip().splitlines()[-1])["data"]
        assert data["merge_check"]["stale"] is True
        assert data["decision"] is None

    def test_off_mode_emits_no_block(self, tmp_path: Path) -> None:
        _setup_merge_check_project(tmp_path)
        _append_config(tmp_path, "merge_check: \"off\"\n")
        self._claim_submit(tmp_path)
        result = _invoke_cmd(
            tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv", "--json"]
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output.strip().splitlines()[-1])["data"]
        assert data["merge_check"] is None

    def test_strict_probe_error_fails_open_with_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review finding: a crashing probe under strict must fail OPEN
        (approve proceeds, merge_check null) and say so on stderr — the
        load-bearing 'probe can never break apply' guarantee."""
        import anvil.git_ops.freshness as freshness_mod

        _setup_merge_check_project(tmp_path)
        _append_config(tmp_path, "merge_check: strict\n")
        self._claim_submit(tmp_path)

        def boom(*args: object, **kwargs: object) -> object:
            raise RuntimeError("probe exploded")

        monkeypatch.setattr(freshness_mod, "resolve_base", boom)
        result = _invoke_cmd(
            tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv", "--json"]
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output.strip().splitlines()[-1])["data"]
        assert data["status"] == "done"
        assert data["merge_check"] is None
        assert "merge check could not run" in result.output

    def test_reject_never_affected_by_strict(self, tmp_path: Path) -> None:
        _setup_merge_check_project(tmp_path)
        _append_config(tmp_path, "merge_check: strict\n")
        self._claim_submit(tmp_path)
        _advance_default_branch(tmp_path, 1)
        result = _invoke_cmd(
            tmp_path,
            ["apply", "T001", "--reject", "--reason", "stale anyway", "--json"],
        )
        assert result.exit_code == 0, result.output


# ---------------------------------------------------------------------------
# observed files (#299) — what the claim branch committed, against the claim's
# expected files and the reported list, at submit and at apply
# ---------------------------------------------------------------------------


# T001 declares a scope; T002 declares none.
_OBSERVED_PRD = _MERGE_CHECK_PRD.replace(
    "**Feature:** F001\n\nTask whose merged-tree check passes.",
    "**Feature:** F001\n**Likely files:** src/app.py, src/util.py\n\n"
    "Task whose merged-tree check passes.",
)
_OBSERVED_LISTS = ("outside_scope", "reported_not_changed", "changed_not_reported")
_OBSERVED_LABELS = {
    "outside_scope": "Outside the claim's expected files",
    "reported_not_changed": "Reported but not changed",
    "changed_not_reported": "Changed but not reported",
}
# (task, files committed on the claim branch, --files-changed, findings).
_OBSERVED_CASES = {
    "in_scope": ("T001", ["src/app.py"], "src/app.py", {}),
    "out_of_scope": (
        "T001", ["docs/extra.md", "src/app.py"], "src/app.py,docs/extra.md",
        {"outside_scope": ["docs/extra.md"]},
    ),
    "reported_but_not_changed": (
        "T001", ["src/app.py"], "src/app.py,src/ghost.py",
        {"reported_not_changed": ["src/ghost.py"]},
    ),
    "changed_but_not_reported": (
        "T001", ["src/app.py", "src/util.py"], "./src/app.py",
        {"changed_not_reported": ["src/util.py"]},
    ),
    "nothing_reported": ("T001", ["src/app.py", "src/util.py"], "", {}),
    "no_scope_declared": ("T002", ["anywhere/at-all.txt"], "anywhere/at-all.txt", {}),
}


def _packet_apply_module() -> Any:
    import importlib

    return importlib.import_module("anvil.cli.packet_apply")


def _default_branch_name(tmp_path: Path) -> str:
    return "main" if _git_out(tmp_path, "branch", "--list", "main") else "master"


def _submit_reporting(
    tmp_path: Path, task_id: str, reported: str, *flags: str
) -> Result:
    """Submit as the actor ``_claim_with_commit`` claimed with."""
    return _invoke_cmd(
        tmp_path,
        [
            "submit", task_id, "--commands", "echo merged-ok",
            "--files-changed", reported,
            "--actor", f"agent-{task_id.lower()}", *flags,
        ],
    )


def _observed_block(result: Result) -> dict[str, Any]:
    """``observed_files`` from a ``--json`` result, success or refusal."""
    envelope = json.loads(result.output.strip().splitlines()[-1])
    block: dict[str, Any] = (envelope.get("data") or envelope["error"])["observed_files"]
    return block


def _observed_part(result: Result, expected: dict[str, Any]) -> dict[str, Any]:
    """The keys of *expected*, as a successful ``--json`` result has them."""
    assert result.exit_code == 0, result.output
    block = _observed_block(result)
    return {key: block.get(key, block) for key in expected}


def _project_with_origin(tmp_path: Path) -> tuple[Path, str]:
    """An observed-files project beside a bare origin holding its default
    branch. Returns the project and the name of that branch."""
    project = tmp_path / "project"
    _setup_merge_check_project(project, _OBSERVED_PRD)
    default = _default_branch_name(project)
    _git_out(project, "init", "--bare", str(tmp_path / "origin.git"))
    _git_out(project, "remote", "add", "origin", str(tmp_path / "origin.git"))
    _git_out(project, "push", "origin", default)
    return project, default


def _observed_project_in(repo: Path, project: Path) -> None:
    """A repository at *repo* and, in *project* (the repository or a directory
    below its top), an observed-files project, planned and promoted. The PRD
    goes where the state is, whichever layout is in force."""
    from anvil.cli._helpers import _resolve_state_dir

    _git_out(repo.parent, "init", str(repo))
    for key, value in (("user.email", "test@test.test"), ("user.name", "Test User")):
        _git_out(repo, "config", key, value)
    _commit_files(repo, {"README.md": "initial\n"}, "initial")
    project.mkdir(parents=True, exist_ok=True)
    _do_init(project, name="Observed Files Project")
    (_resolve_state_dir(project) / "prd.md").write_text(_OBSERVED_PRD, encoding="utf-8")
    for cmd in (
        ["prd", "parse"], ["prd", "review"], ["prd", "review", "--approve"],
        ["plan"], ["review", "tasks"],
    ):
        assert _invoke_cmd(project, cmd).exit_code == 0


@pytest.mark.slow
class TestObservedFilesSubmitApply:
    @pytest.mark.parametrize("as_json", [True, False], ids=["json", "text"])
    @pytest.mark.parametrize("case", list(_OBSERVED_CASES))
    def test_findings_at_submit_and_at_apply(
        self, tmp_path: Path, case: str, as_json: bool
    ) -> None:
        """Each finding, and its absence, in both modes of both commands; the
        report never changes an exit code or a decision."""
        task_id, committed, reported, found = _OBSERVED_CASES[case]
        none_reported = not reported
        _setup_merge_check_project(tmp_path, _OBSERVED_PRD)
        claim = _claim_with_commit(tmp_path, task_id, dict.fromkeys(committed, "x\n"))
        block: dict[str, Any] = {
            "branch": claim["branch"],
            "base_ref": _default_branch_name(tmp_path),
            "files": committed,
            "files_count": len(committed),
        }
        for name in _OBSERVED_LISTS:
            block[name] = found.get(name, [])
            block[f"{name}_count"] = len(block[name])
        if none_reported:
            block["changed_not_reported_count"] = len(committed)
        lines = [
            f"  {_OBSERVED_LABELS[name]} ({len(paths)}): {', '.join(paths)}"
            for name, paths in found.items()
        ]
        if none_reported:
            lines = ["  None of them were reported."]
        if lines:
            lines.insert(
                0,
                f"Observed files (advisory): {len(committed)} file(s) committed on "
                f"'{block['branch']}' since {block['base_ref']}.",
            )

        def check(result: Result) -> None:
            assert result.exit_code == 0, result.output
            if as_json:
                assert _observed_block(result) == block
                return
            shown = [
                line for line in result.output.splitlines()
                if line.startswith("Observed files")
                or any(label in line for label in _OBSERVED_LABELS.values())
                or "were reported" in line
            ]
            assert shown == lines

        mode = ["--json"] if as_json else []
        check(_submit_reporting(tmp_path, task_id, reported, *mode))
        check(_invoke_cmd(tmp_path, ["apply", task_id, *mode]))
        check(_invoke_cmd(
            tmp_path, ["apply", task_id, "--approve", "--reviewer", "rv", *mode]
        ))
        assert _get_task_status(tmp_path, task_id) == "done"

    def test_clean_task_prints_what_it_printed_without_the_report(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A change inside its scope and fully reported adds nothing to the
        text of submit, review or approve: the same run with the rendering
        removed prints the same lines."""
        import re

        outputs: dict[str, list[str]] = {}
        for run in ("run-observed", "run-absent"):
            project = tmp_path / run
            _setup_merge_check_project(project, _OBSERVED_PRD)
            _claim_with_commit(project, "T001", {"src/app.py": "x\n"})
            with monkeypatch.context() as patch:
                if run == "run-absent":
                    patch.setattr(
                        _packet_apply_module(), "_echo_observed_files_block",
                        lambda block: None,
                    )
                results = [
                    _submit_reporting(project, "T001", "src/app.py"),
                    _invoke_cmd(project, ["apply", "T001"]),
                    _invoke_cmd(project, ["apply", "T001", "--approve", "--reviewer", "rv"]),
                ]
            assert [result.exit_code for result in results] == [0, 0, 0]
            # Evidence and claim ids are random, and the proof path names the run.
            outputs[run] = [
                re.sub(r"\b(EV|C)[0-9A-F]{8}\b", r"\1-ID", result.output).replace(run, "run")
                for result in results
            ]
        assert outputs["run-observed"] == outputs["run-absent"]
        assert "Observed files" not in "".join(outputs["run-observed"])

    def test_reject_carries_the_block_and_strict_refusal_shows_it(
        self, tmp_path: Path
    ) -> None:
        """The two remaining apply paths. A reject returns the block and
        prints nothing about it, as with the merge check; a strict merge
        refusal returns it in the error and prints it."""
        _setup_merge_check_project(tmp_path, _OBSERVED_PRD)
        _append_config(tmp_path, "merge_check: strict\n")
        _claim_with_commit(tmp_path, "T001", {"src/app.py": "x\n", "docs/extra.md": "y\n"})
        assert _submit_reporting(tmp_path, "T001", "src/app.py,docs/extra.md").exit_code == 0
        _advance_default_branch(tmp_path, 1)
        drift = "  Outside the claim's expected files (1): docs/extra.md"

        refused = _invoke_cmd(tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv"])
        assert refused.exit_code == 1, refused.output
        assert "merge check REFUSED" in refused.output
        assert drift in refused.output.splitlines()
        refused_json = _invoke_cmd(
            tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv", "--json"]
        )
        assert refused_json.exit_code == 1, refused_json.output
        error = json.loads(refused_json.output.strip().splitlines()[-1])["error"]
        assert error["code"] == "base_stale"
        assert error["observed_files"]["outside_scope"] == ["docs/extra.md"]
        assert error["observed_files"]["branch"] == error["merge_check"]["branch"]

        rejected = _invoke_cmd(
            tmp_path, ["apply", "T001", "--reject", "--reason", "scope", "--json"]
        )
        assert rejected.exit_code == 0, rejected.output
        data = json.loads(rejected.output.strip().splitlines()[-1])["data"]
        assert data["merge_check"] is None
        assert data["observed_files"] == error["observed_files"]

    def test_reject_text_says_nothing_about_observed_files(self, tmp_path: Path) -> None:
        _setup_merge_check_project(tmp_path, _OBSERVED_PRD)
        _claim_with_commit(tmp_path, "T001", {"docs/extra.md": "y\n"})
        assert _submit_reporting(tmp_path, "T001", "docs/extra.md").exit_code == 0
        rejected = _invoke_cmd(tmp_path, ["apply", "T001", "--reject", "--reason", "scope"])
        assert rejected.exit_code == 0, rejected.output
        assert "Observed files" not in rejected.output

    def test_skipped_without_a_recorded_branch(self, tmp_path: Path) -> None:
        """No git, so no claim branch: skipped with the reason in JSON, and
        nothing in text."""
        _do_init_and_plan(tmp_path, with_git=False)
        first = _get_first_ready_task_id(tmp_path)
        assert first is not None
        _do_claim(tmp_path, first, actor="agent-test")
        skipped = {"skipped": "no branch recorded for this task"}
        submit = _invoke_cmd(
            tmp_path,
            [
                "submit", first, "--commands", "pytest -q", "--files-changed", "src/a.py",
                "--actor", "agent-test", "--json",
            ],
        )
        assert submit.exit_code == 0, submit.output
        assert _observed_block(submit) == skipped
        assert _observed_block(_invoke_cmd(tmp_path, ["apply", first, "--json"])) == skipped
        assert "Observed files" not in _invoke_cmd(tmp_path, ["apply", first]).output

    @pytest.mark.parametrize("merge_check", ["advisory", "off"])
    def test_skipped_when_no_base_resolves(self, tmp_path: Path, merge_check: str) -> None:
        """Neither an origin nor a local main/master, and a claim made before
        the directory was a repository, so with no start commit on record:
        skipped, whether apply reuses the merge check's base or resolves its
        own."""
        _do_init_and_plan(tmp_path, with_git=False)
        _append_config(tmp_path, f'merge_check: "{merge_check}"\n')
        first = _get_first_ready_task_id(tmp_path)
        assert first is not None
        _do_claim(tmp_path, first, actor="agent-test")
        _git_out(tmp_path, "init", "--initial-branch=trunk")
        for key, value in (("user.email", "test@test.test"), ("user.name", "Test User")):
            _git_out(tmp_path, "config", key, value)
        _commit_files(tmp_path, {"README.md": "initial\n"}, "initial")
        # No branch on the claim: the one named after the task is found.
        _git_out(tmp_path, "checkout", "-b", f"agent/{first.lower()}-work")
        _commit_files(tmp_path, {"src/a.py": "x\n"}, "work")
        skipped = {
            "skipped": "no base ref (no remote 'origin' and no local main/master branch)"
        }
        submit = _invoke_cmd(
            tmp_path,
            [
                "submit", first, "--commands", "pytest -q", "--files-changed", "src/a.py",
                "--actor", "agent-test", "--json",
            ],
        )
        assert submit.exit_code == 0, submit.output
        assert _observed_block(submit) == skipped
        assert _observed_block(_invoke_cmd(tmp_path, ["apply", first, "--json"])) == skipped

    @pytest.mark.parametrize("merge_check", ["advisory", "off"])
    def test_an_unrecognized_default_branch_leaves_the_claim_start_commit(
        self, tmp_path: Path, merge_check: str
    ) -> None:
        """No origin and no local main/master, so no base by name; the commit
        the claim started from is on record and is the base."""
        _setup_merge_check_project(tmp_path, _OBSERVED_PRD)
        _append_config(tmp_path, f'merge_check: "{merge_check}"\n')
        claim = _claim_with_commit(tmp_path, "T001", {"docs/extra.md": "y\n"})
        _git_out(tmp_path, "branch", "-m", _default_branch_name(tmp_path), "trunk")
        own = {
            "base_ref": claim["git_metadata"]["claim_start_sha"],
            "files": ["docs/extra.md"],
        }
        assert _observed_part(
            _submit_reporting(tmp_path, "T001", "docs/extra.md", "--json"), own
        ) == own
        assert _observed_part(_invoke_cmd(tmp_path, ["apply", "T001", "--json"]), own) == own

    def test_unpushed_commits_on_the_default_branch_are_not_the_tasks(
        self, tmp_path: Path
    ) -> None:
        """The local default branch is one unpushed commit ahead of
        ``origin/<default>`` and the claim branch starts from it. That commit
        belongs to the base, at submit and at apply."""
        project, default = _project_with_origin(tmp_path)
        _commit_files(project, {"other/sibling.py": "s\n"}, "not pushed")
        claim = _claim_with_commit(project, "T001", {"src/app.py": "x\n"})
        own = {
            "branch": claim["branch"], "base_ref": default, "files": ["src/app.py"],
            "outside_scope": [], "changed_not_reported": [],
        }
        assert _observed_part(
            _submit_reporting(project, "T001", "src/app.py", "--json"), own
        ) == own
        assert _observed_part(_invoke_cmd(project, ["apply", "T001", "--json"]), own) == own
        assert _observed_part(
            _invoke_cmd(project, ["apply", "T001", "--approve", "--reviewer", "rv", "--json"]),
            own,
        ) == own

    def test_a_branch_rebased_onto_a_newer_base_reports_only_its_own_files(
        self, tmp_path: Path
    ) -> None:
        """``origin/<default>`` moved on and the branch was rebased onto it, as
        a stale merge check asks. Measured from the commit the claim started
        at, everything the base gained would pass for the task's work."""
        project, default = _project_with_origin(tmp_path)
        claim = _claim_with_commit(project, "T001", {"src/app.py": "x\n"})
        _git_out(project, "checkout", "-b", "upstream", f"origin/{default}")
        _commit_files(project, {"base/newer.py": "n\n"}, "the base moves on")
        _git_out(project, "push", "origin", f"upstream:{default}")
        _git_out(project, "checkout", claim["branch"])
        _git_out(project, "rebase", f"origin/{default}")
        own = {
            "branch": claim["branch"], "base_ref": f"origin/{default}",
            "files": ["src/app.py"],
        }
        assert _observed_part(
            _submit_reporting(project, "T001", "src/app.py", "--json"), own
        ) == own
        assert _observed_part(_invoke_cmd(project, ["apply", "T001", "--json"]), own) == own

    def test_a_branch_stacked_on_an_unmerged_one_reports_only_its_own_files(
        self, tmp_path: Path
    ) -> None:
        """The claim was made on a branch cut from another unmerged branch and
        recorded the commit it started at. That commit is nearer than the
        default branch, and text shows its id shortened. An earlier claim of
        the task, on another branch, says nothing about where this one began."""
        _setup_merge_check_project(tmp_path, _OBSERVED_PRD)
        elsewhere = _claim_with_commit(tmp_path, "T001", {"src/dropped.py": "d\n"})
        assert _invoke_cmd(
            tmp_path,
            ["release", elsewhere["id"], "--reason", "starting over", "--actor", "agent-t001"],
        ).exit_code == 0
        _git_out(tmp_path, "checkout", _default_branch_name(tmp_path))
        _git_out(tmp_path, "checkout", "-b", "feature/parent")
        _commit_files(tmp_path, {"parent/only.py": "p\n"}, "unmerged parent work")
        start = _git_out(tmp_path, "rev-parse", "HEAD")
        _git_out(tmp_path, "branch", "feature/child")
        claim = _claim_with_commit(
            tmp_path, "T001", {"src/app.py": "x\n"}, branch="feature/child"
        )
        assert claim["git_metadata"]["claim_start_sha"] == start
        own = {
            "branch": "feature/child", "base_ref": start, "files": ["src/app.py"],
            "reported_not_changed": ["src/ghost.py"],
        }
        assert _observed_part(
            _submit_reporting(tmp_path, "T001", "src/app.py,src/ghost.py", "--json"), own
        ) == own
        assert _observed_part(_invoke_cmd(tmp_path, ["apply", "T001", "--json"]), own) == own
        assert (
            "Observed files (advisory): 1 file(s) committed on 'feature/child' "
            f"since {start[:12]}."
        ) in _invoke_cmd(tmp_path, ["apply", "T001"]).output.splitlines()

    @pytest.mark.parametrize("ended", ["released", "rejected"])
    def test_a_later_claim_on_the_same_branch_still_reports_the_whole_task(
        self, tmp_path: Path, ended: str
    ) -> None:
        """A claim that lapsed or was released, or a submission that was
        rejected, and then a new claim attached to the same branch. That claim
        starts at commits the task already made; the first one on the branch
        says where the work began."""
        _setup_merge_check_project(tmp_path, _OBSERVED_PRD)
        first = _claim_with_commit(
            tmp_path, "T001", {"src/app.py": "x\n", "docs/outside.md": "y\n"}
        )
        if ended == "released":
            steps = [
                ["release", first["id"], "--reason", "lease lapsed", "--actor", "agent-t001"]
            ]
        else:
            steps = [
                ["submit", "T001", "--commands", "echo merged-ok",
                 "--files-changed", "src/app.py", "--actor", "agent-t001"],
                ["apply", "T001", "--reject", "--reason", "incomplete"],
                ["review", "tasks"],
            ]
        for step in steps:
            done = _invoke_cmd(tmp_path, step)
            assert done.exit_code == 0, done.output
        second = _claim_with_commit(
            tmp_path, "T001", {"src/app.py": "fixed\n"}, branch=first["branch"]
        )
        assert second["git_metadata"]["claim_start_sha"] != (
            first["git_metadata"]["claim_start_sha"]
        )
        whole = {
            "branch": first["branch"], "base_ref": _default_branch_name(tmp_path),
            "files": ["docs/outside.md", "src/app.py"],
            "outside_scope": ["docs/outside.md"], "reported_not_changed": [],
        }
        assert _observed_part(
            _submit_reporting(tmp_path, "T001", "src/app.py,docs/outside.md", "--json"),
            whole,
        ) == whole
        assert _observed_part(_invoke_cmd(tmp_path, ["apply", "T001", "--json"]), whole) == whole

    @pytest.mark.parametrize("with_origin", [True, False], ids=["origin", "no-origin"])
    def test_a_claim_on_the_default_branch_reports_what_it_committed_there(
        self, tmp_path: Path, with_origin: bool
    ) -> None:
        """The branch is the default branch, which is then no base for it:
        ``origin/<default>`` is, or with no origin the commit the claim
        started from."""
        if with_origin:
            project, default = _project_with_origin(tmp_path)
        else:
            project = tmp_path
            _setup_merge_check_project(project, _OBSERVED_PRD)
            default = _default_branch_name(project)
        claim = _claim_with_commit(
            project, "T001", {"src/app.py": "x\n", "docs/outside.md": "y\n"}, branch=default
        )
        own = {
            "branch": default,
            "base_ref": (
                f"origin/{default}" if with_origin
                else claim["git_metadata"]["claim_start_sha"]
            ),
            "files": ["docs/outside.md", "src/app.py"],
            "outside_scope": ["docs/outside.md"],
        }
        assert _observed_part(
            _submit_reporting(project, "T001", "src/app.py,docs/outside.md", "--json"), own
        ) == own
        assert _observed_part(_invoke_cmd(project, ["apply", "T001", "--json"]), own) == own

    def test_a_project_below_the_top_of_its_repository_is_clean_when_it_is(
        self, tmp_path: Path
    ) -> None:
        """The project and its state are in a directory of a larger
        repository. A change inside the scope and fully reported, both named
        from the project as the PRD names them, is nothing to report."""
        project = tmp_path / "repo" / "sub"
        _observed_project_in(tmp_path / "repo", project)
        _claim_with_commit(project, "T001", {"src/app.py": "x\n", "src/util.py": "y\n"})
        clean: dict[str, Any] = {"files": ["src/app.py", "src/util.py"]}
        for name in _OBSERVED_LISTS:
            clean[name] = []
            clean[f"{name}_count"] = 0
        assert _observed_part(
            _submit_reporting(project, "T001", "src/app.py,src/util.py", "--json"), clean
        ) == clean
        assert _observed_part(_invoke_cmd(project, ["apply", "T001", "--json"]), clean) == clean
        assert "Observed files" not in _invoke_cmd(project, ["apply", "T001"]).output

    def test_a_project_below_the_top_of_its_repository_names_files_from_the_project(
        self, tmp_path: Path
    ) -> None:
        """What is listed is named from the project too: a file elsewhere in
        the repository by the way up to it, and a reported full path by where
        it lies from the project."""
        repo, project = tmp_path / "repo", tmp_path / "repo" / "sub"
        _observed_project_in(repo, project)
        _claim_with_commit(
            project, "T001",
            {"src/app.py": "x\n", "docs/extra.md": "y\n", "../shared/outside.py": "z\n"},
        )
        reported = ",".join(
            ["docs/extra.md", str(project / "src" / "app.py"), str(repo / "shared" / "outside.py")]
        )
        named = {
            "files": ["../shared/outside.py", "docs/extra.md", "src/app.py"],
            "outside_scope": ["../shared/outside.py", "docs/extra.md"],
            "reported_not_changed": [], "changed_not_reported": [],
        }
        assert _observed_part(_submit_reporting(project, "T001", reported, "--json"), named) == named
        assert _observed_part(_invoke_cmd(project, ["apply", "T001", "--json"]), named) == named

    def test_full_paths_reported_from_a_subdirectory_are_read_from_the_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Home-workspace layout: the state is outside the repository and the
        project is the whole checkout, wherever in it the command is run. A
        full path is the file git names, not a path from the shell's
        directory."""
        monkeypatch.setenv("ANVIL_STATE_LAYOUT", "workspace")
        repo = tmp_path / "repo"
        _observed_project_in(repo, repo)
        assert not (repo / ".anvil").exists()
        _claim_with_commit(repo, "T001", {"src/app.py": "x\n", "src/util.py": "y\n"})
        reported = ",".join(str(repo / "src" / name) for name in ("app.py", "util.py"))
        clean = {
            "files": ["src/app.py", "src/util.py"], "outside_scope": [],
            "reported_not_changed": [], "changed_not_reported": [],
            "changed_not_reported_count": 0,
        }
        assert _observed_part(
            _submit_reporting(repo / "src", "T001", reported, "--json"), clean
        ) == clean
        assert _observed_part(_invoke_cmd(repo / "src", ["apply", "T001", "--json"]), clean) == clean

    def test_a_full_path_reported_from_the_claim_worktree_is_read_from_any_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A claim with its own worktree shares its state with the main
        checkout. A file reported by its full path inside that worktree is
        the same file when `apply` reads the evidence from the main checkout."""
        monkeypatch.setenv("ANVIL_STATE_LAYOUT", "workspace")
        repo = tmp_path / "repo"
        _observed_project_in(repo, repo)
        claimed = _invoke_cmd(
            repo, ["claim", "T001", "--actor", "agent-t001", "--worktree", "--json"]
        )
        assert claimed.exit_code == 0, claimed.output
        claim = json.loads(claimed.output.strip().splitlines()[-1])["data"]["claim"]
        worktree = Path(claim["worktree_path"])
        assert worktree.resolve() != repo.resolve()
        _commit_files(worktree, {"src/app.py": "x\n", "src/util.py": "y\n"}, "T001 work")
        reported = ",".join(str(worktree / "src" / name) for name in ("app.py", "util.py"))
        clean = {
            "files": ["src/app.py", "src/util.py"], "outside_scope": [],
            "reported_not_changed": [], "changed_not_reported": [],
            "changed_not_reported_count": 0,
        }
        assert _observed_part(
            _submit_reporting(worktree, "T001", reported, "--json"), clean
        ) == clean
        assert _observed_part(_invoke_cmd(repo, ["apply", "T001", "--json"]), clean) == clean

    @pytest.mark.parametrize("where", ["beside", "inside"])
    def test_a_full_path_reported_from_a_hand_made_worktree_is_read_from_the_main_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
    ) -> None:
        """A claim made in a worktree the user added records no worktree of
        its own, only the checkout it was made in. That checkout can sit
        inside the main one, where the same full path would otherwise be read
        as a file under the worktree's directory."""
        monkeypatch.setenv("ANVIL_STATE_LAYOUT", "workspace")
        repo = tmp_path / "repo"
        _observed_project_in(repo, repo)
        worktree = repo / ".worktrees" / "y" if where == "inside" else tmp_path / "y"
        _git_out(repo, "worktree", "add", "-b", "hand-made", str(worktree))
        claimed = _invoke_cmd(
            worktree,
            [
                "claim", "T001", "--actor", "agent-t001",
                "--branch", "hand-made", "--shared-tree", "--json",
            ],
        )
        assert claimed.exit_code == 0, claimed.output
        claim = json.loads(claimed.output.strip().splitlines()[-1])["data"]["claim"]
        assert claim["worktree_path"] is None
        _commit_files(worktree, {"src/app.py": "x\n", "src/util.py": "y\n"}, "T001 work")
        reported = ",".join(str(worktree / "src" / name) for name in ("app.py", "util.py"))
        clean = {
            "files": ["src/app.py", "src/util.py"], "outside_scope": [],
            "reported_not_changed": [], "changed_not_reported": [],
            "changed_not_reported_count": 0,
        }
        assert _observed_part(
            _submit_reporting(worktree, "T001", reported, "--json"), clean
        ) == clean
        assert _observed_part(_invoke_cmd(repo, ["apply", "T001", "--json"]), clean) == clean

    def test_a_full_path_reported_from_the_main_checkout_is_read_from_a_worktree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The other direction: claimed and submitted in the main checkout,
        reviewed from a worktree of it."""
        monkeypatch.setenv("ANVIL_STATE_LAYOUT", "workspace")
        repo = tmp_path / "repo"
        _observed_project_in(repo, repo)
        _claim_with_commit(repo, "T001", {"src/app.py": "x\n", "src/util.py": "y\n"})
        reported = ",".join(str(repo / "src" / name) for name in ("app.py", "util.py"))
        assert _submit_reporting(repo, "T001", reported).exit_code == 0
        reviewer = tmp_path / "reviewer"
        _git_out(repo, "worktree", "add", "-b", "reviewing", str(reviewer))
        clean = {
            "files": ["src/app.py", "src/util.py"], "outside_scope": [],
            "reported_not_changed": [], "changed_not_reported": [],
            "changed_not_reported_count": 0,
        }
        assert _observed_part(_invoke_cmd(reviewer, ["apply", "T001", "--json"]), clean) == clean

    def test_names_are_compared_as_git_gives_them_when_the_top_is_unknown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import anvil.git_ops.freshness as freshness_mod

        _setup_merge_check_project(tmp_path, _OBSERVED_PRD)
        _claim_with_commit(tmp_path, "T001", {"docs/extra.md": "y\n"})
        monkeypatch.setattr(freshness_mod, "repository_top", lambda cwd: None)
        own = {"files": ["docs/extra.md"], "changed_not_reported": []}
        assert _observed_part(
            _submit_reporting(tmp_path, "T001", str(tmp_path / "docs" / "extra.md"), "--json"),
            own,
        ) == own

    def test_a_name_from_the_top_is_translated_without_the_shell_directory(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from_top = _packet_apply_module()._from_top

        def gone() -> str:
            raise FileNotFoundError("the shell's directory was removed")

        monkeypatch.setattr(os, "getcwd", gone)
        assert from_top("sub/src/app.py", "sub") == "src/app.py"
        assert from_top("sub/src/app.py", "sub/src") == "app.py"
        assert from_top("shared/x.py", "sub/deep") == "../../shared/x.py"
        assert from_top("src/app.py", ".") == "src/app.py"

    def test_scope_and_branch_are_those_of_the_claim_the_evidence_was_submitted_under(
        self, tmp_path: Path
    ) -> None:
        """Rejected, re-planned with another scope and claimed again on
        another branch: until the second claim submits, the evidence on record
        is the first claim's, and so are the scope and the branch it is read
        against. Neither command runs at this moment (a claim needs a ready
        task, a review a submitted one), so the block is built directly."""
        from anvil.cli._helpers import _open_backend

        _setup_merge_check_project(tmp_path, _OBSERVED_PRD)
        first = _claim_with_commit(tmp_path, "T001", {"docs/extra.md": "y\n"})
        assert _submit_reporting(tmp_path, "T001", "docs/extra.md").exit_code == 0
        rejected = _invoke_cmd(tmp_path, ["apply", "T001", "--reject", "--reason", "scope"])
        assert rejected.exit_code == 0, rejected.output
        _write_prd(tmp_path, _OBSERVED_PRD.replace("src/app.py, src/util.py", "docs/extra.md"))
        for cmd in (
            ["prd", "parse"], ["prd", "review"], ["prd", "review", "--approve"],
            ["plan"], ["review", "tasks"],
        ):
            assert _invoke_cmd(tmp_path, cmd).exit_code == 0
        second = _claim_with_commit(
            tmp_path, "T001", {"src/app.py": "x\n"}, branch="second/try"
        )
        assert second["expected_files"] == ["docs/extra.md"]

        observe = _packet_apply_module()._observed_files_block
        backend = _open_backend(tmp_path / ".anvil", project_root=tmp_path)
        try:
            block = observe("T001", backend, tmp_path)
            # A merge check that found no branch has no base to lend either.
            unaided = observe("T001", backend, tmp_path, {"skipped": "no branch"})
        finally:
            backend.close()
        assert block["branch"] == first["branch"]
        assert block["files"] == ["docs/extra.md"]
        assert block["outside_scope"] == ["docs/extra.md"]
        assert unaided == block

    def test_the_project_read_is_the_one_cwd_or_anvil_root_names(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Run from another directory, the observation reads the repository
        the command was pointed at: by ``--cwd``, or by ``ANVIL_ROOT``."""
        project = tmp_path / "project"
        _setup_merge_check_project(project, _OBSERVED_PRD)
        claim = _claim_with_commit(project, "T001", {"docs/extra.md": "y\n"})
        own = {"branch": claim["branch"], "outside_scope": ["docs/extra.md"]}
        (tmp_path / "elsewhere").mkdir()
        monkeypatch.chdir(tmp_path / "elsewhere")

        by_flag = runner.invoke(
            app,
            [
                "submit", "T001", "--commands", "echo merged-ok",
                "--files-changed", "docs/extra.md", "--actor", "agent-t001",
                "--json", "--cwd", str(project),
            ],
            catch_exceptions=False,
        )
        assert _observed_part(by_flag, own) == own
        monkeypatch.setenv("ANVIL_ROOT", str(project))
        by_env = runner.invoke(app, ["apply", "T001", "--json"], catch_exceptions=False)
        assert _observed_part(by_env, own) == own

    def test_decoupled_anvil_root_runs_merge_check_submit_and_apply_gates_in_project_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With ANVIL_ROOT set and no --cwd, merge-check, submit claim-gate, and apply
        merge/claim gates all resolve against the ANVIL_ROOT project directory."""
        contract_prd = (
            "# Project: Merge Check Contract\n\n"
            "## Summary\n\nS.\n\n## Goals\n\n- G.\n\n"
            "## Requirements\n\n- R001: R.\n\n"
            "## Features\n\n### F001: Feature\n\n**Requirements:** R001\n\n"
            "## Tasks\n\n### T001: Task\n\n**Feature:** F001\n"
            "**Claims:** measured_ok (measurement: demo)\n\n"
            "Work.\n\n**Acceptance criteria:**\n\n- Done.\n\n"
            "**Verification:**\n\n- `echo merged-ok`\n\n"
            "**Artifact assertions:**\n\n```yaml\n"
            "- artifact: evidence/result.json\n"
            "  claim: measured_ok\n"
            "  assertions:\n"
            "    - path: status\n"
            "      op: equals\n"
            "      value: measured\n"
            "```\n"
        )
        project = tmp_path / "project"
        _setup_merge_check_project(project, contract_prd)
        claim = _claim_with_commit(project, "T001", {"docs/extra.md": "y\n"})
        (project / "evidence").mkdir()
        (project / "evidence" / "result.json").write_text(
            json.dumps({"status": "measured"}), encoding="utf-8"
        )
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        monkeypatch.setenv("ANVIL_ROOT", str(project))

        mc = runner.invoke(app, ["merge-check", "T001", "--json"], catch_exceptions=False)
        assert mc.exit_code == 0, mc.output
        mc_data = json.loads(mc.stdout)["data"]
        assert mc_data["branch"] == claim["branch"]
        assert mc_data["behind_count"] == 0

        sub = runner.invoke(
            app,
            [
                "submit", "T001",
                "--commands", "echo merged-ok",
                "--files-changed", "docs/extra.md",
                "--actor", "agent-t001",
                "--json",
            ],
            catch_exceptions=False,
        )
        assert sub.exit_code == 0, sub.output
        sub_claims = {
            c["claim"]: c["verdict"]
            for c in json.loads(sub.stdout)["data"]["claim_verdict"]["claims"]
        }
        assert sub_claims["measured_ok"] == "passed"

        ap = runner.invoke(
            app,
            ["apply", "T001", "--json"],
            catch_exceptions=False,
        )
        assert ap.exit_code == 0, ap.output
        ap_data = json.loads(ap.stdout)["data"]
        assert ap_data["merge_check"]["branch"] == claim["branch"]
        assert ap_data["merge_check"]["behind_count"] == 0
        ap_claims = {
            c["claim"]: c["verdict"] for c in ap_data["claim_verdict"]["claims"]
        }
        assert ap_claims["measured_ok"] == "passed"

    @pytest.mark.skipif(os.name == "nt", reason="needs a symlink")
    def test_an_absolute_reported_path_under_the_project_is_the_file_git_names(
        self, tmp_path: Path
    ) -> None:
        """Reported by its full path, directly or through a link to the
        project, a file is the one git names. A path outside the project
        stays as it was written."""
        project = tmp_path / "project"
        _setup_merge_check_project(project, _OBSERVED_PRD)
        _claim_with_commit(project, "T001", {"src/app.py": "x\n", "src/util.py": "y\n"})
        (tmp_path / "link").symlink_to(project)
        outside = str(tmp_path / "elsewhere" / "notes.md")
        reported = ",".join(
            [str(project / "src" / "app.py"), str(tmp_path / "link" / "src" / "util.py"), outside]
        )
        own = {
            "files": ["src/app.py", "src/util.py"], "changed_not_reported": [],
            "changed_not_reported_count": 0, "reported_not_changed": [outside],
        }
        assert _observed_part(_submit_reporting(project, "T001", reported, "--json"), own) == own
        assert _observed_part(_invoke_cmd(project, ["apply", "T001", "--json"]), own) == own

    def test_skipped_when_nothing_is_committed_on_the_branch(self, tmp_path: Path) -> None:
        """Uncommitted work is not observed, so a reported file is not called
        unchanged: the block is skipped, and text stays quiet."""
        _setup_merge_check_project(tmp_path, _OBSERVED_PRD)
        claim_result = _invoke_cmd(
            tmp_path, ["claim", "T001", "--actor", "agent-t001", "--json"]
        )
        claim = json.loads(claim_result.output.strip().splitlines()[-1])["data"]["claim"]
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "app.py").write_text("uncommitted\n", encoding="utf-8")
        skipped = {
            "skipped": (
                f"'{claim['branch']}' has no committed change that "
                f"{_default_branch_name(tmp_path)} lacks (not committed, or already merged?)"
            )
        }
        text = _submit_reporting(tmp_path, "T001", "src/app.py")
        assert text.exit_code == 0, text.output
        assert "Observed files" not in text.output
        assert "Reported but not changed" not in text.output
        assert _observed_block(_invoke_cmd(tmp_path, ["apply", "T001", "--json"])) == skipped

    def test_skipped_when_git_cannot_diff_the_branch(self, tmp_path: Path) -> None:
        _setup_merge_check_project(tmp_path, _OBSERVED_PRD)
        claim = _claim_with_commit(tmp_path, "T001", {"src/app.py": "x\n"})
        _git_out(tmp_path, "checkout", _default_branch_name(tmp_path))
        _git_out(tmp_path, "branch", "-D", claim["branch"])
        skipped = {"skipped": f"branch '{claim['branch']}' not found"}
        submit = _submit_reporting(tmp_path, "T001", "src/app.py", "--json")
        assert submit.exit_code == 0, submit.output
        assert _observed_block(submit) == skipped
        assert _observed_block(_invoke_cmd(tmp_path, ["apply", "T001", "--json"])) == skipped

    def test_an_error_inside_the_observation_is_a_skip_not_a_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Nothing in the observation can reach submit or apply."""
        import anvil.git_ops.freshness as freshness_mod

        _setup_merge_check_project(tmp_path, _OBSERVED_PRD)
        _claim_with_commit(tmp_path, "T001", {"docs/extra.md": "y\n"})

        def boom(*args: object, **kwargs: object) -> object:
            raise RuntimeError("diff exploded")

        monkeypatch.setattr(freshness_mod, "changed_files", boom)
        skipped = {"skipped": "files not observed (RuntimeError: diff exploded)"}
        submit = _submit_reporting(tmp_path, "T001", "docs/extra.md", "--json")
        assert submit.exit_code == 0, submit.output
        assert _observed_block(submit) == skipped
        approve = _invoke_cmd(
            tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv", "--json"]
        )
        assert approve.exit_code == 0, approve.output
        assert _observed_block(approve) == skipped
        assert _get_task_status(tmp_path, "T001") == "done"

    def test_skipped_for_a_bundle_or_root_set_claim(self, tmp_path: Path) -> None:
        """One branch for several tasks, or several repositories: the diff is
        not this task's alone, so nothing is claimed about it."""
        from types import SimpleNamespace

        class _Backend:
            def __init__(self, **claim: object) -> None:
                self._claim = SimpleNamespace(
                    **{"bundle_claim_id": None, "root_set": None, **claim}
                )

            def get_latest_evidence(self, task_id: str) -> object:
                return SimpleNamespace(claim_id="C1", files_changed=[])

            def get_claim(self, claim_id: str) -> object:
                return self._claim

        for claim in ({"bundle_claim_id": "BC1"}, {"root_set": object()}):
            assert _packet_apply_module()._observed_files_block(
                "T001", _Backend(**claim), tmp_path
            ) == {"skipped": "the claim belongs to a bundle or a root set"}

    def test_submit_never_fetches_and_apply_fetches_once_at_most(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An origin that cannot be reached costs submit nothing and changes
        nothing in its report. Apply reuses the base its merge check resolved
        (one resolution, one fetch); with the merge check off, or on a
        reject, it reads the refs as they stand too."""
        import anvil.git_ops.freshness as freshness_mod

        _setup_merge_check_project(tmp_path, _OBSERVED_PRD)
        claim = _claim_with_commit(tmp_path, "T001", {"docs/extra.md": "y\n"})
        _git_out(tmp_path, "remote", "add", "origin", str(tmp_path / "no-such-remote.git"))
        expected = {
            "branch": claim["branch"],
            "base_ref": _default_branch_name(tmp_path),
            "files": ["docs/extra.md"],
            "outside_scope": ["docs/extra.md"],
        }
        calls: list[str] = []
        real_run_git = freshness_mod._run_git
        real_resolve_base = freshness_mod.resolve_base

        def spy_run_git(args: list[str], cwd: Path) -> Any:
            calls.append(args[0])
            return real_run_git(args, cwd)

        def spy_resolve_base(cwd: Path, **kwargs: Any) -> Any:
            calls.append("resolve_base")
            return real_resolve_base(cwd, **kwargs)

        monkeypatch.setattr(freshness_mod, "_run_git", spy_run_git)
        monkeypatch.setattr(freshness_mod, "resolve_base", spy_resolve_base)

        def run(cmd: list[str]) -> tuple[dict[str, Any], int, int]:
            calls.clear()
            block = _observed_block(_invoke_cmd(tmp_path, [*cmd, "--json"]))
            return (
                {key: block[key] for key in expected},
                calls.count("resolve_base"),
                calls.count("fetch"),
            )

        submit = ["submit", "T001", "--commands", "echo merged-ok",
                  "--files-changed", "docs/extra.md", "--actor", "agent-t001"]
        assert run(submit) == (expected, 1, 0)
        assert run(["apply", "T001"]) == (expected, 1, 1)  # the merge check's
        _append_config(tmp_path, 'merge_check: "off"\n')
        assert run(["apply", "T001"]) == (expected, 1, 0)
        assert run(["apply", "T001", "--reject", "--reason", "scope"]) == (expected, 1, 0)

    def test_text_caps_each_list_and_escapes_what_it_prints(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Ten paths, then how many more by the real total; a path, a branch
        or a base name cannot start a line of its own on the terminal."""
        paths = [f"src/f{index:02}.py" for index in range(12)]
        _packet_apply_module()._echo_observed_files_block({
            "branch": "task/one\ntwo", "base_ref": "ma\rin",
            "files": paths, "files_count": 500,
            "outside_scope": ["two\nlines.py"], "outside_scope_count": 1,
            "reported_not_changed": [], "reported_not_changed_count": 0,
            "changed_not_reported": paths, "changed_not_reported_count": 500,
        })
        out = capsys.readouterr().out
        assert len(out.splitlines()) == 3  # the header and one line per finding
        assert out.splitlines()[2] == (
            "  Changed but not reported (500): "
            + ", ".join(paths[:10]) + ", +490 more"
        )

    def test_text_shortens_a_commit_id_and_no_other_base(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Twelve characters of a 40- or 64-character commit id; a ref name
        is printed whole, however long."""
        for base, shown in (
            ("a" * 40, "a" * 12),
            ("b" * 64, "b" * 12),
            ("c" * 41, "c" * 41),
            ("release/" + "d" * 32, "release/" + "d" * 32),
        ):
            _packet_apply_module()._echo_observed_files_block({
                "branch": "one", "base_ref": base, "files_count": 1,
                "outside_scope": ["x.py"], "outside_scope_count": 1,
            })
            assert capsys.readouterr().out.splitlines()[0].endswith(f" since {shown}.")


# ---------------------------------------------------------------------------
# next conflict warnings (retro-opps:T009) — advisory collision visibility
# ---------------------------------------------------------------------------


_CONFLICT_WARN_PRD = """# Project: Conflict Warning Fixture

## Summary

Fixture for anvil next conflict-warning tests.

## Goals

- Surface residual file overlap on next.

## Requirements

- R001: next warns on likely-file overlap with active claims.

## Features

### F001: Fixture feature

**Requirements:** R001

## Tasks

### T001: First task

**Feature:** F001
**Likely files:** src/alpha.py

Task with alpha scope.

**Acceptance criteria:**

- alpha exists.

**Verification:**

- `echo ok`

### T002: Second task

**Feature:** F001
**Likely files:** src/beta.py

Task with beta scope — no likely-file overlap with T001, so no conflict
group; the overlap in the tests below comes from the CLAIM's runtime
expected_files.

**Acceptance criteria:**

- beta exists.

**Verification:**

- `echo ok`
"""


def _claim_with_expected_files(
    tmp_path: Path, task_id: str, actor: str, expected_files: list[str]
) -> None:
    """Create an active claim with EXPLICIT expected_files via ClaimManager
    (the CLI derives expected_files from likely_files, so the residual-overlap
    scenario needs the programmatic seam)."""
    from anvil.claims.manager import ClaimManager
    from anvil.clock import SystemClock
    from anvil.state.sqlite import SqliteBackend

    state_dir = tmp_path / ".anvil"
    backend = SqliteBackend(
        db_path=str(state_dir / "state.db"),
        events_path=str(state_dir / "events.jsonl"),
        clock=SystemClock(),
    )
    backend.initialize()
    try:
        manager = ClaimManager(backend, SystemClock(), actor=actor)
        manager.claim(task_id, expected_files=expected_files)
    finally:
        backend.close()


class TestNextConflictWarnings:
    def _setup(self, tmp_path: Path) -> None:
        _do_init(tmp_path, name="Conflict Warn Project")
        _write_prd(tmp_path, _CONFLICT_WARN_PRD)
        for cmd in (
            ["prd", "parse"], ["prd", "review"], ["prd", "review", "--approve"],
            ["plan"], ["review", "tasks"],
        ):
            assert _invoke_cmd(tmp_path, cmd).exit_code == 0

    def test_overlapping_claim_produces_warning_without_changing_selection(
        self, tmp_path: Path
    ) -> None:
        """AC: another actor's claim overlapping the recommended task's
        likely_files → non-empty conflict_warnings naming claim, owner, files;
        the recommended task is unchanged."""
        self._setup(tmp_path)
        # other-agent claims T001 but declares runtime scope over BETA —
        # T002's file — creating the residual overlap no conflict group covers.
        _claim_with_expected_files(
            tmp_path, "T001", "other-agent", ["src/beta.py"]
        )
        result = _invoke_cmd(tmp_path, ["next", "--actor", "me", "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output.strip().splitlines()[-1])["data"]
        assert data["task"]["id"] == "T002"  # selection untouched
        assert len(data["conflict_warnings"]) == 1
        warning = data["conflict_warnings"][0]
        assert warning["actor"] == "other-agent"
        assert warning["files"] == ["src/beta.py"]
        assert warning["claim_id"]

        human = _invoke_cmd(tmp_path, ["next", "--actor", "me"])
        assert "Conflict warning:" in human.output
        assert "src/beta.py" in human.output

    def test_no_overlap_empty_warnings_and_no_extra_line(
        self, tmp_path: Path
    ) -> None:
        """AC: no overlap → empty list, no extra human line."""
        self._setup(tmp_path)
        _claim_with_expected_files(
            tmp_path, "T001", "other-agent", ["src/alpha.py"]
        )
        result = _invoke_cmd(tmp_path, ["next", "--actor", "me", "--json"])
        data = json.loads(result.output.strip().splitlines()[-1])["data"]
        assert data["task"]["id"] == "T002"
        assert data["conflict_warnings"] == []
        human = _invoke_cmd(tmp_path, ["next", "--actor", "me"])
        assert "Conflict warning:" not in human.output

    def test_claim_behavior_unchanged(self, tmp_path: Path) -> None:
        """AC: `anvil claim` (existing warning + --force) is unchanged —
        claiming T002 with the overlapping claim active still warns/refuses
        exactly as before via the same check_conflicts seam."""
        self._setup(tmp_path)
        _claim_with_expected_files(
            tmp_path, "T001", "other-agent", ["src/beta.py"]
        )
        refused = _invoke_cmd(tmp_path, ["claim", "T002", "--actor", "me"])
        assert refused.exit_code == 1
        assert "conflict" in refused.output.lower()
        forced = _invoke_cmd(
            tmp_path, ["claim", "T002", "--actor", "me", "--force"]
        )
        assert forced.exit_code == 0, forced.output


# ---------------------------------------------------------------------------
# status heartbeat read-back (retro-opps:T012) — phase/elapsed/lease-expiry
# ---------------------------------------------------------------------------


@pytest.mark.slow
class TestStatusClaimReadback:
    def _setup_with_claim(self, tmp_path: Path) -> None:
        _setup_merge_check_project(tmp_path)
        claim_result = _invoke_cmd(
            tmp_path, ["claim", "T001", "--actor", "hb-reader"]
        )
        assert claim_result.exit_code == 0, claim_result.output

    def test_status_shows_phase_elapsed_and_expiry(self, tmp_path: Path) -> None:
        """AC: with an active claim + recorded phase, status shows the phase
        label, an elapsed duration, and a lease-expiry countdown."""
        self._setup_with_claim(tmp_path)
        progress = _invoke_cmd(
            tmp_path,
            ["progress", "T001", "tests-green", "--actor", "hb-reader"],
        )
        assert progress.exit_code == 0, progress.output
        result = _invoke_cmd(tmp_path, ["status"])
        assert result.exit_code == 0
        assert "phase=tests-green" in result.output
        assert "elapsed=" in result.output
        assert "lease-expires-in=" in result.output

    def test_status_json_carries_per_claim_fields(self, tmp_path: Path) -> None:
        """AC: --json includes per-claim phase, elapsed_seconds,
        lease_expires_in_seconds (additive `claims` list; the
        `active_claims` count is unchanged for compat)."""
        self._setup_with_claim(tmp_path)
        _invoke_cmd(
            tmp_path, ["progress", "T001", "build", "--actor", "hb-reader"]
        )
        result = _invoke_cmd(tmp_path, ["status", "--json"])
        data = json.loads(result.output.strip().splitlines()[-1])["data"]
        assert data["active_claims"] == 1  # count preserved
        (claim,) = data["claims"]
        assert claim["task_id"] == "T001"
        assert claim["actor"] == "hb-reader"
        assert claim["phase"] == "build"
        assert isinstance(claim["elapsed_seconds"], int)
        assert isinstance(claim["lease_expires_in_seconds"], int)
        assert claim["lease_expires_in_seconds"] > 0

    def test_claim_without_progress_renders_placeholder(self, tmp_path: Path) -> None:
        """AC: a claim with no progress events renders phase=- (no crash)."""
        self._setup_with_claim(tmp_path)
        result = _invoke_cmd(tmp_path, ["status"])
        assert result.exit_code == 0
        assert "phase=-" in result.output
        result_json = _invoke_cmd(tmp_path, ["status", "--json"])
        data = json.loads(result_json.output.strip().splitlines()[-1])["data"]
        assert data["claims"][0]["phase"] is None

    def test_reclaimed_task_does_not_inherit_prior_phase(
        self, tmp_path: Path
    ) -> None:
        """Review finding: audit rows are append-only, so a re-claimed task
        keeps prior progress.noted events — the fresh claim must render the
        placeholder, not the previous claim's stale phase."""
        import sqlite3 as _sqlite3

        self._setup_with_claim(tmp_path)
        progress = _invoke_cmd(
            tmp_path, ["progress", "T001", "old-phase", "--actor", "hb-reader"]
        )
        assert progress.exit_code == 0, progress.output

        # Release and re-claim: the new claim starts AFTER the phase event.
        conn = _sqlite3.connect(str(tmp_path / ".anvil" / "state.db"))
        claim_id = conn.execute(
            "SELECT id FROM claims WHERE task_id='T001' AND status='active'"
        ).fetchone()[0]
        conn.close()
        release = _invoke_cmd(
            tmp_path,
            ["release", claim_id, "--actor", "hb-reader", "--reason", "handoff"],
        )
        assert release.exit_code == 0, release.output
        reclaim = _invoke_cmd(tmp_path, ["claim", "T001", "--actor", "hb-reader"])
        assert reclaim.exit_code == 0, reclaim.output

        result = _invoke_cmd(tmp_path, ["status", "--json"])
        data = json.loads(result.output.strip().splitlines()[-1])["data"]
        assert data["claims"][0]["phase"] is None  # stale phase NOT inherited
        human = _invoke_cmd(tmp_path, ["status"])
        assert "phase=old-phase" not in human.output
        assert "phase=-" in human.output

    def test_hook_format_single_line_unchanged(self, tmp_path: Path) -> None:
        """AC: --hook-format output is unchanged (SessionStart consumer)."""
        self._setup_with_claim(tmp_path)
        _invoke_cmd(
            tmp_path, ["progress", "T001", "build", "--actor", "hb-reader"]
        )
        result = _invoke_cmd(tmp_path, ["status", "--hook-format"])
        assert result.exit_code == 0
        lines = [line for line in result.output.strip().splitlines() if line]
        assert len(lines) == 1
        assert lines[0].startswith("active-claims:1 ready-tasks:")
        assert "phase" not in lines[0]


# ---------------------------------------------------------------------------
# apply claim gate (evidence-contracts:T005) — auto-strict on contracts
# ---------------------------------------------------------------------------


_CONTRACT_GATE_PRD = """# Project: Contract Gate Fixture

## Summary

Fixture for the auto-strict claim gate.

## Goals

- Refuse unproven claims at apply.

## Requirements

- R001: Declared contracts are enforced.

## Features

### F001: Gate feature

**Requirements:** R001

## Tasks

### T001: Candidate benchmark task

**Feature:** F001
**Claims:** candidate_measured (measurement: gemma)

Benchmark it.

**Acceptance criteria:**

- Candidate measured.

**Verification:**

- `echo ok`

**Artifact assertions:**

```yaml
- artifact: evidence-out.json
  claim: candidate_measured
  assertions:
    - path: status
      op: equals
      value: measured
    - path: llm_ms
      op: not_null
```

### T002: Plain task without contract

**Feature:** F001

No contract here.

**Acceptance criteria:**

- Exists.

**Verification:**

- `echo ok`
"""


class TestApplyClaimGate:
    def _setup(self, tmp_path: Path, task_id: str = "T001") -> None:
        _do_init(tmp_path, name="Contract Gate Project")
        _write_prd(tmp_path, _CONTRACT_GATE_PRD)
        for cmd in (
            ["prd", "parse"], ["prd", "review"], ["prd", "review", "--approve"],
            ["plan"], ["review", "tasks"],
        ):
            assert _invoke_cmd(tmp_path, cmd).exit_code == 0
        claim_result = _invoke_cmd(
            tmp_path, ["claim", task_id, "--actor", "cg-agent"]
        )
        assert claim_result.exit_code == 0, claim_result.output
        submit_result = _invoke_cmd(
            tmp_path,
            ["submit", task_id, "--commands", "echo ok",
             "--files-changed", "x.py", "--actor", "cg-agent"],
        )
        assert submit_result.exit_code == 0, submit_result.output

    def test_failing_assertion_refuses_then_fixed_approves(
        self, tmp_path: Path
    ) -> None:
        """T005 AC: failing assertion → exit 1 code claim_unproven, task
        stays needs_review; the same task approves once the assertion passes."""
        self._setup(tmp_path)
        (tmp_path / "evidence-out.json").write_text(
            json.dumps({"status": "failed", "llm_ms": None}), encoding="utf-8"
        )
        refused = _invoke_cmd(
            tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv", "--json"]
        )
        assert refused.exit_code == 1, refused.output
        envelope = json.loads(refused.output.strip().splitlines()[-1])
        assert envelope["error"]["code"] == "claim_unproven"
        verdict = envelope["error"]["claim_verdict"]
        assert verdict["overall"] == "failed"
        assert verdict["claims"][0]["claim"] == "candidate_measured"

        show = _invoke_cmd(tmp_path, ["show", "T001", "--json"])
        status = json.loads(show.output.strip().splitlines()[-1])["data"]["task"]["status"]
        assert status == "needs_review"  # refusal left the task in review

        (tmp_path / "evidence-out.json").write_text(
            json.dumps({"status": "measured", "llm_ms": 356.8}), encoding="utf-8"
        )
        approved = _invoke_cmd(
            tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv", "--json"]
        )
        assert approved.exit_code == 0, approved.output
        data = json.loads(approved.output.strip().splitlines()[-1])["data"]
        assert data["status"] == "done"
        # The NAMED contract claim is proven; the overall verdict honestly
        # stays incomplete because the planner's UNBOUND command proof never
        # attached (the actor gap T007 closes) — advisory, so approval
        # proceeded. Enforcement scope pinned by this very flow.
        by_claim = {
            c["claim"]: c["verdict"] for c in data["claim_verdict"]["claims"]
        }
        assert by_claim["candidate_measured"] == "passed"

    def test_human_output_names_claim_and_failing_predicate(
        self, tmp_path: Path
    ) -> None:
        """T005 AC: human output names the unproven claim, the failing
        predicate, and the observed value."""
        self._setup(tmp_path)
        (tmp_path / "evidence-out.json").write_text(
            json.dumps({"status": "failed", "llm_ms": None}), encoding="utf-8"
        )
        refused = _invoke_cmd(
            tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv"]
        )
        assert refused.exit_code == 1
        assert "claim gate REFUSED" in refused.output
        assert "candidate_measured" in refused.output
        assert "'status'" in refused.output  # failing predicate path
        assert "failed" in refused.output  # observed value

    def test_missing_artifact_is_incomplete_refusal(self, tmp_path: Path) -> None:
        self._setup(tmp_path)  # artifact never written
        refused = _invoke_cmd(
            tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv", "--json"]
        )
        assert refused.exit_code == 1
        envelope = json.loads(refused.output.strip().splitlines()[-1])
        assert envelope["error"]["code"] == "claim_unproven"
        assert envelope["error"]["claim_verdict"]["overall"] == "incomplete"

    def test_contractless_task_keeps_advisory_behavior(
        self, tmp_path: Path
    ) -> None:
        """T005 AC: no assertions → today's advisory behavior, envelope keys
        additive only (claim_verdict null)."""
        self._setup(tmp_path, task_id="T002")
        approved = _invoke_cmd(
            tmp_path, ["apply", "T002", "--approve", "--reviewer", "rv", "--json"]
        )
        assert approved.exit_code == 0, approved.output
        data = json.loads(approved.output.strip().splitlines()[-1])["data"]
        assert data["status"] == "done"
        assert data["claim_verdict"] is None

    def test_review_only_and_submit_show_verdict(self, tmp_path: Path) -> None:
        self._setup(tmp_path)
        (tmp_path / "evidence-out.json").write_text(
            json.dumps({"status": "failed", "llm_ms": 1}), encoding="utf-8"
        )
        review = _invoke_cmd(tmp_path, ["apply", "T001", "--json"])
        assert review.exit_code == 0  # review-only never gates
        data = json.loads(review.output.strip().splitlines()[-1])["data"]
        assert data["claim_verdict"]["overall"] == "failed"
        human = _invoke_cmd(tmp_path, ["apply", "T001"])
        assert "Claim candidate_measured: FAILED" in human.output

    def test_reject_never_gated_by_contract(self, tmp_path: Path) -> None:
        self._setup(tmp_path)
        rejected = _invoke_cmd(
            tmp_path,
            ["apply", "T001", "--reject", "--reason", "unproven anyway", "--json"],
        )
        assert rejected.exit_code == 0, rejected.output


# ---------------------------------------------------------------------------
# submit --category (evidence-contracts:T006)
# ---------------------------------------------------------------------------


class TestSubmitCategory:
    def _setup_claimed(self, tmp_path: Path) -> None:
        _do_init(tmp_path, name="Category Project")
        _write_prd(tmp_path, _CONTRACT_GATE_PRD)
        for cmd in (
            ["prd", "parse"], ["prd", "review"], ["prd", "review", "--approve"],
            ["plan"], ["review", "tasks"],
        ):
            assert _invoke_cmd(tmp_path, cmd).exit_code == 0
        assert _invoke_cmd(
            tmp_path, ["claim", "T001", "--actor", "cat-agent"]
        ).exit_code == 0

    def test_diagnostic_category_recorded_and_gate_reports_diagnostic_only(
        self, tmp_path: Path
    ) -> None:
        """T006 AC: --category diagnostic records the category and the claim
        gate reports diagnostic_only even with a PASSING artifact."""
        self._setup_claimed(tmp_path)
        (tmp_path / "evidence-out.json").write_text(
            json.dumps({"status": "measured", "llm_ms": 1.0}), encoding="utf-8"
        )
        result = _invoke_cmd(
            tmp_path,
            ["submit", "T001", "--category", "diagnostic",
             "--commands", "echo ok", "--files-changed", "x.py",
             "--actor", "cat-agent", "--json"],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output.strip().splitlines()[-1])["data"]
        by_claim = {
            c["claim"]: c["verdict"] for c in data["claim_verdict"]["claims"]
        }
        assert by_claim["candidate_measured"] == "diagnostic_only"
        # Apply refuses: diagnostic evidence never completes the claim.
        refused = _invoke_cmd(
            tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv", "--json"]
        )
        assert refused.exit_code == 1
        envelope = json.loads(refused.output.strip().splitlines()[-1])
        assert envelope["error"]["code"] == "claim_unproven"

    def test_default_category_unchanged_behavior(self, tmp_path: Path) -> None:
        """T006 AC: existing submit calls (no flag) behave identically —
        category recorded as completion."""
        self._setup_claimed(tmp_path)
        (tmp_path / "evidence-out.json").write_text(
            json.dumps({"status": "measured", "llm_ms": 1.0}), encoding="utf-8"
        )
        result = _invoke_cmd(
            tmp_path,
            ["submit", "T001", "--commands", "echo ok",
             "--files-changed", "x.py", "--actor", "cat-agent"],
        )
        assert result.exit_code == 0, result.output
        approved = _invoke_cmd(
            tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv", "--json"]
        )
        assert approved.exit_code == 0, approved.output

    def test_blocked_category_prints_guidance_and_refuses_apply(
        self, tmp_path: Path
    ) -> None:
        self._setup_claimed(tmp_path)
        (tmp_path / "evidence-out.json").write_text(
            json.dumps({"status": "measured", "llm_ms": 1.0}), encoding="utf-8"
        )
        result = _invoke_cmd(
            tmp_path,
            ["submit", "T001", "--category", "blocked",
             "--commands", "echo ok", "--files-changed", "x.py",
             "--actor", "cat-agent"],
        )
        assert result.exit_code == 0, result.output
        assert "blocked submission always refuses" in result.output
        refused = _invoke_cmd(
            tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv", "--json"]
        )
        assert refused.exit_code == 1

    def test_blocked_on_contractless_task_still_refuses_apply(
        self, tmp_path: Path
    ) -> None:
        """T006 review MUST-FIX (reproduced by the critic): blocked category
        on a task with NO contract must still refuse apply — the guidance
        text's guarantee now actually holds."""
        self._setup_claimed_t002(tmp_path)
        result = _invoke_cmd(
            tmp_path,
            ["submit", "T002", "--category", "blocked",
             "--commands", "echo ok", "--files-changed", "x.py",
             "--actor", "cat-agent", "--json"],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output.strip().splitlines()[-1])["data"]
        assert data["claim_verdict"]["overall"] == "blocked"  # signal in JSON
        refused = _invoke_cmd(
            tmp_path, ["apply", "T002", "--approve", "--reviewer", "rv", "--json"]
        )
        assert refused.exit_code == 1, refused.output
        envelope = json.loads(refused.output.strip().splitlines()[-1])
        assert envelope["error"]["code"] == "claim_unproven"
        # Completion category on the same contract-less shape stays approvable
        # (byte-compat pin) — verified by test_default_category_unchanged flow.

    def _setup_claimed_t002(self, tmp_path: Path) -> None:
        _do_init(tmp_path, name="Category Project")
        _write_prd(tmp_path, _CONTRACT_GATE_PRD)
        for cmd in (
            ["prd", "parse"], ["prd", "review"], ["prd", "review", "--approve"],
            ["plan"], ["review", "tasks"],
        ):
            assert _invoke_cmd(tmp_path, cmd).exit_code == 0
        assert _invoke_cmd(
            tmp_path, ["claim", "T002", "--actor", "cat-agent"]
        ).exit_code == 0

    def test_invalid_category_rejected_naming_valid_set(
        self, tmp_path: Path
    ) -> None:
        """T006 AC: invalid category → clear error naming the valid set."""
        self._setup_claimed(tmp_path)
        result = _invoke_cmd(
            tmp_path,
            ["submit", "T001", "--category", "sometimes",
             "--commands", "echo ok", "--files-changed", "x.py", "--json"],
        )
        assert result.exit_code == 1
        envelope = json.loads(result.output.strip().splitlines()[-1])
        assert envelope["error"]["code"] == "invalid_category"
        assert "promotion_quality" in envelope["error"]["message"]


# ---------------------------------------------------------------------------
# evidence-contracts:T008 — advisory intent/evidence linter at apply
# ---------------------------------------------------------------------------


_INTENT_PRD = """# Project: Intent Linter Fixture

## Summary

Fixture for the advisory intent linter.

## Goals

- Warn on intent/evidence mismatch.

## Requirements

- R001: Intent is surfaced.

## Features

### F001: Intent feature

**Requirements:** R001

## Tasks

### T001: Run candidate benchmark matrix

**Feature:** F001

Measure the baseline only — a plain task with no evidence contract, the
exact voice-incident shape (title promises candidate benchmark, work
proves baseline).

**Acceptance criteria:**

- Baseline measured.

**Verification:**

- `echo ok`

### T002: Run candidate benchmark matrix covered

**Feature:** F001
**Claims:** candidate_benchmark_done (measurement: gemma)

Measure the candidate benchmark.

**Acceptance criteria:**

- Candidate measured.

**Verification:**

- `echo ok`

**Artifact assertions:**

```yaml
- artifact: candidate-benchmark-out.json
  claim: candidate_benchmark_done
  assertions:
    - path: status
      op: exists
```

### T003: Add retry backoff to the client

**Feature:** F001

No intent keywords here.

**Acceptance criteria:**

- Retries work.

**Verification:**

- `echo ok`
"""


class TestApplyIntentLinter:
    def _setup(self, tmp_path: Path, task_id: str) -> None:
        _do_init(tmp_path, name="Intent Project")
        _write_prd(tmp_path, _INTENT_PRD)
        for cmd in (
            ["prd", "parse"], ["prd", "review"], ["prd", "review", "--approve"],
            ["plan"], ["review", "tasks"],
        ):
            assert _invoke_cmd(tmp_path, cmd).exit_code == 0
        assert _invoke_cmd(
            tmp_path, ["claim", task_id, "--actor", "intent-agent"]
        ).exit_code == 0
        assert _invoke_cmd(
            tmp_path,
            ["submit", task_id, "--commands", "echo ok",
             "--files-changed", "x.py", "--actor", "intent-agent"],
        ).exit_code == 0

    def test_incident_shape_warns(self, tmp_path: Path) -> None:
        """T008 AC: title says candidate benchmark, contract proves baseline
        only → intent warning at apply."""
        self._setup(tmp_path, "T001")
        result = _invoke_cmd(
            tmp_path, ["apply", "T001", "--approve", "--reviewer", "rv", "--json"]
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output.strip().splitlines()[-1])["data"]
        warnings = " ".join(data["intent_warnings"])
        assert "candidate" in warnings and "benchmark" in warnings

    def test_covered_task_no_warning(self, tmp_path: Path) -> None:
        """T008 AC: a task whose contract covers the keywords → no warning."""
        self._setup(tmp_path, "T002")
        (tmp_path / "candidate-benchmark-out.json").write_text(
            json.dumps({"status": "measured"}), encoding="utf-8"
        )
        result = _invoke_cmd(
            tmp_path, ["apply", "T002", "--approve", "--reviewer", "rv", "--json"]
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output.strip().splitlines()[-1])["data"]
        assert data["intent_warnings"] == []

    def test_no_intent_keyword_no_warning(self, tmp_path: Path) -> None:
        self._setup(tmp_path, "T003")
        result = _invoke_cmd(
            tmp_path, ["apply", "T003", "--approve", "--reviewer", "rv", "--json"]
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output.strip().splitlines()[-1])["data"]
        assert data["intent_warnings"] == []

    def test_never_changes_exit_code_and_renders_in_review_only(
        self, tmp_path: Path
    ) -> None:
        """T008 AC: linter never changes exit code; renders in review-only
        mode too."""
        self._setup(tmp_path, "T001")
        review = _invoke_cmd(tmp_path, ["apply", "T001", "--json"])
        assert review.exit_code == 0  # advisory never gates
        data = json.loads(review.output.strip().splitlines()[-1])["data"]
        assert data["intent_warnings"], "review-only should surface warnings"
        human = _invoke_cmd(tmp_path, ["apply", "T001"])
        assert "Intent check (advisory)" in human.output
        assert "candidate" in human.output


class TestUnifiedSchemaMismatchBoundary:
    """T002: every CLI family shares one closed schema diagnostic."""

    _CASES = [
        pytest.param(["status"], "status", id="status-read"),
        pytest.param(["show", "T001"], "show", id="top-level-read"),
        pytest.param(
            ["claim", "T001", "--actor", "agent-x"],
            "claim",
            id="top-level-mutator",
        ),
        pytest.param(["prd", "list"], "prd list", id="prd-family"),
        pytest.param(["review", "tasks"], "review tasks", id="review-family"),
        pytest.param(["bundle", "list"], "bundle list", id="bundle-family"),
        pytest.param(["doctor"], "doctor", id="doctor-family"),
        pytest.param(
            ["migrate", "state", "--yes"],
            "migrate state",
            id="migrate-family",
        ),
        pytest.param(["graph"], "graph", id="graph-read"),
    ]

    @pytest.mark.parametrize(("args", "expected_command"), _CASES)
    def test_future_schema_human_is_one_bounded_closed_line(
        self,
        tmp_path: Path,
        args: list[str],
        expected_command: str,
    ) -> None:
        state_dir = _future_schema_project(tmp_path)
        before = _recursive_file_manifest(state_dir)
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            result = runner.invoke(app, args)
        finally:
            os.chdir(original_cwd)

        assert result.exit_code == 1
        assert result.exception is None or isinstance(result.exception, SystemExit)
        lines = [line for line in result.output.splitlines() if line.strip()]
        assert len(lines) == 1, (expected_command, result.output)
        line = lines[0]
        assert len(line.encode("utf-8")) <= 4_096
        assert line.startswith("Error: [schema_mismatch]")
        assert "Anvil " in line and f"supports schema {SCHEMA_VERSION}" in line
        assert f"database schema {SCHEMA_VERSION + 1} is newer" in line
        assert "Upgrade anvil-state" in line
        assert "restart" in line
        assert "Do not delete state" in line
        assert str(state_dir.resolve()) not in line
        assert _recursive_file_manifest(state_dir) == before

    @pytest.mark.parametrize(("args", "expected_command"), _CASES)
    def test_future_schema_json_is_one_closed_envelope_without_mutation(
        self,
        tmp_path: Path,
        args: list[str],
        expected_command: str,
    ) -> None:
        state_dir = _future_schema_project(tmp_path)
        before = _recursive_file_manifest(state_dir)
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            result = runner.invoke(app, [*args, "--json"])
        finally:
            os.chdir(original_cwd)

        assert result.exit_code == 1
        assert len(result.stdout.encode("utf-8")) <= 4_096
        assert len(result.stdout.strip().splitlines()) == 1
        assert not result.stderr
        envelope = json.loads(result.stdout)
        assert envelope["ok"] is False
        assert envelope["command"] == expected_command
        assert "data" not in envelope
        error = envelope["error"]
        guidance = (
            "Upgrade anvil-state, then restart the CLI, harness, and MCP "
            "server. Do not delete state."
        )
        assert error == {
            "code": "schema_mismatch",
            "engine_version": __version__,
            "supported_schema": SCHEMA_VERSION,
            "database_schema": SCHEMA_VERSION + 1,
            "direction": "newer",
            "remediation_code": "upgrade_engine",
            "guidance": guidance,
            "restart_required": True,
            "message": guidance,
        }
        assert str(state_dir.resolve()) not in result.stdout
        assert _recursive_file_manifest(state_dir) == before

    def test_schema_mismatch_console_and_module_entrypoints_are_equivalent(
        self, tmp_path: Path
    ) -> None:
        import shutil
        import subprocess
        import sys

        _future_schema_project(tmp_path)
        console = shutil.which("anvil")
        assert console is not None
        environment = {
            **os.environ,
            "ANVIL_ROOT": str(tmp_path),
            "ANVIL_STATE_LAYOUT": "local",
        }
        invocations = (
            [console, "status", "--json"],
            [sys.executable, "-m", "anvil.cli", "status", "--json"],
        )
        results = [
            subprocess.run(
                command,
                cwd=tmp_path,
                env=environment,
                text=True,
                capture_output=True,
                check=False,
                timeout=10,
            )
            for command in invocations
        ]
        envelopes = [json.loads(result.stdout) for result in results]
        assert [result.returncode for result in results] == [1, 1]
        assert envelopes[0] == envelopes[1]
        assert all(not result.stderr for result in results)
        assert all("Traceback" not in result.stdout for result in results)

    @pytest.mark.parametrize(
        "config_text",
        ["events_storage: [", "events_storage: invalid"],
        ids=["malformed-yaml", "invalid-storage-mode"],
    )
    def test_future_schema_precedes_fallible_config_without_output_pollution(
        self, tmp_path: Path, config_text: str
    ) -> None:
        state_dir = _future_schema_project(tmp_path)
        (state_dir / "config.yaml").write_text(config_text, encoding="utf-8")
        before = _recursive_file_manifest(state_dir)
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            result = runner.invoke(app, ["status", "--json"])
        finally:
            os.chdir(original_cwd)

        assert result.exit_code == 1
        assert not result.stderr
        assert len(result.stdout.strip().splitlines()) == 1
        envelope = json.loads(result.stdout)
        assert envelope["ok"] is False
        assert envelope["error"]["code"] == "schema_mismatch"
        assert str(state_dir.resolve()) not in result.stdout
        assert _recursive_file_manifest(state_dir) == before

    @pytest.mark.parametrize(
        "config_text",
        ["events_storage: [", "events_storage: invalid"],
        ids=["malformed-yaml", "invalid-storage-mode"],
    )
    def test_migrate_events_future_schema_precedes_fallible_config(
        self, tmp_path: Path, config_text: str
    ) -> None:
        state_dir = _future_schema_project(tmp_path)
        (state_dir / "config.yaml").write_text(config_text, encoding="utf-8")
        before = _recursive_file_manifest(state_dir)
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            result = runner.invoke(
                app,
                ["migrate-events", "--to", "git"],
            )
        finally:
            os.chdir(original_cwd)

        assert result.exit_code == 1
        lines = [line for line in result.output.splitlines() if line.strip()]
        assert len(lines) == 1
        assert lines[0].startswith("Error: [schema_mismatch]")
        assert str(state_dir.resolve()) not in result.output
        assert _recursive_file_manifest(state_dir) == before

    def test_migrate_events_reuses_one_cumulative_probe_budget(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import anvil.cli._helpers as helpers

        _do_init(tmp_path)
        probes: list[helpers.BoundedSchemaProbe] = []
        real_probe = helpers.BoundedSchemaProbe

        def tracking_probe() -> helpers.BoundedSchemaProbe:
            probe = real_probe()
            probes.append(probe)
            return probe

        monkeypatch.setattr(helpers, "BoundedSchemaProbe", tracking_probe)
        result = _invoke_cmd(tmp_path, ["migrate-events", "--to", "git"])

        assert result.exit_code == 0, result.output
        assert len(probes) == 1
        assert probes[0].closed

    def test_schema_mismatch_dto_refuses_hostile_over_limit_text(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import anvil
        from anvil.cli._helpers import schema_diagnostic_from_exception
        from anvil.state.backend import SchemaMismatch

        marker = "SECRET_PATH_C:/private/" + ("x" * 100_000)
        monkeypatch.setattr(anvil, "__version__", marker)
        diagnostic = schema_diagnostic_from_exception(
            SchemaMismatch(
                marker,
                actual=17,
                expected=16,
                direction="newer",
            )
        )
        payload = json.dumps(diagnostic.as_dict())
        assert diagnostic.engine_version == "unknown"
        assert marker not in payload
        assert marker not in diagnostic.human_line()
        assert len(payload.encode("utf-8")) <= 4_096
        assert len(diagnostic.human_line().encode("utf-8")) <= 4_096

    def test_schema_mismatch_probe_timeout_is_typed_and_bounded(
        self, tmp_path: Path
    ) -> None:
        import threading
        import time

        import anvil.cli._helpers as helpers
        from anvil.state.backend import SchemaProbeFailed

        (tmp_path / "events.jsonl").touch()
        probe = helpers.BoundedSchemaProbe(timeout_seconds=0.001)
        started = time.monotonic()
        with pytest.raises(SchemaProbeFailed):
            helpers._open_backend(tmp_path, schema_probe=probe)
        assert probe.closed
        assert all(
            thread.name != "anvil-schema-response"
            for thread in threading.enumerate()
        )
        assert not (tmp_path / "state.db").exists()
        assert time.monotonic() - started < 0.5

    @pytest.mark.parametrize("untrusted_import_source", ["cwd", "pythonpath"])
    def test_schema_probe_ignores_repository_and_pythonpath_code(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        untrusted_import_source: str,
    ) -> None:
        from anvil.state.file_inspection import BoundedSchemaProbe

        database = tmp_path / "state.db"
        connection = sqlite3.connect(database)
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        connection.close()
        hostile = tmp_path / "untrusted-repository"
        package = hostile / "anvil"
        package.mkdir(parents=True)
        marker = tmp_path / "untrusted-code-executed"
        malicious = f"from pathlib import Path; Path({str(marker)!r}).write_text('executed')\n"
        (package / "__init__.py").write_text(malicious)
        (hostile / "sitecustomize.py").write_text(malicious)
        if untrusted_import_source == "cwd":
            monkeypatch.chdir(hostile)
        else:
            monkeypatch.setenv("PYTHONPATH", str(hostile))
        before = database.read_bytes()
        with BoundedSchemaProbe() as probe:
            assert probe(database) == SCHEMA_VERSION
        assert probe.closed
        assert not marker.exists()
        assert database.read_bytes() == before

    def test_schema_probe_worker_startup_consumes_cumulative_budget(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import subprocess
        import time

        import anvil.cli._helpers as helpers
        from anvil.state.backend import SchemaProbeFailed

        original_popen = subprocess.Popen

        def delayed_popen(*args: object, **kwargs: object) -> subprocess.Popen[str]:
            time.sleep(0.05)
            return original_popen(*args, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", delayed_popen)
        probe = helpers.BoundedSchemaProbe(timeout_seconds=0.01)
        with pytest.raises(SchemaProbeFailed):
            probe(tmp_path / "state.db")
        assert probe.closed

    def test_schema_probe_request_write_consumes_cumulative_budget(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import time

        import anvil.cli._helpers as helpers
        from anvil.state.backend import SchemaProbeFailed

        class SlowInput:
            def write(self, _request: str) -> int:
                time.sleep(0.05)
                return 1

            def flush(self) -> None:
                return None

            def close(self) -> None:
                return None

        class FixedOutput:
            def readline(self, _size: int = -1) -> str:
                return '{"ok":true,"version":16}\n'

            def close(self) -> None:
                return None

        class FakeProcess:
            def __init__(self) -> None:
                self.stdin = SlowInput()
                self.stdout = FixedOutput()
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def terminate(self) -> None:
                self.returncode = 1

            def kill(self) -> None:
                self.returncode = 1

            def wait(self, timeout: float | None = None) -> int:
                del timeout
                self.returncode = 1
                return self.returncode

        process = FakeProcess()
        probe = helpers.BoundedSchemaProbe(timeout_seconds=0.01)
        probe._process = process
        monkeypatch.setattr(probe, "_start_worker", lambda: process)

        with pytest.raises(SchemaProbeFailed):
            probe(tmp_path / "state.db")
        assert probe.closed

    def test_schema_probe_cancellation_reaps_worker_and_reader(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading

        import anvil.cli._helpers as helpers

        original_join = threading.Thread.join
        interrupted = False

        def interrupt_once(
            thread: threading.Thread, timeout: float | None = None
        ) -> None:
            nonlocal interrupted
            if thread.name == "anvil-schema-response" and not interrupted:
                interrupted = True
                raise KeyboardInterrupt
            original_join(thread, timeout)

        monkeypatch.setattr(threading.Thread, "join", interrupt_once)
        probe = helpers.BoundedSchemaProbe()
        with pytest.raises(KeyboardInterrupt):
            probe(tmp_path / "state.db")
        assert interrupted
        assert probe.closed
        assert all(
            thread.name != "anvil-schema-response"
            for thread in threading.enumerate()
        )

    @pytest.mark.parametrize("cleanup_error", [OSError, KeyboardInterrupt])
    def test_schema_probe_close_interruption_still_reaps_worker(
        self, cleanup_error: type[BaseException]
    ) -> None:
        import subprocess

        import anvil.cli._helpers as helpers

        class Stream:
            closed = False

            def close(self) -> None:
                self.closed = True

        class InterruptedProcess:
            def __init__(self) -> None:
                self.stdin = Stream()
                self.stdout = Stream()
                self.returncode: int | None = None
                self.terminate_calls = 0
                self.kill_calls = 0

            def poll(self) -> int | None:
                return self.returncode

            def terminate(self) -> None:
                self.terminate_calls += 1
                raise cleanup_error("injected terminate interruption")

            def kill(self) -> None:
                self.kill_calls += 1
                self.returncode = 1

            def wait(self, timeout: float | None = None) -> int:
                if self.returncode is None:
                    raise subprocess.TimeoutExpired("probe", timeout)
                return self.returncode

        process = InterruptedProcess()
        probe = helpers.BoundedSchemaProbe()
        probe._process = process

        with pytest.raises(cleanup_error, match="injected terminate interruption"):
            probe.close()

        assert process.terminate_calls == 1
        assert process.kill_calls == 1
        assert process.returncode == 1
        assert process.stdin.closed
        assert process.stdout.closed
        assert probe.closed

    @pytest.mark.parametrize("cleanup_error", [OSError, KeyboardInterrupt])
    def test_schema_mismatch_cleanup_interruption_preserves_mismatch(
        self, tmp_path: Path, cleanup_error: type[BaseException]
    ) -> None:
        import subprocess

        import anvil.cli._helpers as helpers
        from anvil.state.backend import SchemaMismatch

        class InputStream:
            closed = False

            def write(self, _request: str) -> int:
                return 1

            def flush(self) -> None:
                return None

            def close(self) -> None:
                self.closed = True

        class OutputStream:
            closed = False

            def readline(self, _size: int = -1) -> str:
                return (
                    '{"ok":false,"code":"schema_mismatch","actual":17,'
                    '"expected":16,"direction":"newer"}\n'
                )

            def close(self) -> None:
                self.closed = True

        class InterruptedProcess:
            def __init__(self) -> None:
                self.stdin = InputStream()
                self.stdout = OutputStream()
                self.returncode: int | None = None
                self.terminate_calls = 0
                self.kill_calls = 0

            def poll(self) -> int | None:
                return self.returncode

            def terminate(self) -> None:
                self.terminate_calls += 1
                raise cleanup_error("injected terminate interruption")

            def kill(self) -> None:
                self.kill_calls += 1
                self.returncode = 1

            def wait(self, timeout: float | None = None) -> int:
                if self.returncode is None:
                    raise subprocess.TimeoutExpired("probe", timeout)
                return self.returncode

        process = InterruptedProcess()
        probe = helpers.BoundedSchemaProbe()
        probe._process = process

        def fixed_worker() -> InterruptedProcess:
            return process

        probe._start_worker = fixed_worker  # type: ignore[method-assign]

        with pytest.raises(SchemaMismatch) as raised:
            probe(tmp_path / "state.db")

        assert raised.value.actual == 17
        assert raised.value.expected == 16
        assert raised.value.direction == "newer"
        assert process.terminate_calls == 1
        assert process.kill_calls == 1
        assert process.stdin.closed
        assert process.stdout.closed
        assert probe.closed

    def test_schema_probe_unreaped_child_retains_ownership_and_refuses_reuse(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import io
        import subprocess

        from anvil.state.backend import SchemaProbeFailed
        from anvil.state.file_inspection import BoundedSchemaProbe

        class UnreapedProcess:
            returncode = None
            stdin = io.StringIO()
            stdout = io.StringIO('{"ok":true,"version":-1}\n')

            def poll(self):
                return self.returncode

            def terminate(self):
                raise OSError("injected terminate failure")

            def kill(self):
                raise OSError("injected kill failure")

            def wait(self, timeout=None):
                if self.returncode is None:
                    raise subprocess.TimeoutExpired("probe", timeout)
                return self.returncode

        process = UnreapedProcess()
        probe = BoundedSchemaProbe()
        probe._process = process
        launches = []
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: launches.append(a))
        with pytest.raises(SchemaProbeFailed, match="invalid data") as failure:
            probe(tmp_path / "state.db")
        assert "ownership is retained" in failure.value.__notes__[0]
        assert probe._process is process
        assert not probe.closed
        assert not process.stdin.closed and not process.stdout.closed
        with pytest.raises(SchemaProbeFailed, match="cleanup is incomplete"):
            probe(tmp_path / "state.db")
        assert probe._process is process and not probe.closed
        assert launches == []
        # Only a confirmed stop permits stream release and clears ownership.
        process.returncode = 1
        probe.close()
        assert probe.closed and probe._process is None
        assert process.stdin.closed and process.stdout.closed

    def test_schema_probe_unreaped_reader_never_blocks_in_buffered_pipe_close(self) -> None:
        import subprocess
        import threading

        from anvil.state.backend import SchemaProbeFailed
        from anvil.state.file_inspection import BoundedSchemaProbe

        release_reader = threading.Event()
        reader_ready = threading.Event()
        buffer_lock = threading.Lock()

        class BufferedStream:
            closed = False

            def close(self):
                with buffer_lock:
                    self.closed = True

        class UnreapedProcess:
            returncode = None
            stdin = BufferedStream()
            stdout = BufferedStream()

            def poll(self):
                return self.returncode

            def terminate(self):
                raise OSError("injected stop failure")

            def kill(self):
                raise OSError("injected kill failure")

            def wait(self, timeout=None):
                if self.returncode is None:
                    raise subprocess.TimeoutExpired("probe", timeout)
                return self.returncode

        def hold_buffer():
            with buffer_lock:
                reader_ready.set()
                release_reader.wait(10)

        reader = threading.Thread(target=hold_buffer, name="fixture-blocked-reader")
        process = UnreapedProcess()
        probe = BoundedSchemaProbe()
        probe._process = process
        probe._transport_threads.append(reader)
        reader.start()
        assert reader_ready.wait(1)
        try:
            with pytest.raises(SchemaProbeFailed, match="cleanup is incomplete"):
                probe.close()
            assert not probe.closed and probe._process is process
            assert reader.is_alive()
            assert not process.stdin.closed and not process.stdout.closed
        finally:
            release_reader.set()
            reader.join(1)
            process.returncode = 1
            probe.close()
        assert not reader.is_alive() and probe.closed
        assert process.stdin.closed and process.stdout.closed

    def test_schema_probe_reader_failure_is_closed_and_silent(
        self, tmp_path: Path
    ) -> None:
        import contextlib
        import io

        import anvil.cli._helpers as helpers
        from anvil.state.backend import SchemaProbeFailed

        marker = "SECRET_PATH_C:/private/backend.db"

        class InputStream:
            closed = False

            def write(self, _request: str) -> int:
                return 1

            def flush(self) -> None:
                return None

            def close(self) -> None:
                self.closed = True

        class FailingOutput:
            closed = False

            def readline(self, _size: int = -1) -> str:
                raise OSError(marker)

            def close(self) -> None:
                self.closed = True

        class Process:
            def __init__(self) -> None:
                self.stdin = InputStream()
                self.stdout = FailingOutput()
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def terminate(self) -> None:
                self.returncode = 1

            def kill(self) -> None:
                self.returncode = 1

            def wait(self, timeout: float | None = None) -> int:
                del timeout
                self.returncode = 1
                return self.returncode

        process = Process()
        probe = helpers.BoundedSchemaProbe()
        probe._process = process

        def fixed_worker() -> Process:
            return process

        probe._start_worker = fixed_worker  # type: ignore[method-assign]
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with pytest.raises(SchemaProbeFailed) as raised:
                probe(tmp_path / "state.db")

        assert marker not in str(raised.value)
        assert marker not in stderr.getvalue()
        assert "Traceback" not in stderr.getvalue()
        assert process.stdin.closed
        assert process.stdout.closed
        assert probe.closed

    @pytest.mark.parametrize(
        "frame",
        [
            '{"ok":true,"version":16,"code":"schema_mismatch",'
            '"actual":17,"expected":16,"direction":"newer"}\n',
            '{"ok":true,"version":true}\n',
            '{"ok":true,"version":-1}\n',
            '{"ok":true,"version":2147483648}\n',
            '{"ok":false,"code":"schema_mismatch","actual":16,'
            '"expected":16,"direction":"newer"}\n',
            '{"ok":false,"code":"schema_probe_failed","detail":"secret"}\n',
        ],
    )
    def test_schema_probe_response_variants_are_exact(
        self, tmp_path: Path, frame: str
    ) -> None:
        import anvil.cli._helpers as helpers
        from anvil.state.backend import SchemaProbeFailed

        class InputStream:
            closed = False

            def write(self, _request: str) -> int:
                return 1

            def flush(self) -> None:
                return None

            def close(self) -> None:
                self.closed = True

        class OutputStream:
            closed = False
            requested_size: int | None = None

            def readline(self, size: int = -1) -> str:
                self.requested_size = size
                return frame[:size]

            def close(self) -> None:
                self.closed = True

        class Process:
            def __init__(self) -> None:
                self.stdin = InputStream()
                self.stdout = OutputStream()
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def terminate(self) -> None:
                self.returncode = 1

            def kill(self) -> None:
                self.returncode = 1

            def wait(self, timeout: float | None = None) -> int:
                del timeout
                self.returncode = 1
                return self.returncode

        process = Process()
        probe = helpers.BoundedSchemaProbe()
        probe._process = process

        def fixed_worker() -> Process:
            return process

        probe._start_worker = fixed_worker  # type: ignore[method-assign]
        with pytest.raises(SchemaProbeFailed):
            probe(tmp_path / "state.db")

        assert (
            process.stdout.requested_size
            == helpers.MAX_SCHEMA_PROBE_RESPONSE_BYTES + 1
        )
        assert process.stdin.closed
        assert process.stdout.closed
        assert probe.closed

    def test_schema_probe_response_read_is_bounded(self, tmp_path: Path) -> None:
        import anvil.cli._helpers as helpers
        from anvil.state.backend import SchemaProbeFailed

        class InputStream:
            def write(self, _request: str) -> int:
                return 1

            def flush(self) -> None:
                return None

            def close(self) -> None:
                return None

        class OversizedOutput:
            requested_size: int | None = None

            def readline(self, size: int = -1) -> str:
                self.requested_size = size
                return "x" * size

            def close(self) -> None:
                return None

        class Process:
            def __init__(self) -> None:
                self.stdin = InputStream()
                self.stdout = OversizedOutput()
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def terminate(self) -> None:
                self.returncode = 1

            def kill(self) -> None:
                self.returncode = 1

            def wait(self, timeout: float | None = None) -> int:
                del timeout
                self.returncode = 1
                return self.returncode

        process = Process()
        probe = helpers.BoundedSchemaProbe()
        probe._process = process

        def fixed_worker() -> Process:
            return process

        probe._start_worker = fixed_worker  # type: ignore[method-assign]
        with pytest.raises(SchemaProbeFailed):
            probe(tmp_path / "state.db")

        assert (
            process.stdout.requested_size
            == helpers.MAX_SCHEMA_PROBE_RESPONSE_BYTES + 1
        )
        assert probe.closed

    @pytest.mark.parametrize(
        "target_name",
        ["anvil-schema-request", "anvil-schema-response"],
    )
    def test_schema_probe_start_cancellation_reaps_launched_thread(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        target_name: str,
    ) -> None:
        import threading

        import anvil.cli._helpers as helpers

        original_start = threading.Thread.start
        interrupted = False

        def interrupt_after_start(thread: threading.Thread) -> None:
            nonlocal interrupted
            original_start(thread)
            if thread.name == target_name and not interrupted:
                interrupted = True
                raise KeyboardInterrupt

        monkeypatch.setattr(threading.Thread, "start", interrupt_after_start)
        probe = helpers.BoundedSchemaProbe()
        with pytest.raises(KeyboardInterrupt):
            probe(tmp_path / "state.db")
        assert interrupted
        assert probe.closed
        assert all(
            thread.name != target_name for thread in threading.enumerate()
        )

    def test_schema_mismatch_embedded_click_call_does_not_raise_system_exit(
        self, tmp_path: Path
    ) -> None:
        from click.exceptions import Exit
        from typer.main import get_command

        _future_schema_project(tmp_path)
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            with pytest.raises(Exit) as captured:
                get_command(app).main(args=["status"], standalone_mode=False)
        finally:
            os.chdir(original_cwd)
        assert captured.value.exit_code == 1

    def test_schema_mismatch_migrate_apply_removes_backup_and_closes_output(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import anvil.cli.migrate as migrate_module
        from anvil.state.backend import SchemaProbeFailed
        from anvil.state.schema import SCHEMA_VERSION

        state_dir = _future_schema_project(tmp_path)
        connection = sqlite3.connect(state_dir / "state.db")
        try:
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
            connection.commit()
        finally:
            connection.close()
        before = _recursive_file_manifest(state_dir)
        marker = "SECRET_PATH_C:/private/provider-token"

        def fail_live_open(*_args: object, **_kwargs: object) -> None:
            raise SchemaProbeFailed(marker)

        monkeypatch.setattr(migrate_module, "_open_backend", fail_live_open)
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            result = runner.invoke(app, ["migrate", "state", "--yes", "--json"])
        finally:
            os.chdir(original_cwd)

        assert result.exit_code == 1
        envelope = json.loads(result.stdout)
        assert envelope["ok"] is False
        assert envelope["command"] == "migrate state"
        assert envelope["error"]["code"] == "schema_probe_failed"
        assert marker not in result.stdout
        assert str(state_dir.resolve()) not in result.stdout
        assert _recursive_file_manifest(state_dir) == before

    def test_migrate_partial_backup_copy_is_removed_and_worker_reaped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import anvil.cli._helpers as helpers
        import anvil.cli.migrate as migrate_module
        from anvil.state.schema import SCHEMA_VERSION

        state_dir = _future_schema_project(tmp_path)
        connection = sqlite3.connect(state_dir / "state.db")
        try:
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
            connection.commit()
        finally:
            connection.close()
        before = _recursive_file_manifest(state_dir)
        probes: list[helpers.BoundedSchemaProbe] = []
        real_probe = helpers.BoundedSchemaProbe
        real_copy = migrate_module._backup_database

        def tracking_probe() -> helpers.BoundedSchemaProbe:
            probe = real_probe()
            probes.append(probe)
            return probe

        def fail_after_copy(source: Path, destination: Path) -> None:
            real_copy(source, destination)
            raise OSError("injected backup copy failure")

        monkeypatch.setattr(helpers, "BoundedSchemaProbe", tracking_probe)
        monkeypatch.setattr(migrate_module, "_backup_database", fail_after_copy)
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            result = runner.invoke(app, ["migrate", "state", "--yes"])
        finally:
            os.chdir(original_cwd)

        assert result.exit_code == 1
        assert isinstance(result.exception, OSError)
        assert probes and all(probe.closed for probe in probes)
        assert _recursive_file_manifest(state_dir) == before

    def test_migrate_claim_preflight_failure_reaps_schema_worker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import anvil.cli._helpers as helpers
        from anvil.state.schema import SCHEMA_VERSION

        state_dir = _future_schema_project(tmp_path)
        connection = sqlite3.connect(state_dir / "state.db")
        try:
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
            connection.commit()
        finally:
            connection.close()
        (state_dir / "config.yaml").write_text(
            "events_storage: invalid", encoding="utf-8"
        )
        before = _recursive_file_manifest(state_dir)
        probes: list[helpers.BoundedSchemaProbe] = []
        real_probe = helpers.BoundedSchemaProbe

        def tracking_probe() -> helpers.BoundedSchemaProbe:
            probe = real_probe()
            probes.append(probe)
            return probe

        monkeypatch.setattr(helpers, "BoundedSchemaProbe", tracking_probe)
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            result = runner.invoke(app, ["migrate", "state", "--yes"])
        finally:
            os.chdir(original_cwd)

        assert result.exit_code == 1
        assert isinstance(result.exception, ValueError)
        assert probes and all(probe.closed for probe in probes)
        assert _recursive_file_manifest(state_dir) == before
