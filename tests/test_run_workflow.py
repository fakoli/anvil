"""T003 — sequential `anvil run-workflow` runner.

Engine-level tests drive the runner against a real backend (one Evidence row
per applied step; needs-ordering; on_fail:reopen). CLI tests cover `--help`, the
missing-file path, and a full end-to-end run via the Typer app.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from anvil.cli import app
from anvil.state.models import TaskStatus
from anvil.workflows.parse import parse_workflow
from anvil.workflows.runner import StepOutcome, WorkflowRunError, run_workflow
from anvil.workflows.tasks import is_workflow_task

runner = CliRunner()

_SEQ = """
name: seq
steps:
  - id: a
    run: "do a"
  - id: b
    needs: [a]
    run: "do b"
"""


def _all_pass(step):  # type: ignore[no-untyped-def]
    return StepOutcome(success=True, commands_run=[f"ran {step.id}"])


# --------------------------------------------------------------------------- #
# Engine-level
# --------------------------------------------------------------------------- #


def test_run_only_workflow_applies_each_step_with_one_evidence_row(
    approved_backend, frozen_clock
):  # type: ignore[no-untyped-def]
    wf = parse_workflow(_SEQ)
    records = run_workflow(
        approved_backend, wf, executor=_all_pass, actor="runner", clock=frozen_clock
    )
    assert [r.step_id for r in records] == ["a", "b"]
    assert all(r.status == "applied" for r in records)
    for r in records:
        task = approved_backend.get_task(r.task_id)
        assert task.status == TaskStatus.done
        assert is_workflow_task(task)
    # exactly one evidence row per step
    ev = [e for e in approved_backend.list_evidence()]
    assert len(ev) == 2


def test_needs_ordering_is_respected(approved_backend, frozen_clock):  # type: ignore[no-untyped-def]
    # 'b' depends on 'a' but is declared first → toposort must still run a before b.
    wf = parse_workflow("""
name: ord
steps:
  - id: b
    needs: [a]
    run: "do b"
  - id: a
    run: "do a"
""")
    seen: list[str] = []

    def exec_record(step):  # type: ignore[no-untyped-def]
        seen.append(step.id)
        return StepOutcome(success=True)

    run_workflow(approved_backend, wf, executor=exec_record, actor="r", clock=frozen_clock)
    assert seen == ["a", "b"]


def test_on_fail_reopen_continues_instead_of_aborting(
    approved_backend, frozen_clock
):  # type: ignore[no-untyped-def]
    wf = parse_workflow("""
name: rf
steps:
  - id: flaky
    run: "do flaky"
    on_fail: reopen
  - id: after
    run: "do after"
""")

    def exec_fail_first(step):  # type: ignore[no-untyped-def]
        return StepOutcome(success=step.id != "flaky")

    records = run_workflow(
        approved_backend, wf, executor=exec_fail_first, actor="r", clock=frozen_clock
    )
    by_id = {r.step_id: r for r in records}
    assert by_id["flaky"].status == "reopened"  # did not abort
    assert by_id["after"].status == "applied"  # run continued
    # the reopened task is back to ready, not done
    assert approved_backend.get_task(by_id["flaky"].task_id).status == TaskStatus.ready


def test_failure_without_reopen_aborts(approved_backend, frozen_clock):  # type: ignore[no-untyped-def]
    wf = parse_workflow("""
name: hard
steps:
  - id: boom
    run: "do boom"
""")
    try:
        run_workflow(
            approved_backend, wf,
            executor=lambda s: StepOutcome(success=False), actor="r", clock=frozen_clock,
        )
        raise AssertionError("expected WorkflowRunError")
    except WorkflowRunError:
        pass


def test_runner_threads_claim_linearization_check_before_executor(
    approved_backend, frozen_clock
):  # type: ignore[no-untyped-def]
    wf = parse_workflow(
        'name: guarded\nsteps:\n  - id: guarded\n    run: "do guarded"\n'
    )
    executed = False

    def executor(step):  # type: ignore[no-untyped-def]
        nonlocal executed
        executed = True
        return StepOutcome(success=True)

    def refuse() -> None:
        raise RuntimeError("source changed at claim linearization")

    with pytest.raises(RuntimeError, match="source changed"):
        run_workflow(
            approved_backend,
            wf,
            executor=executor,
            actor="r",
            clock=frozen_clock,
            claim_pre_log_check=refuse,
        )
    assert executed is False
    assert approved_backend.list_active_claims() == []


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def test_cli_help_lists_run_workflow():
    result = runner.invoke(app, ["run-workflow", "--help"])
    assert result.exit_code == 0
    assert "run-workflow" in result.output or "NAME" in result.output


def test_cli_missing_workflow_file_errors(tmp_path: Path):
    runner.invoke(app, ["init", "--name", "X"], catch_exceptions=False)
    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        runner.invoke(app, ["init", "--name", "X"], catch_exceptions=False)
        result = runner.invoke(app, ["run-workflow", "nope"])
        assert result.exit_code == 1
        assert "no workflow" in result.output.lower()
    finally:
        os.chdir(cwd)


@pytest.mark.parametrize("name", ["../x", "a/b", "..", "..\\x"])
def test_cli_rejects_workflow_names_that_are_paths(tmp_path: Path, name: str):
    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        runner.invoke(app, ["init", "--name", "X"], catch_exceptions=False)
        (tmp_path / "x.yaml").write_text("name: x\nsteps: []\n", encoding="utf-8")
        result = runner.invoke(app, ["run-workflow", name])
        assert result.exit_code == 1
        assert "plain name" in result.output
    finally:
        os.chdir(cwd)


def test_cli_end_to_end_runs_workflow(tmp_path: Path):
    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        runner.invoke(app, ["init", "--name", "E2E"], catch_exceptions=False)
        Path(".anvil/prd.md").write_text(
            "# Project: E2E\n\n## Summary\n\nS.\n\n## Goals\n\n- G.\n\n"
            "## Requirements\n\n- R001: r.\n",
            encoding="utf-8",
        )
        assert runner.invoke(app, ["prd", "parse"]).exit_code == 0
        assert runner.invoke(app, ["prd", "review"]).exit_code == 0
        assert runner.invoke(app, ["prd", "review", "--approve"]).exit_code == 0

        wf_dir = Path(".anvil/workflows")
        wf_dir.mkdir(parents=True)
        # proof command that passes → step applies end to end
        proof_command = f'"{sys.executable}" -c "import sys; sys.exit(0)"'
        (wf_dir / "demo.yaml").write_text(
            'name: demo\nsteps:\n  - id: check\n    run: "verify"\n'
            f"    proof:\n      - command: {json.dumps(proof_command)}\n",
            encoding="utf-8",
        )
        result = runner.invoke(app, ["run-workflow", "demo"], catch_exceptions=False)
        assert result.exit_code == 0, result.output
        assert "1 step(s) applied" in result.output
    finally:
        os.chdir(cwd)


def test_cli_refuses_workflow_claim_after_unparsed_source_drift(tmp_path: Path):
    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        runner.invoke(app, ["init", "--name", "Drift"], catch_exceptions=False)
        source_path = Path(".anvil/prd.md")
        source_path.write_text(
            "# Project: Drift\n\n## Summary\n\nS.\n\n## Goals\n\n- G.\n\n"
            "## Requirements\n\n- R001: r.\n",
            encoding="utf-8",
        )
        assert runner.invoke(app, ["prd", "parse"]).exit_code == 0
        assert runner.invoke(app, ["prd", "review"]).exit_code == 0
        assert runner.invoke(app, ["prd", "review", "--approve"]).exit_code == 0
        wf_dir = Path(".anvil/workflows")
        wf_dir.mkdir(parents=True)
        (wf_dir / "demo.yaml").write_text(
            'name: demo\nsteps:\n  - id: check\n    run: "verify"\n',
            encoding="utf-8",
        )
        source_path.write_bytes(
            source_path.read_bytes() + b"\n<!-- unparsed workflow drift -->\n"
        )
        before_events = Path(".anvil/events.jsonl").read_bytes()

        result = runner.invoke(app, ["run-workflow", "demo"])

        assert result.exit_code == 1
        assert "prd_source_unapproved" in result.output
        assert Path(".anvil/events.jsonl").read_bytes() == before_events
        with sqlite3.connect(".anvil/state.db") as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM claims WHERE status='active'"
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE id LIKE 'WT-%'"
            ).fetchone()[0] == 0
    finally:
        os.chdir(cwd)


def test_run_workflow_executes_proofs_in_anvil_root_when_invoked_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With ANVIL_ROOT set and no --cwd, step proof commands run in ANVIL_ROOT."""
    project = tmp_path / "project"
    elsewhere = tmp_path / "elsewhere"
    project.mkdir()
    elsewhere.mkdir()
    monkeypatch.setenv("ANVIL_ROOT", str(project))
    monkeypatch.chdir(elsewhere)

    assert runner.invoke(app, ["init", "--name", "E2E"], catch_exceptions=False).exit_code == 0
    (project / ".anvil" / "prd.md").write_text(
        "# Project: E2E\n\n## Summary\n\nS.\n\n## Goals\n\n- G.\n\n"
        "## Requirements\n\n- R001: r.\n",
        encoding="utf-8",
    )
    assert runner.invoke(app, ["prd", "parse"]).exit_code == 0
    assert runner.invoke(app, ["prd", "review"]).exit_code == 0
    assert runner.invoke(app, ["prd", "review", "--approve"]).exit_code == 0

    wf_dir = project / ".anvil" / "workflows"
    wf_dir.mkdir(parents=True)
    proof_command = (
        f'"{sys.executable}" -c "import os, pathlib; '
        "pathlib.Path('proof_cwd.txt').write_text(os.getcwd(), encoding='utf-8')\""
    )
    (wf_dir / "demo.yaml").write_text(
        'name: demo\nsteps:\n  - id: check\n    run: "verify"\n'
        f"    proof:\n      - command: {json.dumps(proof_command)}\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["run-workflow", "demo"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert "1 step(s) applied" in result.output
    assert Path((project / "proof_cwd.txt").read_text(encoding="utf-8")).resolve() == project.resolve()
    assert not (elsewhere / "proof_cwd.txt").exists()
