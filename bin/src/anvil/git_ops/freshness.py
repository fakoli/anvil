"""Base-freshness and merged-tree conflict probes (retro-opps:T005).

The merge-safety seam: answers "is this branch based on the current
integration branch, and would merging it conflict?" WITHOUT touching the
user's working tree. Pure subprocess wrappers in the worktree.py style —
every failure path returns a report dataclass, never raises, and every git
call is timeout-bounded.

Local-first degradation is structural: no remote named ``origin``, or a
fetch that fails/times out, degrades to the LOCAL default branch with
``remote_checked=False`` and a reason string — never a hard failure. An
offline project always gets an answer.

The textual-conflict probe uses ``git merge-tree --write-tree`` (git >= 2.38),
which writes tree OBJECTS into the object database but never modifies the
working tree or index. On older git the probe reports itself skipped, not
failed.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from anvil.git_ops.branch import (
    _GIT_TIMEOUT_SECONDS,
    is_git_available,
    is_git_repo,
)

__all__ = [
    "BaseRef",
    "FreshnessReport",
    "changed_files",
    "check_freshness",
    "differing_files",
    "missing_ref_reason",
    "nearest_base",
    "probe_conflicts",
    "repository_top",
    "resolve_base",
]


@dataclass(frozen=True)
class BaseRef:
    """The integration base a branch is measured against."""

    ref: str | None      # e.g. "origin/main" or "main"; None when unresolvable
    remote_checked: bool  # True iff origin exists AND the fetch succeeded
    reason: str | None    # why remote_checked=False or ref=None; None otherwise


@dataclass(frozen=True)
class FreshnessReport:
    """Result of a check_freshness() call. Never raised, always returned."""

    base: BaseRef
    behind_count: int | None   # commits on base missing from branch; None = probe failed
    has_conflicts: bool | None  # None = conflict probe unavailable/failed
    conflict_probe: str         # "merge-tree" or "skipped: <reason>"
    reason: str | None          # why a probe failed; None when everything ran

    @property
    def is_stale(self) -> bool:
        """True when the branch is VERIFIABLY behind its base.

        Tri-state caution: ``behind_count is None`` (probe failed) also
        returns False — "not verifiably stale" is not "fresh". A strict
        gate must check ``behind_count == 0`` explicitly rather than
        ``not report.is_stale``, or it silently fails open on probe errors.
        """
        return bool(self.behind_count)


def _run_git(
    args: list[str], cwd: Path
) -> subprocess.CompletedProcess[str] | None:
    """Run a git command; None when it cannot run (never raises): a timeout,
    a missing binary, or an argument the OS refuses, such as one with a NUL.

    Git prints paths and ref names as raw bytes, so the output is captured as
    bytes and decoded here as UTF-8 with ``errors="replace"``. Text mode would
    decode with the locale's encoding (not UTF-8 on Windows) and rewrite a
    carriage return inside a path as a newline; a name that is not valid
    UTF-8 must not turn into a UnicodeDecodeError in the middle of a probe.
    """
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            # A fetch that needs a password asks on the terminal, not on
            # stdin, and would hold the command until the timeout.
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None
    return subprocess.CompletedProcess(
        result.args,
        result.returncode,
        result.stdout.decode("utf-8", errors="replace"),
        result.stderr.decode("utf-8", errors="replace"),
    )


def _ref_exists(ref: str, cwd: Path) -> bool:
    result = _run_git(["rev-parse", "--verify", "--quiet", ref], cwd)
    return result is not None and result.returncode == 0


def _local_default_branch(cwd: Path) -> str | None:
    """Best-effort local default branch: init.defaultBranch conventions."""
    for candidate in ("main", "master"):
        if _ref_exists(candidate, cwd):
            return candidate
    return None


def resolve_base(cwd: Path, *, fetch: bool = True) -> BaseRef:
    """Resolve the integration base for the repo at *cwd*.

    Preference order:

    1. ``origin/<default>`` when a remote named ``origin`` exists and a
       timeout-bounded ``git fetch origin`` succeeds (``remote_checked=True``).
       The default branch comes from ``refs/remotes/origin/HEAD``, falling
       back to ``origin/main`` / ``origin/master`` existence.
    2. The LOCAL default branch (``main``/``master``) with
       ``remote_checked=False`` and a reason — the offline/local-first path.
    3. ``BaseRef(None, False, reason)`` when nothing resolves (not a repo,
       git missing, or no recognizable default branch). Never raises.

    ``fetch=False`` is the same order without the network: nothing is
    fetched, the refs are read as they stand, and ``remote_checked`` is
    False with a reason.
    """
    if not cwd.is_dir():
        return BaseRef(
            ref=None, remote_checked=False, reason="directory does not exist"
        )
    if not is_git_available():
        return BaseRef(ref=None, remote_checked=False, reason="git not available")
    if not is_git_repo(cwd):
        return BaseRef(ref=None, remote_checked=False, reason="not a git repository")

    remote = _run_git(["remote", "get-url", "origin"], cwd)
    if remote is None or remote.returncode != 0:
        local = _local_default_branch(cwd)
        if local is None:
            return BaseRef(
                ref=None,
                remote_checked=False,
                reason="no remote 'origin' and no local main/master branch",
            )
        return BaseRef(
            ref=local, remote_checked=False, reason="no remote named 'origin'"
        )

    fetched = _run_git(["fetch", "origin", "--quiet"], cwd) if fetch else None
    if fetch and (fetched is None or fetched.returncode != 0):
        detail = (
            "timed out"
            if fetched is None
            else (fetched.stderr.strip() or f"exit {fetched.returncode}")
        )
        local = _local_default_branch(cwd)
        if local is None:
            return BaseRef(
                ref=None,
                remote_checked=False,
                reason=f"fetch failed ({detail}) and no local main/master branch",
            )
        return BaseRef(
            ref=local, remote_checked=False, reason=f"fetch failed ({detail})"
        )
    unchecked = None if fetch else "origin not fetched"
    state = "fetched but" if fetch else "not fetched and"

    head = _run_git(
        ["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"], cwd
    )
    if head is not None and head.returncode == 0 and head.stdout.strip():
        return BaseRef(ref=head.stdout.strip(), remote_checked=fetch, reason=unchecked)
    for candidate in ("origin/main", "origin/master"):
        if _ref_exists(candidate, cwd):
            return BaseRef(ref=candidate, remote_checked=fetch, reason=unchecked)

    # Remote reachable but its default branch is unrecognizable; degrade local.
    local = _local_default_branch(cwd)
    if local is None:
        return BaseRef(
            ref=None,
            remote_checked=fetch,
            reason=f"origin {state} no origin/main|master or local default found",
        )
    return BaseRef(
        ref=local,
        remote_checked=fetch,
        reason=f"origin {state} its default branch was unrecognizable",
    )


def _conflict_probe(
    base_ref: str, branch: str, cwd: Path, *, require_paths: bool = False
) -> tuple[bool | None, str, list[str]]:
    """Textual-conflict probe via ``git merge-tree --write-tree``.

    Returns ``(has_conflicts, probe_label, conflicting_paths)``. Writes tree
    objects to the object db only — the working tree and index are never
    touched. Exit 0 = clean merge, exit 1 = conflicts; anything else
    (including an "unknown option" error on git < 2.38) reports the probe as
    skipped, not failed.

    merge-tree also exits 1 when an argument is not a commit. The base probe
    reads every exit 1 as a conflict, as it always has. With *require_paths*
    an exit 1 that names no conflicted path is reported as skipped instead.
    """
    result = _run_git(
        ["merge-tree", "--write-tree", "--name-only", "-z", base_ref, branch], cwd
    )
    if result is None:
        return None, "skipped: merge-tree timed out or git missing", []
    if result.returncode == 0:
        return False, "merge-tree", []
    if result.returncode == 1:
        # -z stdout: tree oid, the conflicted paths (raw, NUL-terminated), an
        # empty field, then the messages.
        paths = sorted(set(result.stdout.split("\0\0", 1)[0].split("\0")[1:]))
        if paths or not require_paths:
            return True, "merge-tree", paths
    detail = result.stderr.strip().splitlines()[0] if result.stderr.strip() else (
        "merge-tree named no conflicted path"
        if result.returncode == 1
        else f"exit {result.returncode}"
    )
    return None, f"skipped: {detail}", []


def missing_ref_reason(ref: str, cwd: Path) -> str | None:
    """Why *ref* cannot be probed, or None when it resolves. Never raises."""
    result = _run_git(["rev-parse", "--verify", "--quiet", ref], cwd)
    if result is None:
        return "git timed out or is missing"
    return None if result.returncode == 0 else f"branch '{ref}' not found"


def probe_conflicts(
    branch: str, other: str, *, cwd: Path
) -> tuple[bool | None, str, list[str]]:
    """Textual-conflict probe between two branches, neither being the base.

    The same merge-tree probe ``check_freshness`` runs, with *other* in the
    base position. Returns ``(has_conflicts, probe_label, conflicting_paths)``;
    the paths are raw, not git-quoted. Only *other* is checked here: a caller
    probing one branch against many checks *branch* once with
    :func:`missing_ref_reason`. A conflict is reported only when merge-tree
    names a conflicted path, so a ref that is missing, vanishes mid-probe or
    is not a commit reads as skipped, never as a conflict. Never raises.
    """
    missing = missing_ref_reason(other, cwd)
    if missing:
        return None, f"skipped: {missing}", []
    return _conflict_probe(other, branch, cwd, require_paths=True)


def changed_files(
    base_ref: str, branch: str, *, cwd: Path
) -> tuple[list[str] | None, str | None]:
    """Paths *branch* changed since its merge base with *base_ref*.

    ``git diff <base_ref>...<branch>``: what the branch did, not what the base
    did after the branch forked. Returns ``(sorted paths, None)``, or
    ``(None, reason)`` when git cannot say. Paths are raw and relative to the
    repository root, as the conflict probe names them. A rename is the old
    path and the new one. Compares commits in the object db only: no index or
    working-tree read or write. Never raises.
    """
    return _diff_paths([f"{base_ref}...{branch}"], (base_ref, branch), cwd)


def repository_top(cwd: Path) -> Path | None:
    """The top directory of the checkout *cwd* is in: what the paths
    :func:`changed_files` returns are relative to. A linked worktree is its
    own checkout. None when git cannot say. Never raises."""
    result = _run_git(["rev-parse", "--show-toplevel"], cwd)
    if result is None or result.returncode != 0 or not result.stdout.strip():
        return None
    # Only the line ending is cut: a directory name may end in a space.
    return Path(result.stdout.rstrip("\r\n")).resolve()


def nearest_base(
    branch: str, candidates: Iterable[str | None], *, cwd: Path
) -> str | None:
    """The candidate base that *branch* is the fewest commits ahead of.

    A base that lags behind where the branch really started makes the commits
    it lacks look like the branch's own work. For each candidate this counts
    ``git rev-list --count <candidate>..<branch>``; the smallest count wins
    and a tie goes to the earlier candidate. A candidate that is None, is the
    branch itself (always nearest, and no base), does not resolve or cannot be
    counted is dropped. Returns the winner as it was named, or None when no
    candidate is left. Never raises.
    """
    best: tuple[int, str] | None = None
    for candidate in dict.fromkeys(c for c in candidates if c and c != branch):
        result = _run_git(["rev-list", "--count", f"{candidate}..{branch}"], cwd)
        counted = result.stdout.strip() if result is not None else ""
        if result is None or result.returncode != 0 or not counted.isdigit():
            continue
        if best is None or int(counted) < best[0]:
            best = (int(counted), candidate)
    return best[1] if best is not None else None


def differing_files(
    branch: str, other: str, *, cwd: Path
) -> tuple[list[str] | None, str | None]:
    """Paths that are not the same file on the tips of *branch* and *other*.

    ``git diff <branch> <other>``: the two trees as they stand, whatever
    history led to them. A path missing from the result is identical on both
    tips, or absent from both. Same return shape, path form and guarantees as
    :func:`changed_files`.
    """
    return _diff_paths([branch, other], (branch, other), cwd)


def _diff_paths(
    revisions: list[str], refs: tuple[str, str], cwd: Path
) -> tuple[list[str] | None, str | None]:
    result = _run_git(
        [
            "diff", "--name-only", "-z", "--no-renames", "--no-relative",
            # A ref is data: one that starts with "-" must not be read as an
            # option (`--output=<file>` would write a file).
            "--end-of-options", *revisions, "--",
        ],
        cwd,
    )
    if result is None:
        return None, "git timed out or is missing"
    if result.returncode != 0:
        for ref in refs:
            missing = missing_ref_reason(ref, cwd)
            if missing:
                return None, missing
        stderr = result.stderr.strip()
        detail = stderr.splitlines()[0] if stderr else f"exit {result.returncode}"
        return None, f"git diff failed: {detail}"
    # -z: every path is NUL-terminated and printed as it is named.
    return sorted({path for path in result.stdout.split("\0") if path}), None


def check_freshness(
    branch: str, *, cwd: Path, base: BaseRef | None = None
) -> FreshnessReport:
    """Measure *branch* against its integration base.

    ``behind_count`` is the number of commits reachable from the base but not
    from the branch (``git rev-list --count <branch>..<base>``) — 0 means the
    branch contains everything on the base. ``has_conflicts`` is the
    merge-tree textual probe (None when unavailable). Every failure path
    returns a report with a reason; nothing raises, nothing writes to the
    working tree.
    """
    resolved = base if base is not None else resolve_base(cwd)
    if resolved.ref is None:
        return FreshnessReport(
            base=resolved,
            behind_count=None,
            has_conflicts=None,
            conflict_probe="skipped: no base ref",
            reason=resolved.reason,
        )
    # Re-validate caller-supplied base refs: merge-tree exits 1 for BOTH a
    # real conflict and a nonexistent ref, so a stale resolve-once/reuse
    # BaseRef would otherwise read as a false has_conflicts=True.
    if base is not None and not _ref_exists(resolved.ref, cwd):
        return FreshnessReport(
            base=resolved,
            behind_count=None,
            has_conflicts=None,
            conflict_probe="skipped: base ref missing",
            reason=f"base ref '{resolved.ref}' not found",
        )
    if not _ref_exists(branch, cwd):
        return FreshnessReport(
            base=resolved,
            behind_count=None,
            has_conflicts=None,
            conflict_probe="skipped: branch missing",
            reason=f"branch '{branch}' not found",
        )

    count = _run_git(["rev-list", "--count", f"{branch}..{resolved.ref}"], cwd)
    behind: int | None
    reason: str | None = None
    if count is None or count.returncode != 0:
        behind = None
        reason = "rev-list failed" if count is None else (
            count.stderr.strip() or f"rev-list exit {count.returncode}"
        )
    else:
        try:
            behind = int(count.stdout.strip())
        except ValueError:
            behind = None
            reason = f"unparseable rev-list output: {count.stdout.strip()!r}"

    has_conflicts, probe, _ = _conflict_probe(resolved.ref, branch, cwd)
    return FreshnessReport(
        base=resolved,
        behind_count=behind,
        has_conflicts=has_conflicts,
        conflict_probe=probe,
        reason=reason,
    )
