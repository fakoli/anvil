"""Tests for ``anvil doctor`` pre-0.6.28 migrated tracked-config detection."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from anvil.cli import app

runner = CliRunner()


def _git(repo: Path, *args: str) -> None:
    completed = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        timeout=10,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed in {repo}: {completed.stderr or completed.stdout}"
        )


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "init")


def _invoke(cwd: Path, *args: str):  # type: ignore[no-untyped-def]
    original = os.getcwd()
    os.chdir(cwd)
    try:
        return runner.invoke(app, list(args), catch_exceptions=False)
    finally:
        os.chdir(original)


def _setup_home_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("ANVIL_STATE_LAYOUT", "workspace")
    monkeypatch.setenv("HOME", str(home))
    if os.name == "nt":
        monkeypatch.setenv("USERPROFILE", str(home))
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    assert _invoke(repo, "init", "--name", "Doctor Migrated Test").exit_code == 0
    from anvil.cli._helpers import _resolve_state_dir

    state_dir = _resolve_state_dir(repo)
    assert str(home.resolve()) in str(state_dir.resolve())
    return repo, state_dir


def _finding_by_name(output: str, name: str) -> dict[str, object] | None:
    payload = json.loads(output.strip().splitlines()[-1])
    for finding in payload["data"]["findings"]:
        if finding["check"] == name:
            return finding  # type: ignore[no-any-return]
    return None


class TestDoctorMigratedTrackedConfig:
    def test_warns_when_home_and_tracked_legacy_config_share_operator_keys(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, state_dir = _setup_home_workspace(tmp_path, monkeypatch)
        config_text = (
            "project_name: Doctor Migrated Test\n"
            "project_id: proj-1\n"
            "llm_allow_api: true\n"
            "durable_store: s3\n"
            "worktree_setup:\n"
            "  commands:\n"
            "    - echo should-warn\n"
        )
        legacy_dir = repo / ".anvil"
        legacy_dir.mkdir(exist_ok=True)
        legacy_cfg = legacy_dir / "config.yaml"
        legacy_cfg.write_text(config_text, encoding="utf-8")
        _git(repo, "add", ".anvil/config.yaml")
        _git(repo, "commit", "-q", "-m", "track legacy config")

        home_cfg = state_dir / "config.yaml"
        home_cfg.write_text(config_text, encoding="utf-8")

        result = _invoke(repo, "doctor", "--json")
        assert result.exit_code == 0, result.output
        envelope = json.loads(result.output.strip().splitlines()[-1])
        assert envelope["data"]["healthy"] is True

        finding = _finding_by_name(result.output, "migrated_tracked_config")
        assert finding is not None, envelope
        assert finding["severity"] == "warning"
        detail = finding["detail"]
        assert isinstance(detail, dict)
        assert detail["overlapping_keys"] == [
            "llm_allow_api",
            "durable_store",
            "worktree_setup.commands",
        ]

    def test_no_warning_for_untracked_legacy_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, state_dir = _setup_home_workspace(tmp_path, monkeypatch)
        config_text = (
            "project_name: Doctor Migrated Test\n"
            "project_id: proj-1\n"
            "llm_allow_api: true\n"
        )
        legacy_dir = repo / ".anvil"
        legacy_dir.mkdir(exist_ok=True)
        (legacy_dir / "config.yaml").write_text(config_text, encoding="utf-8")
        (state_dir / "config.yaml").write_text(config_text, encoding="utf-8")

        result = _invoke(repo, "doctor", "--json")
        assert result.exit_code == 0, result.output
        assert _finding_by_name(result.output, "migrated_tracked_config") is None

    def test_no_warning_when_home_config_has_no_overlapping_operator_keys(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, state_dir = _setup_home_workspace(tmp_path, monkeypatch)
        legacy_dir = repo / ".anvil"
        legacy_dir.mkdir(exist_ok=True)
        (legacy_dir / "config.yaml").write_text(
            "project_name: Doctor Migrated Test\n"
            "project_id: proj-1\n"
            "llm_allow_api: true\n",
            encoding="utf-8",
        )
        _git(repo, "add", ".anvil/config.yaml")
        _git(repo, "commit", "-q", "-m", "track legacy config")
        (state_dir / "config.yaml").write_text(
            "project_name: Doctor Migrated Test\nproject_id: proj-1\n",
            encoding="utf-8",
        )

        result = _invoke(repo, "doctor", "--json")
        assert result.exit_code == 0, result.output
        assert _finding_by_name(result.output, "migrated_tracked_config") is None

    def test_no_warning_under_local_state_layout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANVIL_STATE_LAYOUT", "local")
        repo = tmp_path / "repo"
        _init_git_repo(repo)
        assert _invoke(repo, "init", "--name", "Local Test").exit_code == 0
        (repo / ".anvil" / "config.yaml").write_text(
            "project_name: Local Test\n"
            "project_id: proj-1\n"
            "llm_allow_api: true\n",
            encoding="utf-8",
        )
        _git(repo, "add", ".anvil/config.yaml")
        _git(repo, "commit", "-q", "-m", "track config")

        result = _invoke(repo, "doctor", "--json")
        assert result.exit_code == 0, result.output
        assert _finding_by_name(result.output, "migrated_tracked_config") is None
