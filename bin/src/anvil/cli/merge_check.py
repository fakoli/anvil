"""``anvil merge-check`` — pre-merge freshness + merged-tree verification.

retro-opps:T006. The consumer of :mod:`anvil.git_ops.freshness`: resolves the
task's claim branch, reports how far it sits behind the integration base and
whether it textually conflicts, and — with ``--run-checks`` — builds a
throwaway detached worktree of the WOULD-BE MERGE RESULT and runs the task's
verification commands inside it, catching the semantic drift a clean textual
merge can hide.

The user's working tree and current branch are never touched: the merged tree
is materialized via ``git merge-tree --write-tree`` + ``git commit-tree``
(object-db only) and checked out into a temporary worktree under the state
dir, removed in a ``finally`` even when a check fails.

Exit contract: 0 when the branch is fresh (or the freshness probe degraded —
offline is not a failure; strict gating lives in the T007 apply knob),
1 when the branch is verifiably stale, textually conflicted, or any
merged-tree check exits non-zero.

Sibling probe: the same textual probe also runs against the branch recorded
on every other active claim (once per distinct branch), so two branches that
are each clean against the base but conflict with each other are seen while
both are still in flight. It is advisory — reported, never part of the exit
contract above, and written so that no failure inside it can reach the
primary check: what cannot be probed is listed as skipped, with a reason.

Each probed sibling also gets a second, weaker verdict: the shared surfaces
(a migrations directory, a package manifest, a lockfile) that both branches
changed since the base. Such changes can merge textually and still clash, so
they are listed for a look by hand. A file that is the same on both branch
tips is left out: it came from history the two branches share, not from two
changes. A heuristic, and advisory like the rest.

A project's ``worktree_setup`` is applied to the throwaway worktree before the
checks. A failed setup step skips the checks and exits 1; projects without
the setting see no difference.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from time import monotonic
from typing import Any

import typer

from anvil.claims.conflicts import surface_key
from anvil.cli._actor_output import safe_actor_label
from anvil.cli._helpers import _resolve_state_dir
from anvil.cli._json import JSON_OPTION, emit_success, fail, fail_with
from anvil.git_ops.freshness import (
    FreshnessReport,
    changed_files,
    check_freshness,
    differing_files,
    missing_ref_reason,
    probe_conflicts,
    resolve_base,
)
from anvil.git_ops.freshness import _run_git as _git
from anvil.naming import safe_path_component

_COMMAND = "merge-check"

# Generous per-command budget: verification commands are test suites, not
# probes. A hung command must not wedge the CLI forever.
_CHECK_TIMEOUT_SECONDS = 600

# Distinct sibling branches probed per run; the report says when this cut
# the list.
_MAX_SIBLINGS = 20

# Wall-clock budget for the whole sibling pass. Branches still unprobed when
# it runs out are reported as skipped, so the primary result always comes
# back to a caller that runs this command under its own timeout.
_SIBLING_BUDGET_SECONDS = 60

# Paths printed per list in text mode, and surfaces per sibling. JSON has
# them all.
_MAX_FILES_SHOWN = 10


def _branch_for_task(
    backend,  # noqa: ANN001
    task_id: str,
    project_root: Path,
) -> str | None:
    """Resolve the task's working branch.

    Preference order: the most recent claim row carrying a branch (any
    status — ``submit`` auto-releases before review, and the recorded name
    outlives the claim), then a ref scan for the deterministic
    ``<prefix>/<safe_task_id>-<slug>`` name ``create_branch_for_task``
    builds (the claim CLI does not currently persist the branch on the
    claim row, so the scan is the working path today). Newest commit wins
    when several match (collision ``-2``/``-3`` suffixes).
    """
    claims = [
        c
        for c in backend.list_claims()
        if c.task_id == task_id and c.branch
    ]
    if claims:
        claims.sort(key=lambda c: c.created_at, reverse=True)
        return claims[0].branch

    safe_id = safe_path_component(task_id).lower()
    for pattern in (
        f"refs/heads/*/{safe_id}-*",  # "<prefix>/<id>-<slug>"
        f"refs/heads/{safe_id}-*",    # empty branch_prefix
    ):
        refs = _git(
            [
                "for-each-ref",
                "--format=%(refname:short)",
                "--sort=-committerdate",
                pattern,
            ],
            project_root,
        )
        if refs is not None and refs.returncode == 0 and refs.stdout.strip():
            return refs.stdout.strip().splitlines()[0]
    return None


def _sibling_branches(
    backend,  # noqa: ANN001
    task_id: str,
    branch: str,
) -> tuple[dict[str, list[dict[str, str]]], list[dict[str, object]]]:
    """Other active claims, grouped by the branch recorded on each claim.

    Returns ``(branches, skipped)``. *branches* maps a branch to its claims,
    ordered by the smallest task id on each branch; *skipped* holds what is
    already known to be unprobeable. Only the claim's own recorded branch
    counts: a ref scan could hand an earlier, released claim's branch to the
    current holder. Claims recorded on *branch* itself (bundle members share
    one) are not siblings.

    Never raises. The sibling pass is an advisory extra, so nothing in it may
    take down the primary check.
    """
    branches: dict[str, list[dict[str, str]]] = {}
    unbranched: list[dict[str, str]] = []
    try:
        claims = sorted(
            backend.list_active_claims(), key=lambda c: (c.task_id, c.id)
        )
        for claim in claims:
            if claim.task_id == task_id or claim.branch == branch:
                continue
            holder = {
                "task_id": claim.task_id,
                "claim_id": claim.id,
                "claimed_by": claim.claimed_by,
            }
            if claim.branch:
                branches.setdefault(claim.branch, []).append(holder)
            else:
                unbranched.append(holder)
    except Exception as exc:  # noqa: BLE001 — advisory, see the docstring
        reason = f"active claims could not be listed ({type(exc).__name__}: {exc})"
        return {}, [{"branch": None, "tasks": [], "reason": reason}]
    if not unbranched:
        return branches, []
    return branches, [
        {
            "branch": None,
            "tasks": unbranched,
            "reason": "no branch recorded on the claim",
        }
    ]


def _changes(
    read: Callable[..., tuple[list[str] | None, str | None]],
    first: str | None,
    second: str,
    cwd: Path,
) -> tuple[list[str] | None, str | None]:
    """``changed_files`` or ``differing_files`` for the advisory pass: an
    unresolved base is a reason like any other, and nothing raises."""
    if first is None:
        return None, "no base ref"
    try:
        return read(first, second, cwd=cwd)
    except Exception as exc:  # noqa: BLE001 — advisory, see _probe_siblings
        return None, f"changed files not read ({type(exc).__name__}: {exc})"


def _by_surface(paths: list[str]) -> dict[str, list[str]]:
    """The paths that belong to a shared surface, grouped by its key."""
    by_key: dict[str, list[str]] = {}
    for path in paths:
        key = surface_key(path)
        if key is not None:
            by_key.setdefault(key, []).append(path)
    return by_key


def _shared_surfaces(
    own: dict[str, list[str]],
    branch: str,
    other: str,
    base_ref: str | None,
    conflicted: list[str],
    cwd: Path,
) -> tuple[list[dict[str, object]] | None, str | None]:
    """Surfaces both *branch* (grouped in *own*) and *other* changed, ordered
    by key; or ``(None, reason)`` when git cannot say.

    Two kinds of path are left out of both sides. One already reported as a
    textual conflict: that verdict is the stronger one and is not repeated.
    And one that is the same file on both branch tips: both diffs against
    the base list everything the branches inherited together (commits the
    base does not have yet, a branch stacked on the other, a third branch
    merged into both), and that is one change, not two that can clash.
    """
    their_files, why = _changes(changed_files, base_ref, other, cwd)
    if their_files is None:
        return None, why
    theirs = _by_surface(their_files)
    keys = sorted(own.keys() & theirs.keys())
    if not keys:
        return [], None
    # The tips, not `<branch>...<other>`: a three-dot diff between the two
    # would count what the base gained after a stale *branch* forked as the
    # sibling's change.
    differing, why = _changes(differing_files, branch, other, cwd)
    if differing is None:
        return None, why
    counted = set(differing).difference(conflicted)
    surfaces: list[dict[str, object]] = []
    for key in keys:
        files = [path for path in own[key] if path in counted]
        sibling_files = [path for path in theirs[key] if path in counted]
        if files and sibling_files:
            surfaces.append(
                {"surface": key, "files": files, "sibling_files": sibling_files}
            )
    return surfaces, None


def _probe_siblings(
    branch: str,
    branches: dict[str, list[dict[str, str]]],
    known_skipped: list[dict[str, object]],
    project_root: Path,
    base_ref: str | None,
) -> dict[str, Any]:
    """Advisory report of *branch* against each sibling claim branch.

    Each distinct branch is probed once, however many claims share it, and
    the cap and the time budget count branches. Object-db only, like the base
    probe. A sibling may be released, rejected or rebased before it merges,
    so nothing here feeds the exit code — and, as in ``_sibling_branches``,
    no failure in here may reach the caller.

    A sibling that got a textual verdict also gets the shared-surface one,
    from the files each branch changed since *base_ref*. Where those cannot
    be read, or the time budget is spent, the branch is listed under
    ``surface_skipped`` with the reason. The checked branch costs one diff
    per run, and a sibling at most two: none when the checked branch touched
    no surface, and no second one unless both touched the same surface.
    """
    conflicts: list[dict[str, object]] = []
    shared_surfaces: list[dict[str, object]] = []
    surface_skipped: list[dict[str, object]] = []
    skipped = list(known_skipped)
    probed = 0
    out_of_time = f"the {_SIBLING_BUDGET_SECONDS}s budget for sibling probes ran out"
    deadline = monotonic() + _SIBLING_BUDGET_SECONDS
    try:
        # The checked branch is verified once per run, not once per sibling.
        blocked = missing_ref_reason(branch, project_root) if branches else None
    except Exception as exc:  # noqa: BLE001 — advisory, see the docstring
        blocked = f"probe failed ({type(exc).__name__}: {exc})"
    # Its changed files are read, and mapped to surfaces, once per run too.
    own_surfaces: dict[str, list[str]] = {}
    if branches and blocked is None:
        own_files, why = _changes(changed_files, base_ref, branch, project_root)
        if own_files is None:
            surface_skipped.append({"branch": branch, "reason": why})
        else:
            own_surfaces = _by_surface(own_files)
    for other, tasks in list(branches.items())[:_MAX_SIBLINGS]:
        has_conflicts: bool | None = None
        files: list[str] = []
        reason = blocked
        if reason is None and monotonic() >= deadline:
            reason = f"not probed: {out_of_time}"
        if reason is None:
            try:
                has_conflicts, label, files = probe_conflicts(
                    branch, other, cwd=project_root
                )
                if has_conflicts is None:
                    reason = label.removeprefix("skipped: ")
            except Exception as exc:  # noqa: BLE001 — advisory, see the docstring
                reason = f"probe failed ({type(exc).__name__}: {exc})"
        if reason is not None:
            skipped.append({"branch": other, "tasks": tasks, "reason": reason})
            continue
        probed += 1
        if has_conflicts:
            conflicts.append({"branch": other, "tasks": tasks, "files": files})
        if not own_surfaces:
            # Nothing to share, or the reason is already listed.
            continue
        if monotonic() >= deadline:
            # The probe above spent the budget: do not overrun it further.
            surface_skipped.append({"branch": other, "reason": out_of_time})
            continue
        surfaces, why = _shared_surfaces(
            own_surfaces, branch, other, base_ref, files, project_root
        )
        if surfaces is None:
            surface_skipped.append({"branch": other, "reason": why})
        elif surfaces:
            shared_surfaces.append(
                {"branch": other, "tasks": tasks, "surfaces": surfaces}
            )
    return {
        "probed": probed,
        "truncated": len(branches) > _MAX_SIBLINGS,
        "conflicts": conflicts,
        "skipped": skipped,
        "shared_surfaces": shared_surfaces,
        "surface_skipped": surface_skipped,
    }


def _inert(value: object) -> str:
    """Text-mode rendering of data that can carry terminal controls.

    Conflicting paths are raw and a skip reason can quote git's stderr, so
    both go through the project's inert-text escaper before they are printed.
    JSON output carries the values as they are.
    """
    from anvil.planning.diagnostics import sanitize_parse_error_text

    return sanitize_parse_error_text(str(value), byte_limit=1024)


def _shown(
    items: list[Any], render: Callable[[Any], str] = _inert, separator: str = ", "
) -> str:
    """At most ``_MAX_FILES_SHOWN`` items — escaped paths, unless *render*
    says otherwise — then how many were left out."""
    shown = [render(item) for item in items[:_MAX_FILES_SHOWN]]
    if len(items) > len(shown):
        shown.append(f"+{len(items) - len(shown)} more")
    return separator.join(shown)


def _sibling_label(item: dict[str, Any]) -> str:
    """``<branch> (<task> held by <actor>, ...)`` for one text line."""
    holders = ", ".join(
        f"{_inert(task['task_id'])} held by {safe_actor_label(task['claimed_by'])}"
        for task in item["tasks"]
    )
    return f"{_inert(item['branch'] or 'no branch')} ({holders or 'no claims'})"


def _merged_tree_commit(
    base_ref: str, branch: str, cwd: Path
) -> tuple[str | None, str | None]:
    """Build a commit of the merged tree in the object db; never touches the
    working tree. Returns (commit_oid, error_reason)."""
    tree = _git(["merge-tree", "--write-tree", base_ref, branch], cwd)
    if tree is None:
        return None, "merge-tree timed out or git missing"
    if tree.returncode != 0:
        # Conflicts (exit 1) were already surfaced by the freshness report;
        # anything else is an environment problem.
        detail = tree.stderr.strip() or f"exit {tree.returncode}"
        return None, f"merged tree not buildable: {detail}"
    tree_oid = tree.stdout.strip().splitlines()[0]
    commit = _git(
        [
            "commit-tree",
            tree_oid,
            "-p",
            base_ref,
            "-p",
            branch,
            "-m",
            "anvil merge-check throwaway merge",
        ],
        cwd,
    )
    if commit is None or commit.returncode != 0:
        detail = (
            "timed out"
            if commit is None
            else (commit.stderr.strip() or f"exit {commit.returncode}")
        )
        return None, f"commit-tree failed: {detail}"
    return commit.stdout.strip(), None


def _run_merged_tree_checks(
    commands: list[str],
    commit_oid: str,
    *,
    repo_root: Path,
    worktree_path: Path,
    setup: Callable[[Path], dict[str, Any] | None] | None = None,
) -> tuple[list[dict[str, object]], str | None, dict[str, Any] | None]:
    """Check out *commit_oid* into a throwaway worktree and run *commands*.

    The worktree is removed in a ``finally`` even when a command fails or
    times out. Commands run with ``shell=True`` — they are the task's own
    committed ``verification.commands``, the same trust boundary as a
    workflow proof or CI step (see run_workflow.py) — from the worktree root.

    *setup* (the project's ``worktree_setup``) is applied to the new worktree
    first and its record returned third. When a setup step failed the checks
    are not run: their result in a half-prepared tree would mean nothing.
    """
    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    added = _git(
        ["worktree", "add", "--detach", str(worktree_path), commit_oid],
        repo_root,
    )
    if added is None or added.returncode != 0:
        detail = (
            "timed out"
            if added is None
            else (added.stderr.strip() or f"exit {added.returncode}")
        )
        return [], f"could not create merged-tree worktree: {detail}", None

    checks: list[dict[str, object]] = []
    try:
        setup_result = setup(worktree_path) if setup is not None else None
        if setup_result is not None and setup_result["failed"]:
            return checks, "worktree setup failed; checks skipped", setup_result
        for command in commands:
            try:
                result = subprocess.run(  # noqa: S602 — committed task commands
                    command,
                    shell=True,
                    cwd=str(worktree_path),
                    capture_output=True,
                    text=True,
                    timeout=_CHECK_TIMEOUT_SECONDS,
                )
                exit_code: int | None = result.returncode
                detail = None
            except subprocess.TimeoutExpired:
                exit_code = None
                detail = f"timed out after {_CHECK_TIMEOUT_SECONDS}s"
            checks.append(
                {"command": command, "exit_code": exit_code, "detail": detail}
            )
        return checks, None, setup_result
    finally:
        _git(
            ["worktree", "remove", "--force", str(worktree_path)], repo_root
        )
        # A SIGKILLed prior run leaves registered-but-gone worktree metadata
        # that drift/doctor cannot see (detached worktrees carry no branch
        # line); prune keeps the registry clean so nothing accumulates.
        _git(["worktree", "prune"], repo_root)


def _json_data(
    task_id: str,
    branch: str,
    report: FreshnessReport,
    checks: list[dict[str, object]],
    checks_error: str | None,
    siblings: dict[str, Any],
) -> dict[str, object]:
    return {
        "task_id": task_id,
        "branch": branch,
        "base_ref": report.base.ref,
        "remote_checked": report.base.remote_checked,
        "base_reason": report.base.reason,
        "behind_count": report.behind_count,
        "has_conflicts": report.has_conflicts,
        "conflict_probe": report.conflict_probe,
        "reason": report.reason,
        "checks": checks,
        "checks_error": checks_error,
        "siblings": siblings,
    }


def merge_check(
    task_id: str = typer.Argument(
        ..., help="Task whose claim branch to check against the base."
    ),
    run_checks: bool = typer.Option(  # noqa: B008
        False,
        "--run-checks",
        help=(
            "Also build a throwaway worktree of the merged tree and run the "
            "task's verification commands inside it."
        ),
    ),
    json_output: bool = JSON_OPTION,
    cwd: Path | None = typer.Option(  # noqa: B008
        None,
        "--cwd",
        help=(
            "Project directory. Without it, state resolves from ANVIL_ROOT when set, "
            "else the current working directory, and the git checks run in the "
            "current working directory either way."
        ),
        hidden=True,
    ),
) -> None:
    """Pre-merge gate: base freshness + optional merged-tree verification.

    Reports how far TASK_ID's claim branch sits behind the integration base
    (``origin/<default>`` when reachable, the local default branch offline)
    and whether it textually conflicts. With ``--run-checks``, additionally
    runs the task's verification commands against the would-be merge result
    in a throwaway worktree — the user's working tree and current branch are
    never touched.

    Also lists the other active claim branches that textually conflict with
    this one, and those that changed the same shared surface (a migrations
    directory, a manifest, a lockfile). Both lists are advisory and never
    change the exit code.

    Exit 0 when fresh (or offline-degraded); exit 1 when verifiably stale,
    conflicted, or a merged-tree check fails.
    """
    from anvil.cli._helpers import StateRootError, _open_backend

    project_root = (cwd or Path.cwd()).resolve()

    try:
        state_dir = _resolve_state_dir(cwd)
    except StateRootError as exc:
        if json_output:
            fail(_COMMAND, str(exc), code="state_root_invalid")
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from None

    if not state_dir.exists():
        if json_output:
            fail(_COMMAND, "anvil not initialized in this project.", code="not_initialized")
        typer.echo("anvil not initialized in this project. Run `anvil init` to start.")
        raise typer.Exit(code=1)

    backend = _open_backend(state_dir)
    try:
        task = backend.get_task(task_id)
        if task is None:
            if json_output:
                fail(_COMMAND, f"task '{task_id}' not found.", code="task_not_found")
            typer.echo(f"Error: task '{task_id}' not found.", err=True)
            raise typer.Exit(code=1)

        branch = _branch_for_task(backend, task_id, project_root)
        if branch is None:
            message = (
                f"no claim with a recorded branch found for '{task_id}' — "
                "claim the task first (or the project has no git repo)."
            )
            if json_output:
                fail(_COMMAND, message, code="branch_not_found")
            typer.echo(f"Error: {message}", err=True)
            raise typer.Exit(code=1)

        verification_commands = list(task.verification.commands)
        sibling_branches, sibling_skips = _sibling_branches(backend, task_id, branch)
    finally:
        backend.close()

    base = resolve_base(project_root)
    report = check_freshness(branch, cwd=project_root, base=base)
    siblings = _probe_siblings(
        branch, sibling_branches, sibling_skips, project_root, report.base.ref
    )

    checks: list[dict[str, object]] = []
    checks_error: str | None = None
    # Stays None (and out of every output) unless `worktree_setup` is configured.
    setup_result: dict[str, Any] | None = None
    if run_checks:
        if report.has_conflicts:
            checks_error = "merged tree conflicts; checks skipped"
        elif report.base.ref is None:
            checks_error = f"no base ref ({report.base.reason}); checks skipped"
        elif not verification_commands:
            checks_error = "task declares no verification commands"
        else:
            commit_oid, build_error = _merged_tree_commit(
                report.base.ref, branch, project_root
            )
            if commit_oid is None:
                checks_error = build_error
            else:
                # Unique per RUN, not per task: a deterministic path would be
                # poisoned forever by a SIGKILLed prior run (worktree add on
                # an existing registered path exits 128, and drift/doctor are
                # blind to detached worktrees). mkdtemp keeps reruns and
                # concurrent checks collision-free; the finally cleans up.
                tmp_root = state_dir / "tmp"
                tmp_root.mkdir(parents=True, exist_ok=True)
                run_dir = Path(
                    tempfile.mkdtemp(
                        prefix=(
                            f"merge-check-"
                            f"{safe_path_component(task_id).lower()}-"
                        ),
                        dir=tmp_root,
                    )
                )
                # The verification commands need what a claim worktree gets:
                # the same `worktree_setup`, sourced from the main checkout.
                import yaml

                from anvil.config import Config, load_merged_config
                from anvil.git_ops.worktree_setup import (
                    apply_worktree_setup,
                    setup_source_root,
                )

                cfg: Config | None
                try:
                    cfg = load_merged_config(state_dir / "config.yaml")
                except (OSError, ValueError, yaml.YAMLError):
                    # A config that does not load means no setup, and no
                    # warning: this command read no config before the setting
                    # existed, and the commands that do read it already warn.
                    cfg = None
                main_root = setup_source_root(project_root)
                try:
                    checks, checks_error, setup_result = _run_merged_tree_checks(
                        verification_commands,
                        commit_oid,
                        repo_root=project_root,
                        worktree_path=run_dir / "wt",
                        setup=lambda worktree: apply_worktree_setup(
                            cfg,
                            main_root=main_root,
                            worktree=worktree,
                            state_dir=state_dir,
                        ),
                    )
                finally:
                    shutil.rmtree(run_dir, ignore_errors=True)

    failed_checks = [
        c for c in checks if c["exit_code"] != 0 or c["exit_code"] is None
    ]
    # A failed setup step is never a pass: the checks did not run.
    failed_setup = setup_result["failed"] if setup_result is not None else []
    stale = bool(report.behind_count)
    conflicted = report.has_conflicts is True
    ok = not stale and not conflicted and not failed_checks and not failed_setup

    if json_output:
        data = _json_data(task_id, branch, report, checks, checks_error, siblings)
        if setup_result is not None:
            data["worktree_setup"] = setup_result
        data["ok"] = ok
        if ok:
            emit_success(_COMMAND, data)
        else:
            parts = []
            if stale:
                parts.append(f"branch is {report.behind_count} commit(s) behind {report.base.ref}")
            if conflicted:
                parts.append("merged tree has textual conflicts")
            if failed_checks:
                parts.append(f"{len(failed_checks)} merged-tree check(s) failed")
            if failed_setup:
                parts.append("worktree setup failed; merged-tree checks did not run")
            # fail_with, not fail: a CI consumer gating on this command needs
            # the structured report (behind_count, checks, ...) on the FAILURE
            # path — which is the path this command exists to report.
            fail_with(
                _COMMAND,
                "; ".join(parts),
                code="merge_check_failed",
                extra=data,
            )
        return

    typer.echo(f"merge-check {task_id} (branch: {branch})")
    base_label = report.base.ref or "(unresolved)"
    origin_note = "" if report.base.remote_checked else f"  [local base: {report.base.reason}]"
    typer.echo(f"  Base:      {base_label}{origin_note}")
    behind_label = (
        str(report.behind_count)
        if report.behind_count is not None
        else f"unknown ({report.reason})"
    )
    typer.echo(f"  Behind:    {behind_label}")
    conflict_label = (
        "yes"
        if report.has_conflicts
        else ("no" if report.has_conflicts is False else report.conflict_probe)
    )
    typer.echo(f"  Conflicts: {conflict_label}")
    if run_checks:
        if setup_result is not None:
            from anvil.git_ops.worktree_setup import worktree_setup_lines

            for line in worktree_setup_lines(setup_result):
                typer.echo(line)
        if checks_error:
            typer.echo(f"  Checks:    {checks_error}")
        for check in checks:
            code = check["exit_code"]
            status = "PASS" if code == 0 else f"FAIL ({check['detail'] or f'exit {code}'})"
            typer.echo(f"  Check:     {status}  $ {check['command']}")
    if any(
        siblings[key]
        for key in (
            "conflicts", "shared_surfaces", "skipped", "surface_skipped", "truncated",
        )
    ):
        typer.echo("  Sibling claim branches (advisory, never changes the result):")
        for item in siblings["conflicts"]:
            typer.echo(f"    CONFLICT  {_sibling_label(item)}: {_shown(item['files'])}")
        for item in siblings["shared_surfaces"]:
            hits = _shown(
                item["surfaces"],
                lambda hit: (
                    f"{_inert(hit['surface'])} — check by hand (this branch: "
                    f"{_shown(hit['files'])}; sibling: "
                    f"{_shown(hit['sibling_files'])})"
                ),
                "; ",
            )
            typer.echo(f"    SURFACE   {_sibling_label(item)}: {hits}")
        for item in siblings["skipped"]:
            typer.echo(
                f"    skipped   {_sibling_label(item)}: {_inert(item['reason'])}"
            )
        for item in siblings["surface_skipped"]:
            typer.echo(
                f"    skipped   surface check of {_inert(item['branch'])}: "
                f"{_inert(item['reason'])}"
            )
        if siblings["truncated"]:
            typer.echo(
                f"    truncated: only the first {_MAX_SIBLINGS} sibling branches "
                "(by task id) were considered"
            )

    if ok:
        typer.echo("Result: OK — branch is fresh against its base.")
        return
    if stale:
        typer.echo(
            f"Result: STALE — {report.behind_count} commit(s) behind "
            f"{report.base.ref}. Rebase/merge the base and re-verify.",
            err=True,
        )
    if conflicted:
        typer.echo("Result: CONFLICTS — the merge would not apply cleanly.", err=True)
    if failed_checks:
        for check in failed_checks:
            typer.echo(
                f"Result: CHECK FAILED — $ {check['command']}", err=True
            )
    for item in failed_setup:
        typer.echo(
            f"Result: SETUP FAILED — {item['command']} ({item['status']}); "
            "merged-tree checks did not run.",
            err=True,
        )
    raise typer.Exit(code=1)
