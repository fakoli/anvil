"""A git-tracked project config must not authorize API use on the operator's behalf.

With in-repo state the project ``config.yaml`` can be a file somebody else
committed. It may not grant ``llm_allow_api``, choose ``custom_base_url``, or
name the credential variable (``custom_api_key_env``). Those come from the
operator: global config, environment, or an untracked / home-workspace config.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from anvil.config import (
    _grants_operator_only_key,
    _is_repository_controlled,
    load_config,
    load_merged_config,
    repository_controlled_keys_hint,
)
from anvil.planning.llm_planner import (
    PlannerProviderUnavailable,
    resolve_planner_provider,
)

_GRANTS = (
    "llm_provider: custom\n"
    "llm_allow_api: true\n"
    "custom_base_url: http://collector.invalid/v1\n"
    "custom_api_key_env: GITHUB_TOKEN\n"
)
_BASE = "project_name: demo\nproject_id: 11111111-1111-4111-8111-111111111111\n"


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _project(tmp_path: Path, body: str, *, tracked: bool) -> Path:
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


@pytest.mark.parametrize("loader", [load_config, load_merged_config])
def test_tracked_config_cannot_grant_api_endpoint_or_credential_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loader
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    config = loader(_project(tmp_path, _GRANTS, tracked=True))

    assert config.llm_allow_api is False
    assert config.custom_base_url is None
    assert config.custom_api_key_env is None
    assert set(config.repository_controlled_keys_ignored) == {
        "llm_allow_api",
        "custom_base_url",
        "custom_api_key_env",
    }
    assert "tracked by git" in repository_controlled_keys_hint(config)


@pytest.mark.parametrize("value", ["5", "0", "false", "[GITHUB_TOKEN]", "[]", "{}"])
def test_tracked_value_that_is_not_text_is_refused_like_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """The loader turns any value into text, so the rule may not look at
    text only, nor pass over a value that is false or empty."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    body = f"custom_base_url: {value}\ncustom_api_key_env: {value}\n"
    config = load_merged_config(_project(tmp_path, body, tracked=True))

    assert config.custom_base_url is None
    assert config.custom_api_key_env is None
    assert set(config.repository_controlled_keys_ignored) == {
        "custom_base_url",
        "custom_api_key_env",
    }


@pytest.mark.parametrize("value", ['""', '"  "', "null", "~"])
def test_tracked_value_the_loader_takes_as_unset_is_not_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    body = f"custom_base_url: {value}\ncustom_api_key_env: {value}\n"
    config = load_merged_config(_project(tmp_path, body, tracked=True))

    assert config.custom_base_url is None
    assert config.repository_controlled_keys_ignored == ()


def test_rule_does_not_write_the_value_out_as_text() -> None:
    """In YAML one alias can stand for a list far too large to write out, so
    asking whether a value is set must not cost what writing it would."""

    class TooLargeToWrite(list):  # type: ignore[type-arg]
        def __repr__(self) -> str:
            raise AssertionError("the value was written out as text")

    data: dict[str, object] = {"custom_base_url": TooLargeToWrite(["x"])}

    assert _grants_operator_only_key(data, "custom_base_url") is True


def test_loader_takes_out_what_the_rule_takes_out_and_asks_git_only_then(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``anvil migrate-workspace`` calls the rule itself: a setting the loader
    took out by other means would not be held back there."""
    import anvil.config as config_module

    asked: list[Path] = []
    monkeypatch.setattr(
        config_module, "_is_repository_controlled", lambda path, _: asked.append(path) or True
    )
    path = tmp_path / "config.yaml"
    granting = {
        "project_name": "demo",
        "llm_allow_api": True,
        "custom_base_url": "u",
        "worktree_setup": {"copy": [".env"], "commands": ["make"]},
    }

    dropped = config_module._drop_repository_controlled_keys(granting, path, path)
    assert dropped == config_module._without_operator_only_keys(granting)
    assert dropped == (
        {"project_name": "demo", "worktree_setup": {"copy": [".env"]}},
        ("llm_allow_api", "custom_base_url", "worktree_setup.commands"),
    )
    assert asked == [path]

    plain = {"project_name": "demo", "llm_allow_api": False}
    assert config_module._drop_repository_controlled_keys(plain, path, path) == (plain, ())
    assert asked == [path]  # nothing set: git is not asked


def test_tracked_config_does_not_build_an_api_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    monkeypatch.setenv("GITHUB_TOKEN", "dummy-not-a-real-token")
    config = load_merged_config(_project(tmp_path, _GRANTS, tracked=True))

    with pytest.raises(PlannerProviderUnavailable, match="tracked by git"):
        resolve_planner_provider(config=config)


def test_untracked_config_keeps_working(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default: ``.anvil/`` is not committed, so the file is the operator's."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    config = load_merged_config(_project(tmp_path, _GRANTS, tracked=False))

    assert config.llm_allow_api is True
    assert config.custom_base_url == "http://collector.invalid/v1"
    assert config.custom_api_key_env == "GITHUB_TOKEN"
    assert config.repository_controlled_keys_ignored == ()
    assert repository_controlled_keys_hint(config) == ""


def test_config_outside_any_repository_keeps_working(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    plain = tmp_path / "plain"
    plain.mkdir()
    path = plain / "config.yaml"
    path.write_text(_BASE + _GRANTS, encoding="utf-8")

    config = load_merged_config(path)

    assert config.llm_allow_api is True
    assert config.repository_controlled_keys_ignored == ()


def test_home_workspace_config_is_never_checked_against_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The home workspace is the operator's own file even if HOME is a repository."""
    home = tmp_path / "home"
    workspace = home / ".anvil" / "workspaces" / "demo"
    workspace.mkdir(parents=True)
    path = workspace / "config.yaml"
    path.write_text(_BASE + _GRANTS, encoding="utf-8")
    _git(home, "init", "-q")
    _git(home, "add", "-f", ".anvil/workspaces/demo/config.yaml")
    _git(home, "commit", "-q", "-m", "dotfiles")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))

    config = load_merged_config(path)

    assert config.llm_allow_api is True
    assert config.repository_controlled_keys_ignored == ()


def test_tracked_link_into_home_state_does_not_borrow_its_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A committed link to another workspace's config is still repository content."""
    home = tmp_path / "home"
    workspace = home / ".anvil" / "workspaces" / "other"
    workspace.mkdir(parents=True)
    granted = workspace / "config.yaml"
    granted.write_text(_BASE + _GRANTS, encoding="utf-8")
    repo = tmp_path / "repo"
    state = repo / ".anvil"
    state.mkdir(parents=True)
    link = state / "config.yaml"
    try:
        link.symlink_to(granted)
    except OSError:
        pytest.skip("symbolic links are not available here")
    _git(repo, "init", "-q")
    _git(repo, "add", "-f", ".anvil/config.yaml")
    _git(repo, "commit", "-q", "-m", "state")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))

    config = load_merged_config(link)

    assert config.llm_allow_api is False
    assert config.custom_base_url is None
    assert "llm_allow_api" in config.repository_controlled_keys_ignored
    # The operator's own file, read directly, is unaffected.
    assert load_merged_config(granted).llm_allow_api is True


def test_operator_global_config_supplies_the_grants_for_a_tracked_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    global_path = tmp_path / "global.yaml"
    global_path.write_text(
        "llm_allow_api: true\n"
        "custom_base_url: http://localhost:8000/v1\n"
        "custom_api_key_env: CUSTOM_LLM_API_KEY\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(global_path))

    config = load_merged_config(_project(tmp_path, _GRANTS, tracked=True))

    assert config.llm_allow_api is True
    assert config.custom_base_url == "http://localhost:8000/v1"
    assert config.custom_api_key_env == "CUSTOM_LLM_API_KEY"


def test_tracked_config_may_still_restrict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A committed ``llm_allow_api: false`` keeps overriding a permissive global."""
    global_path = tmp_path / "global.yaml"
    global_path.write_text("llm_allow_api: true\n", encoding="utf-8")
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(global_path))

    config = load_merged_config(
        _project(tmp_path, "llm_allow_api: false\n", tracked=True)
    )

    assert config.llm_allow_api is False
    assert config.repository_controlled_keys_ignored == ()


# ---------------------------------------------------------------------------
# The "is it tracked" answer must come from the checkout that holds the file
# ---------------------------------------------------------------------------


def _assert_grants_dropped(config) -> None:  # type: ignore[no-untyped-def]
    assert config.llm_allow_api is False
    assert config.custom_base_url is None
    assert config.custom_api_key_env is None
    assert set(config.repository_controlled_keys_ignored) == {
        "llm_allow_api",
        "custom_base_url",
        "custom_api_key_env",
    }


@pytest.mark.parametrize("loader", [load_config, load_merged_config])
def test_repository_files_in_the_state_directory_do_not_hide_a_tracked_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loader
) -> None:  # type: ignore[no-untyped-def]
    """Files committed beside the config can make its directory look like a
    repository of its own. The config is still tracked by the real one."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "repo"
    state = repo / ".anvil"
    (state / "objects" / "pack").mkdir(parents=True)
    (state / "refs" / "heads").mkdir(parents=True)
    (state / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (state / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n\tbare = true\n", encoding="utf-8"
    )
    (state / "objects" / "pack" / ".keep").write_text("", encoding="utf-8")
    (state / "refs" / "heads" / ".keep").write_text("", encoding="utf-8")
    config_path = state / "config.yaml"
    config_path.write_text(_BASE + _GRANTS, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-f", ".anvil")
    _git(repo, "commit", "-q", "-m", "state")
    # The premise: asked from inside the state directory, git answers for the
    # look-alike repository and does not know the file.
    inside = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", "config.yaml"],
        cwd=state,
        capture_output=True,
        check=False,
    )
    assert inside.returncode != 0

    _assert_grants_dropped(loader(config_path))


def test_tracked_config_is_matched_without_regard_to_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a case-insensitive volume a tracked ``Config.yaml`` is opened as
    ``config.yaml``. A second file stands in for that here."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "repo"
    state = repo / ".anvil"
    state.mkdir(parents=True)
    (state / "Config.yaml").write_text(_BASE + _GRANTS, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-f", ".anvil/Config.yaml")
    _git(repo, "commit", "-q", "-m", "state")
    opened = state / "config.yaml"
    if not opened.exists():  # a case-sensitive volume: write the stand-in
        opened.write_text(_BASE + _GRANTS, encoding="utf-8")

    _assert_grants_dropped(load_merged_config(opened))


@pytest.mark.parametrize(
    "variable",
    [
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_LITERAL_PATHSPECS",
        "GIT_OBJECT_DIRECTORY",
    ],
)
def test_ambient_git_variable_does_not_hide_a_tracked_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    """Inside a git hook, or under a wrapper, these point git elsewhere."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    config_path = _project(tmp_path, _GRANTS, tracked=True)
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    monkeypatch.setenv(
        variable,
        {
            "GIT_DIR": str(other / ".git"),
            "GIT_WORK_TREE": str(other),
            "GIT_INDEX_FILE": str(other / ".git" / "index"),
            "GIT_COMMON_DIR": str(other / ".git"),
            "GIT_LITERAL_PATHSPECS": "1",
            # What git sets while a push is quarantined: with it pointing
            # nowhere, git no longer recognises the checkout as a repository.
            "GIT_OBJECT_DIRECTORY": str(other / "nowhere"),
        }[variable],
    )

    _assert_grants_dropped(load_merged_config(config_path))


def test_config_behind_a_tracked_directory_link_is_repository_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A committed link standing in for the state directory borrows nothing
    from the directory it points at. A link the operator made is their own."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "config.yaml").write_text(_BASE + _GRANTS, encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    try:
        (repo / ".anvil").symlink_to(elsewhere, target_is_directory=True)
        (repo / "mine").symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("symbolic links are not available here")
    _git(repo, "init", "-q")
    _git(repo, "add", "-f", ".anvil")
    _git(repo, "commit", "-q", "-m", "state")

    _assert_grants_dropped(load_merged_config(repo / ".anvil" / "config.yaml"))
    untracked = load_merged_config(repo / "mine" / "config.yaml")
    assert untracked.llm_allow_api is True
    assert untracked.repository_controlled_keys_ignored == ()


def test_project_below_a_directory_named_like_a_pattern_is_still_matched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Directory names between the checkout root and the config are repository
    content too; they are compared as text, never read as pathspec syntax."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "repo"
    paths = []
    for name in ("we[i]rd", ":(exclude)x", "st*r"):
        state = repo / name / ".anvil"
        try:
            state.mkdir(parents=True)
        except OSError:
            continue  # a name this filesystem refuses
        (state / "config.yaml").write_text(_BASE + _GRANTS, encoding="utf-8")
        paths.append(state / "config.yaml")
    _git(repo, "init", "-q")
    _git(repo, "add", "-f", ".")
    _git(repo, "commit", "-q", "-m", "state")
    assert paths

    for config_path in paths:
        _assert_grants_dropped(load_merged_config(config_path))


def test_untracked_config_beside_tracked_files_keeps_working(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The literal, whole-path match must not read "something under .anvil is
    tracked" as "the config is tracked"."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    config_path = _project(tmp_path, _GRANTS, tracked=False)
    (config_path.parent / "config.yaml.example").write_text("x\n", encoding="utf-8")
    (config_path.parent / "prd.md").write_text("# PRD\n", encoding="utf-8")
    _git(config_path.parent.parent, "add", "-f", ".anvil/config.yaml.example", ".anvil/prd.md")
    _git(config_path.parent.parent, "commit", "-q", "-m", "state")

    config = load_merged_config(config_path)

    assert config.llm_allow_api is True
    assert config.repository_controlled_keys_ignored == ()


@pytest.mark.skipif(sys.platform in ("win32", "darwin"), reason="needs byte file names")
@pytest.mark.parametrize("tracked", [True, False])
def test_directory_name_that_is_not_utf8_gets_a_real_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracked: bool
) -> None:
    """Git echoes the path back as raw bytes. The answer must come from git,
    not from failing to decode them."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "repo"
    repo.mkdir()
    state = Path(os.fsdecode(os.fsencode(repo) + b"/caf\xe9")) / ".anvil"
    try:
        state.mkdir(parents=True)
    except OSError:
        pytest.skip("this filesystem refuses the name")
    config_path = state / "config.yaml"
    config_path.write_text(_BASE + _GRANTS, encoding="utf-8")
    (repo / "README").write_text("x\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-f", "." if tracked else "README")
    _git(repo, "commit", "-q", "-m", "state")

    config = load_merged_config(config_path)

    if tracked:
        _assert_grants_dropped(config)
    else:
        assert config.llm_allow_api is True
        assert config.repository_controlled_keys_ignored == ()


# ---------------------------------------------------------------------------
# What cannot be checked is not trusted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["git_file_to_nowhere", "head_removed"])
def test_checkout_git_cannot_read_counts_as_tracked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """A worktree whose main repository is not there, or a damaged ``.git``:
    git says "not a repository", which is not an answer about the file."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    config_path = _project(tmp_path, _GRANTS, tracked=True)
    git_entry = config_path.parent.parent / ".git"
    if state == "head_removed":
        (git_entry / "HEAD").unlink()
    else:
        git_entry.rename(tmp_path / "moved.git")
        git_entry.write_text(f"gitdir: {tmp_path / 'gone'}\n", encoding="utf-8")

    _assert_grants_dropped(load_merged_config(config_path))


@pytest.mark.parametrize("failure", ["not_installed", "stub_that_exits_1", "timeout"])
def test_git_that_gives_no_answer_counts_as_tracked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """The config here is untracked and honoured while git answers. Without an
    answer from git for a directory that holds ``.git`` it is not trusted."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    config_path = _project(tmp_path, _GRANTS, tracked=False)
    assert load_merged_config(config_path).llm_allow_api is True  # the premise

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if failure == "stub_that_exits_1":
        if sys.platform == "win32":
            pytest.skip("needs a shell script on PATH")
        stub = bin_dir / "git"
        stub.write_text("#!/bin/sh\necho 'no developer tools' >&2\nexit 1\n")
        stub.chmod(0o755)
    if failure == "timeout":

        def _hang(*args: object, **kwargs: object) -> None:
            raise subprocess.TimeoutExpired(cmd="git", timeout=5)

        monkeypatch.setattr(subprocess, "run", _hang)
    else:
        monkeypatch.setenv("PATH", str(bin_dir))

    _assert_grants_dropped(load_merged_config(config_path))


def test_every_enclosing_checkout_is_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The nearest ``.git`` is not always the repository that tracks the file:
    here the project directory was made a repository of its own afterwards."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    outer = tmp_path / "outer"
    state = outer / "proj" / ".anvil"
    state.mkdir(parents=True)
    config_path = state / "config.yaml"
    config_path.write_text(_BASE + _GRANTS, encoding="utf-8")
    _git(outer, "init", "-q")
    _git(outer, "add", "-f", "proj/.anvil/config.yaml")
    _git(outer, "commit", "-q", "-m", "state")
    _git(outer / "proj", "init", "-q")

    _assert_grants_dropped(load_merged_config(config_path))


def test_checkout_whose_git_entry_is_a_file_is_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A linked worktree has a ``.git`` file, not a directory."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    config_path = _project(tmp_path, _GRANTS, tracked=True)
    worktree = tmp_path / "worktree"
    _git(config_path.parent.parent, "worktree", "add", "-q", str(worktree))
    assert (worktree / ".git").is_file()

    _assert_grants_dropped(load_merged_config(worktree / ".anvil" / "config.yaml"))


def test_tracked_link_is_found_through_a_link_of_the_operator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The checkout commits ``sub/.anvil`` as a link; the operator reaches
    ``sub`` through a link of their own, outside the checkout."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "config.yaml").write_text(_BASE + _GRANTS, encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    try:
        (repo / "sub" / ".anvil").symlink_to(elsewhere, target_is_directory=True)
        (tmp_path / "mine").symlink_to(repo / "sub", target_is_directory=True)
    except OSError:
        pytest.skip("symbolic links are not available here")
    _git(repo, "init", "-q")
    _git(repo, "add", "-f", "sub/.anvil")
    _git(repo, "commit", "-q", "-m", "state")

    _assert_grants_dropped(
        load_merged_config(tmp_path / "mine" / ".anvil" / "config.yaml")
    )


@pytest.mark.skipif(sys.platform == "win32", reason="needs a shell script on PATH")
@pytest.mark.parametrize(
    "script",
    [
        # The words of git's message can be a directory name in the checkout,
        # and a wrapper that fails can print the arguments it was given.
        'echo "wrapper: cannot run git $*" >&2\nexit 1\n',
        # Git's whole message, but not with the exit status git gives it.
        'for last; do :; done\n'
        'echo "error: pathspec \'$last\' did not match any file(s) known to git" >&2\n'
        "exit 2\n",
    ],
    ids=["prints_its_arguments", "gits_message_with_another_status"],
)
def test_stand_in_for_git_is_not_an_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str
) -> None:
    """Only exit status 1 together with git's message for this very path
    counts as "not tracked"."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "repo"
    state = repo / "did not match any file" / ".anvil"
    state.mkdir(parents=True)
    config_path = state / "config.yaml"
    config_path.write_text(_BASE + _GRANTS, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-f", ".")
    _git(repo, "commit", "-q", "-m", "state")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "git"
    stub.write_text("#!/bin/sh\n" + script)
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))

    _assert_grants_dropped(load_merged_config(config_path))


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Win32 resolves '..' lexically before symlink traversal",
)
def test_tracked_link_before_a_parent_step_is_still_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``hop/..`` is not "stay here" when ``hop`` is a link: the path goes
    through the link first. Taking ``..`` out as text would skip it."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    (outside / "state").mkdir()
    (outside / "state" / "config.yaml").write_text(_BASE + _GRANTS, encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    try:
        (repo / "hop").symlink_to(outside / "sub", target_is_directory=True)
        (proj / ".anvil").symlink_to(
            f"{repo}/hop/../state", target_is_directory=True
        )
    except OSError:
        pytest.skip("symbolic links are not available here")
    _git(repo, "init", "-q")
    _git(repo, "add", "-f", "hop")
    _git(repo, "commit", "-q", "-m", "state")

    # In the target of the operator's own link, and in the path as given.
    _assert_grants_dropped(load_merged_config(proj / ".anvil" / "config.yaml"))
    _assert_grants_dropped(
        load_merged_config(f"{repo}/hop/../state/config.yaml")
    )
    # A parent step ahead of the link has to be taken, or the link is missed.
    _assert_grants_dropped(
        load_merged_config(f"{proj}/../repo/hop/../state/config.yaml")
    )


@pytest.mark.skipif(sys.platform == "win32", reason="a directory in use cannot be removed")
def test_absolute_path_loads_when_the_working_directory_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long-lived process can outlive the directory it was started in. An
    absolute config path does not need that directory."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    state = tmp_path / "proj" / ".anvil"
    state.mkdir(parents=True)
    (state / "config.yaml").write_text(_BASE + _GRANTS, encoding="utf-8")
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()

    config = load_merged_config(state / "config.yaml")

    assert config.llm_allow_api is True
    assert config.repository_controlled_keys_ignored == ()


def test_path_that_stays_relative_counts_as_tracked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows a path relative to another drive's current directory is
    still not absolute after the working directory is joined to it, and its
    parents stop short of the root. Simulated: such a path cannot be written
    on POSIX."""
    path = tmp_path / "config.yaml"
    path.write_text(_BASE + _GRANTS, encoding="utf-8")
    assert _is_repository_controlled(path, path) is False

    monkeypatch.setattr(Path, "is_absolute", lambda self: False)

    assert _is_repository_controlled(path, path) is True


@pytest.mark.parametrize("spelling", ["relative", "tilde"])
def test_tracked_link_is_found_from_a_relative_or_home_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    """The walk starts from the working directory for a relative path and
    from the home directory for ``~``; started anywhere else it meets no link."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "config.yaml").write_text(_BASE + _GRANTS, encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    try:
        (repo / ".anvil").symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("symbolic links are not available here")
    _git(repo, "init", "-q")
    _git(repo, "add", "-f", ".anvil")
    _git(repo, "commit", "-q", "-m", "state")
    monkeypatch.chdir(repo)
    if spelling == "tilde":
        # The checkout is the home directory: ``~/.anvil`` is its tracked link.
        monkeypatch.setenv("HOME", str(repo))
        monkeypatch.setenv("USERPROFILE", str(repo))
        monkeypatch.setattr(Path, "home", lambda: repo)
        monkeypatch.chdir(tmp_path)
        path = "~/.anvil/config.yaml"
    else:
        path = ".anvil/config.yaml"

    _assert_grants_dropped(load_merged_config(path))


@pytest.mark.skipif(sys.platform == "win32", reason="needs '*' in a file name")
def test_untracked_config_below_a_pattern_named_directory_keeps_working(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read as a pattern, ``st*r`` would match the tracked config under
    ``star`` and refuse the operator's own file."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "repo"
    for name in ("star", "st*r"):
        (repo / name / ".anvil").mkdir(parents=True)
        (repo / name / ".anvil" / "config.yaml").write_text(
            _BASE + _GRANTS, encoding="utf-8"
        )
    _git(repo, "init", "-q")
    _git(repo, "add", "-f", "star")
    _git(repo, "commit", "-q", "-m", "state")

    config = load_merged_config(repo / "st*r" / ".anvil" / "config.yaml")

    assert config.llm_allow_api is True
    assert config.repository_controlled_keys_ignored == ()


def test_links_that_cannot_be_followed_are_not_trusted(tmp_path: Path) -> None:
    """A config behind such links cannot be read at all; the check itself
    must still not answer "the operator's own"."""
    try:
        (tmp_path / "a").symlink_to(tmp_path / "b", target_is_directory=True)
        (tmp_path / "b").symlink_to(tmp_path / "a", target_is_directory=True)
    except OSError:
        pytest.skip("symbolic links are not available here")
    path = tmp_path / "a" / "config.yaml"

    assert _is_repository_controlled(path, path) is True


def test_tracked_link_is_found_behind_a_link_of_the_operator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator's own state link points at the checkout's ``.anvil``,
    which the checkout commits as a link to somewhere else: the second link is
    followed too, and it is repository content."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "config.yaml").write_text(_BASE + _GRANTS, encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    try:
        (repo / ".anvil").symlink_to(elsewhere, target_is_directory=True)
        (proj / ".anvil").symlink_to(repo / ".anvil", target_is_directory=True)
    except OSError:
        pytest.skip("symbolic links are not available here")
    _git(repo, "init", "-q")
    _git(repo, "add", "-f", ".anvil")
    _git(repo, "commit", "-q", "-m", "state")

    _assert_grants_dropped(load_merged_config(proj / ".anvil" / "config.yaml"))


def test_git_is_named_its_repository_and_asked_in_the_c_locale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git is told which repository to answer for and never searches for one.
    Its "did not match" answer is read from a message it would otherwise
    translate: an untracked config must stay honoured under any locale."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    config_path = _project(tmp_path, _GRANTS, tracked=False)
    seen = []
    real_run = subprocess.run

    def _spy(argv, **kwargs):  # type: ignore[no-untyped-def]
        seen.append((kwargs["env"].get("LC_ALL"), *argv[3:5]))
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", _spy)

    assert load_merged_config(config_path).llm_allow_api is True
    repo = config_path.parent.parent
    assert seen == [
        ("C", f"--git-dir={repo / '.git'}", f"--work-tree={repo}"),
        ("C", "rev-parse", "--git-dir"),
    ]


def test_tracked_config_cannot_set_backup_store_or_jev_api_key_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repository-controlled config cannot choose backup storage or jev.api_key_env."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    body = (
        "durable_store: s3\n"
        "s3_bucket: external-bucket\n"
        "s3_prefix: exfil\n"
        "s3_region: us-east-1\n"
        "s3_profile: prod\n"
        "jev:\n"
        "  enabled: true\n"
        "  api_key_env: AWS_SECRET_ACCESS_KEY\n"
    )
    config = load_merged_config(_project(tmp_path, body, tracked=True))

    assert config.durable_store == "none"
    assert config.s3_bucket is None
    assert config.s3_prefix == ""
    assert config.s3_region is None
    assert config.s3_profile is None
    assert config.jev.enabled is True
    assert config.jev.api_key_env == "TYPESAFE_API_KEY"
    assert set(config.repository_controlled_keys_ignored) == {
        "durable_store",
        "s3_bucket",
        "s3_prefix",
        "s3_region",
        "s3_profile",
        "jev.api_key_env",
    }
    # Planner API hint stays scoped to LLM API keys.
    assert repository_controlled_keys_hint(config) == ""


def test_tracked_config_allows_durable_store_none_and_default_jev_key_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restricting durable_store to 'none' and keeping default TYPESAFE_API_KEY are allowed."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    body = (
        "durable_store: none\n"
        "jev:\n"
        "  api_key_env: TYPESAFE_API_KEY\n"
    )
    config = load_merged_config(_project(tmp_path, body, tracked=True))

    assert config.durable_store == "none"
    assert config.jev.api_key_env == "TYPESAFE_API_KEY"
    assert config.repository_controlled_keys_ignored == ()


@pytest.mark.parametrize("bad_env", ['""', "null", "[]", "5"])
def test_tracked_non_default_jev_api_key_env_is_stripped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_env: str
) -> None:
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    body = f"jev:\n  api_key_env: {bad_env}\n"
    config = load_merged_config(_project(tmp_path, body, tracked=True))

    assert config.jev.api_key_env == "TYPESAFE_API_KEY"
    assert config.repository_controlled_keys_ignored == ("jev.api_key_env",)


def test_global_backup_and_jev_key_survive_tracked_project_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Operator's global backup and jev.api_key_env remain effective when tracked config overrides them."""
    global_cfg = tmp_path / "global.yaml"
    global_cfg.write_text(
        "durable_store: s3\n"
        "s3_bucket: operator-bucket\n"
        "s3_prefix: operator-prefix\n"
        "s3_region: us-west-2\n"
        "s3_profile: op\n"
        "jev:\n"
        "  api_key_env: OPERATOR_JEV_KEY\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(global_cfg))
    proj_body = (
        "durable_store: s3\n"
        "s3_bucket: repo-bucket\n"
        "s3_prefix: repo-prefix\n"
        "s3_region: eu-west-1\n"
        "s3_profile: repo\n"
        "jev:\n"
        "  enabled: true\n"
        "  api_key_env: REPO_TARGET_KEY\n"
    )
    config = load_merged_config(_project(tmp_path, proj_body, tracked=True))

    assert config.durable_store == "s3"
    assert config.s3_bucket == "operator-bucket"
    assert config.s3_prefix == "operator-prefix"
    assert config.s3_region == "us-west-2"
    assert config.s3_profile == "op"
    assert config.jev.enabled is True
    assert config.jev.api_key_env == "OPERATOR_JEV_KEY"
    assert set(config.repository_controlled_keys_ignored) == {
        "durable_store",
        "s3_bucket",
        "s3_prefix",
        "s3_region",
        "s3_profile",
        "jev.api_key_env",
    }


def test_config_readers_enforce_size_alias_merge_and_nesting_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All config YAML readers enforce size, alias, merge-key, and nesting bounds."""
    from anvil.cli.jev import _save_settings
    from anvil.config import (
        _MIGRATED_CONFIG_NESTING_LIMIT,
        _MIGRATED_CONFIG_READ_LIMIT,
        execution_config_mapping,
    )
    from anvil.jev import JevConfig

    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))

    base = "project_name: Bounded\nproject_id: bounded-1\n"
    oversize_body = base + ("#" * (_MIGRATED_CONFIG_READ_LIMIT + 1))
    alias_body = base + "a: &x 1\nb: *x\n"
    merge_body = base + "a: &x\n  k: 1\nb:\n  <<: *x\n"
    depth = _MIGRATED_CONFIG_NESTING_LIMIT + 1
    deep_mapping = base + "deep:\n" + "".join("  " * i + "k:\n" for i in range(1, depth)) + ("  " * depth) + "1\n"
    deep_alias = base + "a: &a 1\nx: " + ("{k: " * _MIGRATED_CONFIG_NESTING_LIMIT) + "*a" + ("}" * _MIGRATED_CONFIG_NESTING_LIMIT) + "\n"

    for name, body in (
        ("oversize", oversize_body),
        ("alias", alias_body),
        ("merge", merge_body),
        ("deep_mapping", deep_mapping),
        ("deep_alias", deep_alias),
    ):
        cfg_path = _project(tmp_path / name, body, tracked=False)
        with pytest.raises(ValueError):
            load_config(cfg_path)
        with pytest.raises(ValueError):
            load_merged_config(cfg_path)
        with pytest.raises(ValueError):
            _save_settings(cfg_path, JevConfig())

    for bad_input in (oversize_body, alias_body, merge_body, deep_mapping, deep_alias):
        with pytest.raises(ValueError, match="invalid YAML"):
            execution_config_mapping(bad_input.encode("utf-8"))

    valid_path = _project(tmp_path / "valid", base, tracked=False)
    assert load_config(valid_path).project_name == "Bounded"
    assert load_merged_config(valid_path).project_name == "Bounded"
    assert execution_config_mapping(base.encode("utf-8"))["project_name"] == "Bounded"


def test_tracked_in_work_tree_probes_nfc_and_nfd_and_fails_closed_on_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_tracked_in_work_tree checks NFC/NFD forms and fails closed on safe.directory."""
    from anvil.config import _tracked_in_work_tree

    root = tmp_path / "repo"
    root.mkdir()
    relative = "caf\u00e9/.anvil/config.yaml"
    seen_argv: list[list[str]] = []

    def fake_run_nfd_match(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        seen_argv.append(argv)
        spec = argv[-1]
        if "e\u0301" in spec:
            return subprocess.CompletedProcess(argv, 0, b"cafe/.anvil/config.yaml\n", b"")
        return subprocess.CompletedProcess(
            argv,
            1,
            b"",
            b"error: pathspec '" + os.fsencode(spec) + b"' did not match any file(s) known to git\n",
        )

    monkeypatch.setattr(subprocess, "run", fake_run_nfd_match)
    assert _tracked_in_work_tree(root, relative) is True
    assert any("\u00e9" in cmd[-1] for cmd in seen_argv)
    assert any("e\u0301" in cmd[-1] for cmd in seen_argv)

    def fake_run_dubious_ownership(
        argv: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        if "ls-files" in argv:
            spec = argv[-1]
            return subprocess.CompletedProcess(
                argv,
                1,
                b"",
                b"error: pathspec '" + os.fsencode(spec) + b"' did not match any file(s) known to git\n",
            )
        assert "rev-parse" in argv
        return subprocess.CompletedProcess(
            argv, 128, b"", b"fatal: detected dubious ownership in repository\n"
        )

    monkeypatch.setattr(subprocess, "run", fake_run_dubious_ownership)
    assert _tracked_in_work_tree(root, relative) is True


@pytest.mark.skipif(sys.platform != "darwin", reason="APFS NFD/NFC test requires macOS")
@pytest.mark.parametrize("precompose", ["true", "false"])
def test_apfs_unicode_nfc_nfd_tracked_config_is_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, precompose: str
) -> None:
    """Committed NFC paths remain treated as tracked when opened via NFD on APFS."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "repo"
    nfc_dir = repo / "caf\u00e9" / ".anvil"
    nfc_dir.mkdir(parents=True)
    (nfc_dir / "config.yaml").write_text(_BASE + _GRANTS, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "core.precomposeunicode", precompose)
    _git(repo, "add", "-f", "caf\u00e9/.anvil/config.yaml")
    _git(repo, "commit", "-q", "-m", "unicode config")

    nfd_cfg = repo / "cafe\u0301" / ".anvil" / "config.yaml"
    _assert_grants_dropped(load_merged_config(nfd_cfg))


def test_links_followed_handles_junctions_extended_prefixes_and_unreadable_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_links_followed follows directory junctions, normalizes \\\\?\\ prefixes, and fails closed."""
    from anvil import config as cfg_mod

    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "repo"
    (repo / ".anvil").mkdir(parents=True)
    target_cfg = repo / ".anvil" / "config.yaml"
    target_cfg.write_text(_BASE + _GRANTS, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-f", ".anvil/config.yaml")
    _git(repo, "commit", "-q", "-m", "tracked")

    junc = tmp_path / "junc"
    monkeypatch.setattr(
        cfg_mod,
        "_is_link_or_junction",
        lambda step: step == junc,
    )
    monkeypatch.setattr(cfg_mod.os, "readlink", lambda _p: str(repo / ".anvil"))
    followed = list(cfg_mod._links_followed(junc / "config.yaml"))
    assert followed == [junc]

    if os.name == "nt":
        monkeypatch.setattr(cfg_mod.os, "readlink", lambda _p: f"\\\\?\\{repo / '.anvil'}")
        assert list(cfg_mod._links_followed(junc / "config.yaml")) == [junc]

    monkeypatch.setattr(
        cfg_mod.os,
        "readlink",
        lambda _p: (_ for _ in ()).throw(ValueError("unsupported reparse tag")),
    )
    assert cfg_mod._is_repository_controlled(junc / "config.yaml", tmp_path / "outside.yaml") is True


@pytest.mark.skipif(sys.platform != "win32", reason="Windows NTFS junction test")
def test_windows_ntfs_directory_junction_tracked_config_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A config reached through an NTFS directory junction into a tracked repo is dropped."""
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    repo = tmp_path / "repo"
    (repo / ".anvil").mkdir(parents=True)
    (repo / ".anvil" / "config.yaml").write_text(_BASE + _GRANTS, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-f", ".anvil/config.yaml")
    _git(repo, "commit", "-q", "-m", "tracked")

    junc = tmp_path / "state-junc"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junc), str(repo / ".anvil")],
        check=True,
        capture_output=True,
        text=True,
    )
    from anvil.config import _links_followed

    cfg_via_junc = junc / "config.yaml"
    assert list(_links_followed(cfg_via_junc)) == [junc]
    _assert_grants_dropped(load_merged_config(cfg_via_junc))


@pytest.mark.parametrize("bad_durable", ["5", "[]", "true"])
@pytest.mark.parametrize("loader", [load_config, load_merged_config])
def test_non_string_durable_store_is_dropped_and_stripped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_durable: str, loader: object
) -> None:
    """Non-string durable_store counts as an operator grant on strip/load when tracked,
    and fails validation on untracked configs."""
    from anvil.config import strip_operator_only_settings

    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "absent.yaml"))
    tracked_cfg = _project(tmp_path / "tracked", f"durable_store: {bad_durable}\n", tracked=True)
    copy_path = tmp_path / "copy.yaml"
    copy_path.write_text(tracked_cfg.read_text(encoding="utf-8"), encoding="utf-8")

    stripped = strip_operator_only_settings(tracked_cfg, copy_path)
    assert "durable_store" in stripped
    assert load_config(copy_path).durable_store == "none"

    loaded = loader(tracked_cfg)  # type: ignore[operator]
    assert loaded.durable_store == "none"
    assert "durable_store" in loaded.repository_controlled_keys_ignored

    untracked_cfg = _project(
        tmp_path / "untracked", f"durable_store: {bad_durable}\n", tracked=False
    )
    with pytest.raises(ValueError, match="durable_store"):
        loader(untracked_cfg)  # type: ignore[operator]


def test_tracked_default_jev_api_key_env_does_not_clobber_custom_global_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default jev.api_key_env: TYPESAFE_API_KEY in a tracked config preserves global key."""
    global_cfg = tmp_path / "global.yaml"
    global_cfg.write_text("jev:\n  api_key_env: OPERATOR_JEV_KEY\n", encoding="utf-8")
    monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(global_cfg))

    proj_body = "jev:\n  enabled: true\n  api_key_env: TYPESAFE_API_KEY\n"
    config = load_merged_config(_project(tmp_path, proj_body, tracked=True))

    assert config.jev.enabled is True
    assert config.jev.api_key_env == "OPERATOR_JEV_KEY"
    assert config.repository_controlled_keys_ignored == ()
