"""compare_observed_files: the pure comparison behind the observed-files report
(#299) — what a branch changed against the claim's scope and the report."""

from pathlib import Path
from typing import Any

from anvil.claims.conflicts import MAX_OBSERVED_FILES_LISTED, compare_observed_files


def _findings(
    observed: list[str], expected: list[str], reported: list[str]
) -> dict[str, Any]:
    """The three finding lists, after checking every count is its list's."""
    report: dict[str, Any] = compare_observed_files(observed, expected, reported)
    assert report.pop("files") == observed
    assert report.pop("files_count") == len(observed)
    lists = {name: report[name] for name in report if not name.endswith("_count")}
    if reported:  # with nothing reported one count deliberately outruns its list
        assert all(report[f"{name}_count"] == len(lists[name]) for name in lists)
    return lists


def test_change_inside_scope_and_fully_reported_finds_nothing() -> None:
    assert _findings(
        ["src/a.py", "src/b.py"], ["src/a.py", "src/b.py", "src/c.py"],
        ["src/b.py", "src/a.py"],
    ) == {"outside_scope": [], "reported_not_changed": [], "changed_not_reported": []}


def test_file_outside_the_declared_scope_is_drift() -> None:
    lists = _findings(
        ["docs/extra.md", "src/a.py"], ["src/a.py"], ["docs/extra.md", "src/a.py"]
    )
    assert lists["outside_scope"] == ["docs/extra.md"]


def test_empty_scope_means_unknown_not_covers_nothing() -> None:
    """The claim-guard rule: no declared scope reports no drift at all."""
    lists = _findings(["docs/extra.md", "src/a.py"], [], ["docs/extra.md", "src/a.py"])
    assert lists["outside_scope"] == []


def test_report_and_diff_disagree_in_both_directions() -> None:
    lists = _findings(
        ["src/a.py", "src/b.py"], [], ["src/a.py", "src/ghost.py", "src/ghost.py"]
    )
    assert lists["reported_not_changed"] == ["src/ghost.py"]  # once, not per mention
    assert lists["changed_not_reported"] == ["src/b.py"]


def test_nothing_reported_is_a_count_not_a_list_of_every_file() -> None:
    report = compare_observed_files(["src/a.py", "src/b.py"], [], [])
    assert report["changed_not_reported"] == []
    assert report["changed_not_reported_count"] == 2
    assert report["reported_not_changed_count"] == 0


def test_paths_match_as_the_overlap_gates_match_them() -> None:
    """Relative spelling, separators and case are the gates' identity, so a
    scope or a report written differently from git's name is still the file."""
    lists = _findings(
        ["src/a.py", "src/b.py", "src/c.py"],
        ["./src/A.py", "src\\b.py", "lib/../src/c.py"],
        ["./src/a.py", "SRC/B.PY", "src/./c.py"],
    )
    assert lists == {
        "outside_scope": [], "reported_not_changed": [], "changed_not_reported": [],
    }


def test_directory_or_pattern_in_scope_covers_only_itself() -> None:
    """No gate reads an entry as a directory or a glob, and neither does this."""
    lists = _findings(["src/a.py"], ["src/", "src", "src/*.py"], ["src/a.py"])
    assert lists["outside_scope"] == ["src/a.py"]


def test_names_the_portable_path_rules_reject_are_compared_as_written() -> None:
    """Git may name anything, and a report is free text: neither may raise."""
    observed = ["aux.c", "what?.txt", "trailing. /x"]
    lists = _findings(observed, ["src/a.py"], ["what?.txt", "/abs/aux.c", "../up.py", ""])
    assert lists["outside_scope"] == observed
    assert lists["changed_not_reported"] == ["aux.c", "trailing. /x"]
    assert lists["reported_not_changed"] == ["/abs/aux.c", "../up.py", ""]


def test_each_list_is_capped_and_its_count_is_not() -> None:
    total = MAX_OBSERVED_FILES_LISTED + 50
    observed = [f"src/f{index:04}.py" for index in range(total)]
    reported = [f"gone/f{index:04}.py" for index in range(total)]
    report = compare_observed_files(observed, ["only/this.py"], reported)
    for name in ("files", "outside_scope", "reported_not_changed", "changed_not_reported"):
        assert len(report[name]) == MAX_OBSERVED_FILES_LISTED, name  # type: ignore[arg-type]
        assert report[f"{name}_count"] == total, name
    assert report["files"] == observed[:MAX_OBSERVED_FILES_LISTED]


def _git_cmd(cwd: Path, *args: str) -> None:
    import subprocess

    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _setup_git_project(root: Path, monkeypatch: Any) -> Path:
    """Create a real git repo with main branch, approved PRD, and ready T001."""
    from typer.testing import CliRunner

    from anvil.cli import app
    from anvil.cli._helpers import _resolve_state_dir

    _git_cmd(root, "init", "-b", "main")
    _git_cmd(root, "config", "user.email", "tests@example.invalid")
    _git_cmd(root, "config", "user.name", "Anvil Tests")
    (root / "README.md").write_text("init\n", encoding="utf-8")
    (root / ".gitignore").write_text(".anvil/\n", encoding="utf-8")
    _git_cmd(root, "add", "README.md", ".gitignore")
    _git_cmd(root, "commit", "-m", "initial")

    runner = CliRunner()
    monkeypatch.chdir(root)
    assert runner.invoke(app, ["init", "--name", "ObsTest"]).exit_code == 0
    state_dir = _resolve_state_dir(root)
    (state_dir / "prd.md").write_text(
        "# PRD\n\n"
        "## Summary\n\nObserved files persistence test.\n\n"
        "## Goals\n\n- Persist observed files.\n\n"
        "## Requirements\n\n- R001: Capture observed files on submit.\n\n"
        "## Features\n\n### F001: Observed files\n\n**Requirements:** R001\n\n"
        "## Tasks\n\n### T001: Capture observed files\n\n"
        "**Feature:** F001\n"
        "**Likely files:** src/a.py\n\n"
        "Task body.\n\n"
        "**Acceptance criteria:**\n\n- Observed files persisted.\n\n"
        "**Verification:**\n\n- `echo ok`\n",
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
        res = runner.invoke(app, cmd)
        assert res.exit_code == 0, f"{cmd}: {res.output}"
    return state_dir


def test_cli_submit_persists_observed_files_and_show_surfaces_them(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Real-git `anvil submit` persists `observed_files` on row and event,
    and `anvil show` displays them in human and JSON output (#299)."""
    import json

    from typer.testing import CliRunner

    from anvil.cli import app
    from anvil.cli._helpers import _open_backend

    state_dir = _setup_git_project(tmp_path, monkeypatch)
    runner = CliRunner()
    _git_cmd(tmp_path, "checkout", "-b", "agent/t001")
    claim_res = runner.invoke(app, ["claim", "T001", "--actor", "agent-a", "--json"])
    assert claim_res.exit_code == 0, claim_res.output

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "extra.py").write_text("b = 2\n", encoding="utf-8")
    _git_cmd(tmp_path, "add", "src/a.py", "extra.py")
    _git_cmd(tmp_path, "commit", "-m", "work on t001")

    sub_res = runner.invoke(
        app,
        [
            "submit",
            "T001",
            "--actor",
            "agent-a",
            "--commands",
            "echo ok",
            "--files-changed",
            "src/a.py",
            "--json",
        ],
    )
    assert sub_res.exit_code == 0, sub_res.output
    sub_data = json.loads(sub_res.stdout)["data"]
    assert sub_data["observed_files"]["files"] == ["extra.py", "src/a.py"]

    events = [
        json.loads(line)
        for line in (state_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    submitted = [ev for ev in events if ev["action"] == "evidence.submitted"]
    assert len(submitted) == 1
    assert submitted[0]["payload_json"]["observed_files"] == ["extra.py", "src/a.py"]

    backend = _open_backend(state_dir)
    try:
        ev = backend.get_latest_evidence("T001")
        assert ev is not None
        assert ev.observed_files == ["extra.py", "src/a.py"]
    finally:
        backend.close()

    show_json = runner.invoke(app, ["show", "T001", "--json"])
    assert show_json.exit_code == 0, show_json.output
    assert json.loads(show_json.stdout)["data"]["observed_files"] == [
        "extra.py",
        "src/a.py",
    ]

    show_human = runner.invoke(app, ["show", "T001"])
    assert show_human.exit_code == 0, show_human.output
    assert "Observed Files" in show_human.stdout
    assert "extra.py" in show_human.stdout
    assert "src/a.py" in show_human.stdout


def test_cli_submit_when_git_observation_skipped_leaves_observed_files_none(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """When observation is skipped (non-git dir), `observed_files` is omitted
    from the event payload and stays `None` on the evidence row (#299)."""
    import json

    from typer.testing import CliRunner

    from anvil.cli import app
    from anvil.cli._helpers import _open_backend, _resolve_state_dir

    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    assert runner.invoke(app, ["init", "--name", "NoGitTest"]).exit_code == 0
    state_dir = _resolve_state_dir(tmp_path)
    (state_dir / "prd.md").write_text(
        "# PRD\n\n"
        "## Summary\n\nSkip observation test.\n\n"
        "## Goals\n\n- Skip.\n\n"
        "## Requirements\n\n- R001: Works without git.\n\n"
        "## Features\n\n### F001: F\n\n**Requirements:** R001\n\n"
        "## Tasks\n\n### T001: T\n\n**Feature:** F001\n\nBody.\n\n"
        "**Acceptance criteria:**\n\n- Ok.\n\n**Verification:**\n\n- `echo ok`\n",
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
        assert runner.invoke(app, cmd).exit_code == 0

    assert runner.invoke(app, ["claim", "T001", "--actor", "agent-a"]).exit_code == 0
    sub_res = runner.invoke(
        app,
        [
            "submit",
            "T001",
            "--actor",
            "agent-a",
            "--commands",
            "echo ok",
            "--files-changed",
            "src/a.py",
            "--json",
        ],
    )
    assert sub_res.exit_code == 0, sub_res.output
    assert "skipped" in json.loads(sub_res.stdout)["data"]["observed_files"]

    events = [
        json.loads(line)
        for line in (state_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    submitted = [ev for ev in events if ev["action"] == "evidence.submitted"]
    assert len(submitted) == 1
    assert "observed_files" not in submitted[0]["payload_json"]

    backend = _open_backend(state_dir)
    try:
        ev = backend.get_latest_evidence("T001")
        assert ev is not None
        assert ev.observed_files is None
    finally:
        backend.close()

    show_json = runner.invoke(app, ["show", "T001", "--json"])
    assert show_json.exit_code == 0
    assert json.loads(show_json.stdout)["data"]["observed_files"] is None
    show_human = runner.invoke(app, ["show", "T001"])
    assert show_human.exit_code == 0
    assert "Observed Files" not in show_human.stdout


def test_mcp_submit_persists_observed_files(tmp_path: Path, monkeypatch: Any) -> None:
    """MCP `submit_completion_evidence` persists `observed_files` on row/event
    and returns them in `EvidenceResponse` (#299)."""
    import asyncio
    import json

    from fastmcp import Client

    from anvil.cli._helpers import _open_backend
    from anvil.mcp_server import mcp

    state_dir = _setup_git_project(tmp_path, monkeypatch)
    _git_cmd(tmp_path, "checkout", "-b", "agent/t001-mcp")

    async def claim_task() -> Any:
        async with Client(mcp) as client:
            res = await client.call_tool(
                "claim_task",
                {"task_id": "T001", "claimed_by": "agent-mcp", "cwd": str(tmp_path)},
            )
            return res.structured_content

    asyncio.run(claim_task())

    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "a.py").write_text("mcp = 1\n", encoding="utf-8")
    _git_cmd(tmp_path, "add", "src/a.py")
    _git_cmd(tmp_path, "commit", "-m", "mcp commit")

    async def submit_task() -> Any:
        async with Client(mcp) as client:
            res = await client.call_tool(
                "submit_completion_evidence",
                {
                    "task_id": "T001",
                    "actor": "agent-mcp",
                    "commands_run": ["echo ok"],
                    "files_changed": ["src/a.py"],
                    "cwd": str(tmp_path),
                },
            )
            return res.structured_content

    resp = asyncio.run(submit_task())
    assert resp["observed_files"] == ["src/a.py"]

    events = [
        json.loads(line)
        for line in (state_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    submitted = [ev for ev in events if ev["action"] == "evidence.submitted"]
    assert submitted[0]["payload_json"]["observed_files"] == ["src/a.py"]

    backend = _open_backend(state_dir)
    try:
        ev = backend.get_latest_evidence("T001")
        assert ev is not None
        assert ev.observed_files == ["src/a.py"]
    finally:
        backend.close()


def test_mcp_submit_when_git_observation_skipped_leaves_observed_files_none(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """MCP `submit_completion_evidence` skips observation gracefully in non-git dirs."""
    import asyncio
    import json

    from fastmcp import Client
    from typer.testing import CliRunner

    from anvil.cli import app
    from anvil.cli._helpers import _open_backend, _resolve_state_dir
    from anvil.mcp_server import mcp

    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    assert runner.invoke(app, ["init", "--name", "McpNoGitTest"]).exit_code == 0
    state_dir = _resolve_state_dir(tmp_path)
    (state_dir / "prd.md").write_text(
        "# PRD\n\n"
        "## Summary\n\nMCP skip observation test.\n\n"
        "## Goals\n\n- Skip.\n\n"
        "## Requirements\n\n- R001: Works without git.\n\n"
        "## Features\n\n### F001: F\n\n**Requirements:** R001\n\n"
        "## Tasks\n\n### T001: T\n\n**Feature:** F001\n\nBody.\n\n"
        "**Acceptance criteria:**\n\n- Ok.\n\n**Verification:**\n\n- `echo ok`\n",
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
        assert runner.invoke(app, cmd).exit_code == 0

    assert runner.invoke(app, ["claim", "T001", "--actor", "agent-mcp"]).exit_code == 0

    from anvil.cli import packet_apply as packet_apply_mod

    observed_calls: list[dict[str, Any]] = []
    real_observe = packet_apply_mod._observed_files_block

    def _spy_observe(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = real_observe(*args, **kwargs)
        observed_calls.append(result)
        return result

    monkeypatch.setattr(packet_apply_mod, "_observed_files_block", _spy_observe)

    async def submit_task() -> Any:
        async with Client(mcp) as client:
            res = await client.call_tool(
                "submit_completion_evidence",
                {
                    "task_id": "T001",
                    "actor": "agent-mcp",
                    "commands_run": ["echo ok"],
                    "files_changed": ["src/a.py"],
                    "cwd": str(tmp_path),
                },
            )
            return res.structured_content

    resp = asyncio.run(submit_task())
    assert len(observed_calls) == 1
    assert "skipped" in observed_calls[0]
    assert resp["observed_files"] is None

    events = [
        json.loads(line)
        for line in (state_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    submitted = [ev for ev in events if ev["action"] == "evidence.submitted"]
    assert len(submitted) == 1
    assert "observed_files" not in submitted[0]["payload_json"]

    backend = _open_backend(state_dir)
    try:
        ev = backend.get_latest_evidence("T001")
        assert ev is not None
        assert ev.observed_files is None
    finally:
        backend.close()
