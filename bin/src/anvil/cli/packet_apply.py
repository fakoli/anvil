"""packet, submit, apply commands (Phase 5)."""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer

if TYPE_CHECKING:
    from anvil.clock import Clock
    from anvil.state.backend import Backend

from anvil.claims.evidence_import import (
    CommandProofImportOverflow as CommandProofImportOverflow,
)
from anvil.claims.evidence_import import (
    inspect_command_buffer as inspect_command_buffer,
)
from anvil.claims.evidence_import import (
    require_buffer_unchanged as require_buffer_unchanged,
)
from anvil.cli._actor_output import (
    actor_identity_data,
    actor_mismatch_data,
    actor_mismatch_message,
    actor_notice_lines,
    safe_actor_label,
)
from anvil.cli._helpers import (
    PRD_OPTION,
    PrdAmbiguityError,
    StateRootError,
    _open_backend,
    _reap_stale_claims,
    _require_state_dir,
    _resolve_base_dir,
    _resolve_project_dir,
    _resolve_state_dir,
    canonical_prd_id,
    resolve_actor,
    resolve_prd_id,
)
from anvil.cli._helpers import (
    _load_config_optional as _load_config_optional,
)
from anvil.cli._json import JSON_OPTION, dump_model, emit_success, fail, fail_with
from anvil.naming import safe_path_component
from anvil.state.models import (
    MAX_CLAIM_COMMAND_PROOF_BATCH_BYTES,
    MAX_CLAIM_COMMAND_PROOF_BATCH_ITEMS,
    ClaimCommandProof,
    CommandProof,
    EventDraft,
    RejectionQualityFinding,
    RejectionQualityFindingCode,
    RejectionReasonCode,
    TaskRejectionProvenance,
)


def _rejection_metrics_block(
    backend: Backend,
    *,
    state_dir: Path,
    task_id: str,
    provenance: TaskRejectionProvenance,
    clock: Clock,
    as_of: datetime.datetime,
) -> dict[str, object]:
    """Return the immediate governor projection for one rejected attempt."""
    from anvil.claims.metrics import AcceptRateMetrics

    latest_evidence = backend.get_latest_evidence(task_id)
    actor = latest_evidence.submitted_by if latest_evidence is not None else None
    cfg = _load_config_optional(state_dir)
    metrics = AcceptRateMetrics(
        backend,
        clock,
        window_days=cfg.accept_rate_window_days if cfg is not None else 7.0,
        floor=cfg.accept_rate_floor if cfg is not None else 0.80,
        needs_review_cap=cfg.needs_review_cap if cfg is not None else 10,
        as_of=as_of,
    )
    projection = metrics.projection(actor, task_id=task_id) if actor is not None else {
        **metrics.projection("", task_id=task_id),
        "numerator": 0,
        "denominator": 0,
        "rate": None,
    }
    return {
        **projection,
        "counts_toward_accept_rate": provenance.counts_toward_accept_rate,
        "work_actor": actor,
        "rejection_count": metrics.rejection_count(task_id),
        "required_floor": metrics.required_floor(task_id),
    }


def _read_command_proofs(state_dir: Path, claim_id: str) -> list[CommandProof]:
    """Compatibility adapter over the complete shared hook-buffer inspector."""
    return list(inspect_command_buffer(
        state_dir, claim_id, max_bytes=MAX_CLAIM_COMMAND_PROOF_BATCH_BYTES,
    ).proofs)


def _claim_command_proof_receipts(
    proofs: tuple[ClaimCommandProof, ...] | list[ClaimCommandProof],
) -> list[dict[str, object]]:
    """Return the stable, non-payload receipt for imported command proofs."""
    return [
        {
            "digest": proof.semantic_digest,
            "generation": proof.evidence_core.generation,
            "trust_mode": proof.trust_mode,
            "issuer_id": proof.issuer_id,
            "command": proof.command,
            "output_sha256": proof.output_sha256,
        }
        for proof in proofs
    ]


def _hook_command_proof_receipts(
    proofs: list[CommandProof],
) -> list[dict[str, object]]:
    """Return auditable receipts for claim-bound hook observations."""
    return [
        {
            "command": proof.command,
            "exit_code": proof.exit_code,
            "output_sha256": proof.output_sha256,
            "captured_at": proof.captured_at.isoformat(),
            "source": "hook_claim_bound",
            "claim_id": proof.attribution.claim_id,
            "generation": proof.attribution.generation,
            "semantic_digest": proof.semantic_digest,
            "actor": proof.attribution.claimed_by,
        }
        for proof in proofs
    ]


def emit_acceptance_proof(
    state_dir: Path, backend: object, task_id: str, applied_event: object
) -> Path | None:
    """Build, sign, and persist a portable ``AcceptanceProof`` for an accepted task.

    Emitted on acceptance (B48 part 2): a signed receipt binding the task +
    claim/lease + actor + observed ``CommandProof``s + the event-log range,
    written to ``<state_dir>/proofs/<task_id>-<event_id>.json`` and verifiable
    off-host with only the signer's public key (see ``anvil proof verify``).

    File-only by design: the proof is a portable export, not replayable engine
    state, so it never affects replay determinism. Returns the written path, or
    ``None`` — this NEVER raises: a signing hiccup must not block acceptance.
    """
    try:
        from anvil import signing
        from anvil.state.models import (
            AcceptanceProof,
            ClaimCommandProof,
            CommandProof,
            EventRange,
        )

        evidence = backend.get_latest_evidence(task_id)  # type: ignore[attr-defined]
        if evidence is None:
            return None  # nothing submitted to attest to
        command_results = [
            p
            for p in evidence.proofs
            if isinstance(p, (CommandProof, ClaimCommandProof))
        ]
        start_id = backend.first_event_id(task_id) or applied_event.id  # type: ignore[attr-defined]
        project = backend.get_project()  # type: ignore[attr-defined]
        project_id = project.id if project is not None else ""
        private_key, public_key_hex, signer_id = signing.load_or_create_signer()
        proof = AcceptanceProof(
            project_id=project_id,
            task_id=task_id,
            claim_id=evidence.claim_id,
            actor=evidence.submitted_by,
            command_results=command_results,
            event_range=EventRange(start=start_id, end=applied_event.id),  # type: ignore[attr-defined]
            created_at=applied_event.timestamp,  # type: ignore[attr-defined]
            signer_id=signer_id,
            public_key=public_key_hex,
        )
        signing.sign_proof(proof, private_key)
        proofs_dir = state_dir / "proofs"
        proofs_dir.mkdir(parents=True, exist_ok=True)
        out = proofs_dir / f"{safe_path_component(task_id)}-{applied_event.id}.json"  # type: ignore[attr-defined]
        out.write_text(proof.model_dump_json(indent=2) + "\n", encoding="utf-8")
        return out
    except Exception:  # noqa: BLE001 — emission is best-effort; never block accept
        import logging

        # Best-effort, but not silent: a swallowed signing/serialization bug
        # would otherwise look identical to "no evidence to attest to". Leave a
        # breadcrumb so an empty proofs/ dir is diagnosable.
        logging.getLogger(__name__).warning(
            "AcceptanceProof emission failed for task %s; task still accepted "
            "but no signed proof was written",
            task_id,
            exc_info=True,
        )
        return None


def _strict_evidence_env() -> bool | None:
    """Parse ``$ANVIL_STRICT_EVIDENCE`` into a tri-state bool (None = unset).

    Truthy: ``1/true/yes/on``; falsy: ``0/false/no/off`` (case-insensitive). An
    unset or unrecognized value returns None so the next precedence tier decides.
    Shared by the CLI and MCP apply paths so they resolve strict identically.
    """
    import os

    raw = os.environ.get("ANVIL_STRICT_EVIDENCE")
    if raw is None:
        return None
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    return None


def _warn_if_env_overrides_strict_config(env: bool, state_dir: Path) -> None:
    """Warn when ``$ANVIL_STRICT_EVIDENCE`` DISABLES strict that ``config.yaml``
    explicitly enabled — the security-reducing override should never be silent.

    Only the *disable* direction warns: enabling strict via the env var (the
    intended fleet default) is silent, so a fleet that exports the var on every
    project does not emit noise. No warning either when there is no config (the
    default is already off, so the env isn't overriding an explicit choice).
    """
    if env is not False:
        return
    config = _load_config_optional(state_dir)
    if config is not None and config.strict_evidence:
        typer.echo(
            "Warning: ANVIL_STRICT_EVIDENCE is disabling strict-evidence that "
            "config.yaml enabled (strict_evidence: true). Unset the env var to "
            "honor the project config.",
            err=True,
        )


def _resolve_strict_evidence(strict_flag: bool | None, state_dir: Path) -> bool:
    """Resolve the effective strict-evidence mode for this invocation.

    T025/B25 + B48 — completion-evidence enforcement precedence:

        --strict/--no-strict flag  >  $ANVIL_STRICT_EVIDENCE  >  config  >  False

    The ``ANVIL_STRICT_EVIDENCE`` env var lets an **autonomous loop / fleet**
    turn strict mode on for every unattended ``apply`` without editing each
    project's config (B48 acceptance 1). An explicit per-call flag still wins.

    Args:
        strict_flag: The tri-state CLI flag value. ``True`` (--strict) and
            ``False`` (--no-strict) are explicit overrides; ``None`` means the
            flag was not passed, so the env (then config, then default) decides.
        state_dir: The ``.anvil/`` directory; its ``config.yaml`` is
            soft-loaded for the ``strict_evidence`` field. A missing/broken
            config falls back to ``False`` (advisory), same as everywhere else.

    Returns:
        True if strict enforcement is in effect, else False (advisory default).
    """
    if strict_flag is not None:
        return strict_flag
    env = _strict_evidence_env()
    if env is not None:
        _warn_if_env_overrides_strict_config(env, state_dir)
        return env
    config = _load_config_optional(state_dir)
    if config is None:
        return False
    return config.strict_evidence


def _merge_check_block(
    task_id: str,
    backend: object,
    state_dir: Path,
    cwd: Path | None,
) -> tuple[str, dict[str, object] | None]:
    """Cheap base-freshness report for the apply gate (retro-opps T007).

    Returns ``(mode, block)`` where mode is the resolved ``merge_check``
    config value (flagless: config > default "advisory") and block is the
    report dict, ``{"skipped": reason}`` when no branch is resolvable, or
    ``None`` when mode is "off" or the probe itself errored. NEVER runs the
    heavy merged-tree checks (that is `anvil merge-check --run-checks`) and
    never raises — an advisory surface must not break `apply`.
    """
    cfg = _load_config_optional(state_dir)
    mode = cfg.merge_check if cfg is not None else "advisory"
    if mode == "off":
        return mode, None
    try:
        from anvil.cli.merge_check import _branch_for_task
        from anvil.git_ops.freshness import check_freshness, resolve_base

        project_root = _resolve_project_dir(cwd)
        branch = _branch_for_task(backend, task_id, project_root)
        if branch is None:
            return mode, {"skipped": "no branch recorded for this task"}
        base = resolve_base(project_root)
        report = check_freshness(branch, cwd=project_root, base=base)
        return mode, {
            "task_id": task_id,
            "branch": branch,
            "base_ref": report.base.ref,
            "remote_checked": report.base.remote_checked,
            "base_reason": report.base.reason,
            "behind_count": report.behind_count,
            "has_conflicts": report.has_conflicts,
            # T005 review guidance: gate on VERIFIABLE staleness only —
            # behind_count None (probe failed) or offline degradation must
            # never read as stale (local-first).
            "stale": bool(report.behind_count) or report.has_conflicts is True,
        }
    except Exception:  # noqa: BLE001 — advisory probe must never break apply
        if mode == "strict":
            # Review finding: a strict user must SEE that the gate was
            # skipped, or a crashing probe becomes a false sense of security.
            typer.echo(
                "Warning: merge check could not run (probe error); "
                "strict merge gate skipped for this apply.",
                err=True,
            )
        return mode, None


def _echo_merge_check_block(block: dict[str, object] | None) -> None:
    """Human-mode rendering of the merge-check block. Quiet when clean."""
    if block is None:
        return
    if "skipped" in block:
        return  # nothing useful to say; JSON carries the reason
    if block["stale"]:
        detail = []
        if block["behind_count"]:
            detail.append(
                f"{block['behind_count']} commit(s) behind {block['base_ref']}"
            )
        if block["has_conflicts"] is True:
            detail.append("merged tree has textual conflicts")
        typer.echo(f"Merge check: STALE — {'; '.join(detail)}.")
        typer.echo(
            f"  Run `anvil merge-check {block['task_id']} --run-checks` "
            "after rebasing to re-verify."
        )
    elif not block["remote_checked"]:
        typer.echo(
            f"Merge check: local base '{block['base_ref']}' used "
            f"({block['base_reason']})."
        )


def _observed_files_block(
    task_id: str,
    backend: Backend,
    cwd: Path | None,
    merge_block: dict[str, Any] | None = None,
    *,
    claim: Any = None,
    reported_files: list[str] | None = None,
) -> dict[str, object]:
    """Files the task's branch committed since its base, compared with the
    claim's ``expected_files`` and the evidence's ``files_changed`` (#299).

    Advisory report block (and at ``submit``, the source of the persisted
    ``observed_files`` list on the evidence record): whatever goes wrong the
    result is ``{"skipped": reason}``, never an exception in ``submit`` or
    ``apply``. Uncommitted work is not observed.

    The scope, the reported list and the branch come from *claim* and
    *reported_files* when supplied (during ``submit`` before the event is
    appended), or from the task's latest evidence and the claim it was submitted
    under; a claim with no recorded
    branch falls back to the merge check's lookup. *merge_block* is the report
    ``_merge_check_block`` built, whose base is reused. Without one (`submit`;
    `apply` with ``merge_check: off`` or ``--reject``), or when it found no
    branch, the base is resolved here from the refs as they stand: no fetch.

    That base is one of three candidates, with the local default branch and
    the commit the task's first claim on this branch started from:
    ``nearest_base`` keeps the one the branch is the fewest commits ahead of,
    so a base that lags behind where the branch really started does not pass
    its commits off as the task's. The first claim, not the evidence's: a
    later claim attached to the same branch starts at commits the task
    already made there.

    git names files from the top of the checkout, a claim and a report from
    the project. The project is the directory that holds its state when that
    is where git runs (in-repository state, ``ANVIL_ROOT``), and the checkout
    itself otherwise (home workspace), so the names are translated before
    they are compared.
    """
    try:
        from anvil.claims.conflicts import compare_observed_files
        from anvil.cli.merge_check import _branch_for_task
        from anvil.git_ops.freshness import (
            _local_default_branch,
            changed_files,
            nearest_base,
            repository_top,
            resolve_base,
        )

        evidence = (
            backend.get_latest_evidence(task_id)
            if claim is None or reported_files is None
            else None
        )
        if claim is None:
            claim = backend.get_claim(evidence.claim_id) if evidence is not None else None
        if claim is not None and (
            claim.bundle_claim_id is not None or claim.root_set is not None
        ):
            # One branch for a whole bundle, several repositories for a root
            # set: neither diff says what this one task changed.
            return {"skipped": "the claim belongs to a bundle or a root set"}
        project_root = _resolve_project_dir(cwd)
        branch = (claim.branch if claim is not None else None) or _branch_for_task(
            backend, task_id, project_root
        )
        if branch is None:
            return {"skipped": "no branch recorded for this task"}
        if merge_block is None or "skipped" in merge_block:
            base = resolve_base(project_root, fetch=False)
            base_ref, base_reason = base.ref, base.reason
        else:
            base_ref, base_reason = merge_block["base_ref"], merge_block["base_reason"]
        first = min(
            (c for c in backend.task_action_context(task_id)[0] if c.branch == branch),
            key=lambda c: c.generation,
            default=None,
        )
        started = first.git_metadata if first is not None else None
        base_ref = (
            nearest_base(
                branch,
                [
                    base_ref,
                    _local_default_branch(project_root),
                    started.claim_start_sha if started is not None else None,
                ],
                cwd=project_root,
            )
            or base_ref
        )
        if base_ref is None:
            return {"skipped": f"no base ref ({base_reason})"}
        files, why = changed_files(base_ref, branch, cwd=project_root)
        if files is None:
            return {"skipped": why}
        if not files:
            # Not "every reported file is unchanged": the work may simply be
            # uncommitted.
            return {
                "skipped": f"'{branch}' has no committed change that {base_ref} lacks "
                "(not committed, or already merged?)"
            }
        top = repository_top(project_root) or project_root
        project = project_root if _resolve_base_dir(cwd) == project_root else top
        prefix = project.relative_to(top).as_posix()
        # A full path reported from the checkout the claim was made in (its own
        # worktree, or one added by hand) names the same file when the evidence
        # is read from another checkout of the project. The deepest checkout is
        # tried first: a worktree can sit inside another checkout.
        tops = [top]
        if claim is not None:
            made_in = claim.git_metadata.target_path if claim.git_metadata is not None else None
            tops += [Path(p).resolve() for p in (claim.worktree_path, made_in) if p]
            tops.sort(key=lambda checkout: len(checkout.parts), reverse=True)
        return {
            "branch": branch,
            "base_ref": base_ref,
            **compare_observed_files(
                [_from_top(name, prefix) for name in files],
                claim.expected_files if claim is not None else [],
                [
                    _project_relative(path, tops, prefix)
                    for path in (
                        reported_files
                        if reported_files is not None
                        else (evidence.files_changed if evidence is not None else [])
                    )
                ],
            ),
        }
    except Exception as exc:  # noqa: BLE001 — advisory: never break submit/apply
        return {"skipped": f"files not observed ({type(exc).__name__}: {exc})"}


def _from_top(name: str, prefix: str) -> str:
    """*name*, relative to the top of a checkout, as a path relative to the
    project directory *prefix* names there ("." for the top itself). A file
    outside that directory starts with ``../``."""
    import posixpath

    # Anchored at "/" so that the result owes nothing to the shell's directory.
    return posixpath.relpath(f"/{name}", f"/{prefix}")


def _project_relative(path: str, tops: list[Path], prefix: str) -> str:
    """An absolute *path* inside one of the checkouts at *tops* as
    ``_from_top`` names it. Any other path as it was written."""
    import os

    if os.path.isabs(path):
        for spelling in (path, os.path.realpath(path)):
            for top in tops:
                try:
                    return _from_top(Path(spelling).relative_to(top).as_posix(), prefix)
                except ValueError:
                    continue
    return path


def _echo_observed_files_block(block: dict[str, Any]) -> None:
    """Human-mode rendering of the observed-files block. Quiet when it was
    skipped or found nothing to report; JSON carries the block either way."""
    from anvil.cli.merge_check import _MAX_FILES_SHOWN, _inert

    findings = [
        (label, block[key], block[f"{key}_count"])
        for key, label in (
            ("outside_scope", "Outside the claim's expected files"),
            ("reported_not_changed", "Reported but not changed"),
            ("changed_not_reported", "Changed but not reported"),
        )
        if block.get(f"{key}_count")
    ]
    if not findings:
        return
    base = str(block["base_ref"])
    if len(base) in (40, 64) and not base.strip("0123456789abcdef"):
        base = base[:12]  # a commit id, not a ref name
    typer.echo(
        f"Observed files (advisory): {block['files_count']} file(s) committed on "
        f"'{_inert(block['branch'])}' since {_inert(base)}."
    )
    for label, paths, count in findings:
        if not paths:  # nothing was reported: said once, not once per file
            typer.echo("  None of them were reported.")
            continue
        shown = [_inert(path) for path in paths[:_MAX_FILES_SHOWN]]
        if count > len(shown):
            shown.append(f"+{count - len(shown)} more")
        typer.echo(f"  {label} ({count}): {', '.join(shown)}")


def _claim_verdict_block(
    task: object,
    evidence: object,
    cwd: Path | None,
    *,
    require_success: bool = False,
) -> object:
    """GateVerdict for tasks that declare an evidence CONTRACT, else None.

    evidence-contracts:T005 — the contract surface is task.claims or
    artifact_assertions (auto-strict per the locked decision); command-
    proof-only tasks keep the advisory/strict_evidence behavior. The gate
    remains advisory for informational calls. Strict or preview-bound approval
    must refuse when its required verifier cannot run.
    """
    has_contract = bool(
        getattr(task, "claims", None)
        or task.verification.artifact_assertions  # type: ignore[attr-defined]
    )
    # T006 review MUST-FIX: an affirmative non-completion category is itself
    # a gate trigger — blocked/diagnostic evidence on a contract-less task
    # must reach the apply gate, not be silently approvable.
    category_value = getattr(evidence, "category", None)
    affirmative_category = bool(
        category_value is not None and str(category_value) != "completion"
    )
    if not has_contract and not affirmative_category:
        return None
    try:
        from anvil.review.gates import evaluate_claims

        project_root = _resolve_project_dir(cwd)
        return evaluate_claims(task, evidence, project_root=project_root)
    except Exception as exc:  # noqa: BLE001 — preserve advisory reporting
        if require_success:
            raise RuntimeError("Required claim verification could not run.") from exc
        typer.echo(
            "Warning: claim gate could not run (internal error); "
            "contract enforcement skipped for this call.",
            err=True,
        )
        return None


def _verdict_json(verdict: object) -> dict[str, object] | None:
    if verdict is None:
        return None
    return {
        "overall": verdict.overall,  # type: ignore[attr-defined]
        "claims": [
            {
                "claim": c.claim,
                "verdict": c.verdict,
                "missing": list(c.missing),
                "proof_missing": list(c.proof_missing),
                "failures": list(c.failures),
            }
            for c in verdict.claims  # type: ignore[attr-defined]
        ],
    }


def _echo_intent_warnings(warnings: list[str]) -> None:
    """Advisory intent/evidence-mismatch block (T008). Silent when empty."""
    if not warnings:
        return
    typer.echo("Intent check (advisory):")
    for w in warnings:
        typer.echo(f"  - {w}")


def _echo_claim_verdict(verdict: object) -> None:
    """Human rendering, grouped by claim. Quiet when everything passed."""
    if verdict is None:
        return
    for cv in verdict.claims:  # type: ignore[attr-defined]
        label = cv.claim or "(task)"
        if cv.verdict == "passed":
            typer.echo(f"Claim {label}: PROVEN")
            continue
        typer.echo(f"Claim {label}: {cv.verdict.upper()}")
        for item in cv.failures:
            typer.echo(f"  - failed: {item}")
        for item in cv.missing:
            typer.echo(f"  - missing: {item}")
        for item in cv.proof_missing:
            typer.echo(f"  - proof not attached: {item}")

def _compute_next_ready(
    backend: object, actor: str, *, prd_id: str | None = None
) -> dict[str, object] | None:
    """Return a compact descriptor of the next claimable task, or None (T014).

    Reuses ``ClaimManager.next_ready_excluding_active_files`` so the suggestion
    respects dependencies, active claims, conflict groups AND file-conflict
    exclusions. Shape mirrors the MCP ``next_ready`` field: {id, title,
    priority}. Returns None when no task is claimable.
    """
    from anvil.claims.manager import ClaimManager
    from anvil.clock import SystemClock

    manager = ClaimManager(backend, SystemClock(), actor=actor)  # type: ignore[arg-type]
    task = manager.next_ready_excluding_active_files(prd_id=prd_id)
    if task is None:
        return None
    return {
        "id": task.id,
        "title": task.title,
        "priority": task.priority.value,
    }


# ---------------------------------------------------------------------------
# packet subcommand
# ---------------------------------------------------------------------------


def _save_packet(state_dir: Path, task_id: str, fmt: str, work_packet: Any) -> tuple[Path, str]:
    """Write the packet under ``packets/`` and return its path and text. A path
    that cannot be written ends the command in one line, not in a traceback."""
    packets_dir = state_dir / "packets"
    if fmt == "json":
        out_path = packets_dir / f"{safe_path_component(task_id)}.json"
        content = json.dumps(work_packet.json_data, indent=2)
    else:
        out_path = packets_dir / f"{safe_path_component(task_id)}.md"
        content = work_packet.markdown
    try:
        packets_dir.mkdir(exist_ok=True)
        out_path.write_text(content, encoding="utf-8")
    except OSError as exc:
        typer.echo(
            f"Error: could not write the packet to {out_path} ({exc.strerror or exc}).",
            err=True,
        )
        raise typer.Exit(code=1) from exc
    return out_path, content


def packet(
    task_id: str = typer.Argument(..., help="Task ID to render a work packet for (e.g. T001)."),  # noqa: B008
    bundle_mode: bool = typer.Option(  # noqa: B008
        False,
        "--bundle",
        help="Render an aggregate execution-bundle packet.",
    ),
    fmt: str = typer.Option(  # noqa: B008
        "md",
        "--format",
        "-f",
        help="Output format: md (default) or json.",
    ),
    attempt: bool = typer.Option(  # noqa: B008
        False, "--attempt",
        help="Read recorded attempt facts without writing a packet or reaping claims.",
    ),
    observation_at: str | None = typer.Option(  # noqa: B008
        None, "--observation-at",
        help="Explicit UTC observation for advisory lease and timing facts.",
    ),
    prd: str | None = PRD_OPTION,
    cwd: Path | None = typer.Option(  # noqa: B008
        None,
        "--cwd",
        help=(
            "Project directory. Defaults to ANVIL_ROOT when set, else the current "
            "working directory."
        ),
        hidden=True,
    ),
) -> None:
    """Render a work packet for TASK_ID and write it to .anvil/packets/.

    ``--prd`` (T019) asserts the task belongs to the named PRD partition: an
    explicit ``--prd``/``$ANVIL_PRD`` that doesn't match the task's ``prd_id``
    is a not-found error (the ``get_task`` lookup is unscoped because task IDs
    are globally unique). Omitting it keeps the pre-T019 behaviour unchanged.
    """
    from anvil.context.packets import fast_lane_packet, render_packet

    if attempt:
        if fmt not in {"md", "json"}:
            fail("packet", "Attempt format must be md or json.", code="bad_request")
        from anvil.attempt_view import read_attempt_view
        from anvil.project_snapshot import ProjectSnapshotError

        try:
            result = read_attempt_view(
                _resolve_state_dir(cwd), task_id, prd_id=prd,
                observation_at=observation_at, bundle=bundle_mode,
            )
        except StateRootError:
            fail("packet", "Project state is unavailable.", code="state_unavailable")
        except ProjectSnapshotError as exc:
            diagnostic = exc.error.model_dump(mode="json")
            fail_with("packet", diagnostic.pop("message"),
                      code=diagnostic.pop("code"), extra=diagnostic)
        typer.echo(json.dumps(result, indent=2 if fmt == "md" else None))
        return
    if observation_at is not None:
        fail("packet", "--observation-at requires --attempt.", code="bad_request")
    state_dir = _resolve_state_dir(cwd)
    _require_state_dir(state_dir)

    root_set_claim = None
    backend = _open_backend(state_dir, project_root=_resolve_project_dir(cwd))
    try:
        _reap_stale_claims(backend)

        if bundle_mode:
            from anvil.bundles.manager import BundleError, BundleManager
            from anvil.clock import SystemClock

            execution_bundle = backend.get_bundle(task_id)
            if execution_bundle is None:
                typer.echo(f"Error: bundle '{task_id}' not found.", err=True)
                raise typer.Exit(code=1)
            try:
                work_packet = BundleManager(
                    backend,
                    SystemClock(),
                    actor=execution_bundle.coordinator,
                    project_root=_resolve_project_dir(cwd),
                ).packet(task_id)
            except BundleError as exc:
                typer.echo(f"Error: {exc}", err=True)
                raise typer.Exit(code=1) from exc
            out_path, content = _save_packet(state_dir, task_id, fmt, work_packet)
            # JSON stdout is the packet alone, so it can be piped to a parser.
            typer.echo(f"Wrote packet to {out_path}", err=fmt == "json")
            if fmt != "json":
                typer.echo("")
            typer.echo(content)
            return

        # Fetch the task.
        task = backend.get_task(task_id)
        if task is None:
            typer.echo(f"Error: task '{task_id}' not found.", err=True)
            raise typer.Exit(code=1)

        # T019: when a PRD is explicitly named, assert the task lives in that
        # partition (get_task is unscoped because task IDs are unique). Collapse
        # the default sentinel ('prd') so `--prd prd` matches a task stored with
        # prd_id='default' instead of raising a false mismatch.
        if prd:
            scoped_prd_id = canonical_prd_id(resolve_prd_id(backend, prd))
            if task.prd_id and task.prd_id != scoped_prd_id:
                typer.echo(
                    f"Error: task '{task_id}' belongs to PRD '{task.prd_id}', "
                    f"not '{scoped_prd_id}'.",
                    err=True,
                )
                raise typer.Exit(code=1)

        # Fetch the parent feature via the Backend protocol.
        feature = backend.get_feature(task.feature_id)
        from anvil.context.packets import relevant_assumptions

        task_assumptions = relevant_assumptions(
            backend.get_prd_for_task(task), feature
        )

        # Split dependencies into completed and open.
        from anvil.state.models import Task

        dependencies_completed: list[Task] = []
        dependencies_open: list[Task] = []
        if task.dependencies:
            dep_tasks = [backend.get_task(dep_id) for dep_id in task.dependencies]
            for dep in dep_tasks:
                if dep is None:
                    continue
                if dep.status.value == "done":
                    dependencies_completed.append(dep)
                else:
                    dependencies_open.append(dep)

        # Fetch the active claim for this task, if any.
        active_claim = None
        for claim in backend.list_active_claims():
            if claim.task_id == task_id:
                active_claim = claim
                break
        root_set_claim = (
            active_claim
            if active_claim is not None and active_claim.root_set is not None
            else None
        )

        # T017 — surface prior deferred / failed-review findings whose files
        # overlap this task's files. The concrete claim (if any) carries the
        # agent's declared ``expected_files``; before a claim exists we fall back
        # to the planner-populated ``likely_files`` overlap hint on the task.
        from anvil.review.gates import deferred_findings_for_files

        overlap_files = (
            active_claim.expected_files
            if active_claim is not None and active_claim.expected_files
            else task.likely_files
        )
        deferred = deferred_findings_for_files(
            backend.list_reviews(),
            backend.list_tasks(),
            backend.list_evidence(),
            overlap_files,
        )

        # T020 — route the fast-lane from the project's config thresholds when a
        # config is available; fall back to the renderer's built-in defaults
        # (via render_packet) when there is no/broken config.yaml.
        cfg = _load_config_optional(state_dir)
        if cfg is not None:
            work_packet = fast_lane_packet(
                task,
                cfg,
                feature=feature,
                dependencies_completed=dependencies_completed,
                dependencies_open=dependencies_open,
                related_decisions=None,  # Phase 6+ wiring
                active_claim=active_claim,
                assumptions=task_assumptions,
                deferred_findings=deferred,
            )
        else:
            work_packet = render_packet(
                task,
                feature=feature,
                dependencies_completed=dependencies_completed,
                dependencies_open=dependencies_open,
                related_decisions=None,  # Phase 6+ wiring
                active_claim=active_claim,
                assumptions=task_assumptions,
                deferred_findings=deferred,
            )
    finally:
        backend.close()

    # Re-open only for the owner-authorized sidecar write.  The first reader
    # was deliberately closed before this point; the second authoritative read
    # happens under global -> State ordering and defeats stale packet claims.
    use_backend = (
        _open_backend(state_dir, project_root=_resolve_project_dir(cwd))
        if root_set_claim is not None else None
    )
    try:
        from contextlib import nullcontext

        from anvil.roots.registry import root_set_use_authorized

        use_context = (
            root_set_use_authorized(root_set_claim.root_set, backend=use_backend)
            if root_set_claim is not None
            else nullcontext()
        )
        with use_context:
            out_path, content = _save_packet(state_dir, task_id, fmt, work_packet)
    finally:
        if use_backend is not None:
            use_backend.close()
    # JSON stdout is the packet alone, so it can be piped to a parser.
    typer.echo(f"Wrote packet to {out_path}", err=fmt == "json")
    if fmt != "json":
        typer.echo("")
    # Echo the rendered content matching the selected format. Greptile PR #41
    # flagged that we always echoed markdown regardless of --format, so
    # `packet --format json` printed markdown to stdout while writing JSON to
    # the file — confusing for any caller piping the output downstream.
    typer.echo(content)


# ---------------------------------------------------------------------------
# submit subcommand
# ---------------------------------------------------------------------------


def _split_repeatable(values: list[str]) -> list[str]:
    """Normalize a repeatable comma-aware option into a clean list of values.

    The flag is repeatable (``multiple=True`` semantics), so each occurrence is
    one value. When the flag is passed exactly once, its value is split on
    commas to preserve backward compatibility with the legacy comma-joined
    form. When it is passed more than once, each occurrence is kept verbatim so
    that values containing embedded commas survive intact (CL-2).
    """
    if len(values) == 1:
        return [v.strip() for v in values[0].split(",") if v.strip()]
    return [v.strip() for v in values if v.strip()]


def submit(
    task_id: str = typer.Argument(..., help="Task ID to submit evidence for (e.g. T001)."),  # noqa: B008
    category: str = typer.Option(  # noqa: B008
        "completion",
        "--category",
        help=(
            "Evidence role (evidence-contracts T006): completion (default), "
            "diagnostic, blocked, advisory, or promotion_quality. "
            "diagnostic/advisory evidence can never satisfy a completion "
            "claim; blocked records why the claim could not be proven."
        ),
    ),
    commands: list[str] = typer.Option(  # noqa: B008
        ...,
        "--commands",
        help=(
            "Verification command(s) that were run. Repeatable: pass --commands "
            "once per command (one occurrence == one value, so commands with "
            "embedded commas survive intact). A single occurrence is still split "
            "on commas for backward compatibility."
        ),
    ),
    files_changed: list[str] = typer.Option(  # noqa: B008
        ...,
        "--files-changed",
        help=(
            "File path(s) modified. Repeatable: pass --files-changed once per "
            "path (one occurrence == one value, so paths with embedded commas "
            "survive intact). A single occurrence is still split on commas for "
            "backward compatibility."
        ),
    ),
    output_file: Path | None = typer.Option(  # noqa: B008
        None,
        "--output-file",
        help=(
            "Path to a file whose content will be used as the descriptive output "
            "excerpt. This never creates a typed command proof."
        ),
    ),
    command_proof_files: list[Path] | None = typer.Option(  # noqa: B008
        None,
        "--command-proof-file",
        help=(
            "Canonical JSON claim-bound command-proof artifact. Repeat for a "
            "batch; every artifact is validated before evidence is recorded."
        ),
    ),
    pr_url: str | None = typer.Option(  # noqa: B008
        None,
        "--pr-url",
        help="Pull request URL.",
    ),
    commit_sha: str | None = typer.Option(  # noqa: B008
        None,
        "--commit-sha",
        help="Commit SHA associated with this submission.",
    ),
    screenshots: str | None = typer.Option(  # noqa: B008
        None,
        "--screenshots",
        help=(
            "Comma-separated paths to screenshot files "
            "(for tasks with screenshot evidence requirements)."
        ),
    ),
    known_limitations: str | None = typer.Option(  # noqa: B008
        None,
        "--known-limitations",
        help="Known limitations or caveats.",
    ),
    actor: str | None = typer.Option(  # noqa: B008
        None,
        "--actor",
        help=(
            "Actor submitting evidence. Precedence: --actor > ANVIL_ACTOR > "
            "ANVIL_GATE_ACTOR > derived local identity."
        ),
    ),
    prd: str | None = PRD_OPTION,
    json_output: bool = JSON_OPTION,
    cwd: Path | None = typer.Option(  # noqa: B008
        None,
        "--cwd",
        help=(
            "Project directory. Defaults to ANVIL_ROOT when set, else the "
            "current working directory."
        ),
        hidden=True,
    ),
) -> None:
    """Record completion evidence for TASK_ID; auto-releases the active claim.

    With ``--json`` emits ``{"ok": true, "command": "submit", "data":
    {"evidence_id": "...", "claim_id": "...", "submitted_by": "...",
    "commands_run": [...], "files_changed": [...], "task": {...},
    "evidence_gate": {"passed": bool, "missing": [...]},
    "observed_files": {...},
    "next_ready": {"id", "title", "priority"} | null}}``. ``observed_files``
    (#299) is advisory: the files the claim branch committed since its base,
    with those outside the claim's ``expected_files`` and each way the list
    disagrees with ``--files-changed``, or ``{"skipped": reason}``. ``next_ready``
    (T014) names the next claimable task — dependency-, claim-, conflict-group-
    and file-overlap-aware — so the agent can chain straight into the next
    piece of work, or null when none is available. A missing active claim
    yields a ``{"ok": false, ...}`` envelope with exit 1.

    ``--prd`` (or ``$ANVIL_PRD``) asserts the task belongs to the named PRD
    partition, qualifies bare task IDs (e.g. ``T001`` → ``<prd>:T001``) for
    non-default PRDs while keeping explicit ``<prd>:T001`` references intact,
    and scopes ``next_ready`` to that PRD partition.
    """
    import uuid

    from anvil.clock import SystemClock
    from anvil.state.backend import EventRejected

    resolved_actor = resolve_actor(actor)

    # T006 — validate the evidence role up front, naming the valid set.
    from anvil.state.models import EvidenceCategory

    valid_categories = [c.value for c in EvidenceCategory]
    if category not in valid_categories:
        message = (
            f"invalid --category {category!r}; valid values: "
            f"{', '.join(valid_categories)}."
        )
        if json_output:
            fail("submit", message, code="invalid_category")
        typer.echo(f"Error: {message}", err=True)
        raise typer.Exit(code=1)

    state_dir = _resolve_state_dir(cwd)
    _require_state_dir(state_dir, command="submit", json_output=json_output)

    backend = _open_backend(state_dir, project_root=_resolve_project_dir(cwd))
    try:
        clock = SystemClock()
        _reap_stale_claims(backend)

        scoped_prd_id: str | None = None
        if prd and prd.strip():
            try:
                scoped_prd_id = canonical_prd_id(resolve_prd_id(backend, prd))
            except PrdAmbiguityError as exc:
                if json_output:
                    fail("submit", str(exc), code="prd_ambiguous")
                typer.echo(f"Error: {exc}", err=True)
                raise typer.Exit(code=1) from exc
            if scoped_prd_id != "default" and ":" not in task_id:
                task_id = f"{scoped_prd_id}:{task_id}"
            scoped_task = backend.get_task(task_id)
            if scoped_task is not None:
                task_prd_id = canonical_prd_id(scoped_task.prd_id or "default")
                if task_prd_id != scoped_prd_id:
                    message = (
                        f"task '{task_id}' belongs to PRD '{task_prd_id}', "
                        f"not '{scoped_prd_id}'."
                    )
                    if json_output:
                        fail("submit", message, code="prd_mismatch")
                    typer.echo(f"Error: {message}", err=True)
                    raise typer.Exit(code=1)

        # Locate the active claim for this task.
        active_claims = backend.list_active_claims()
        task_claim = None
        for c in active_claims:
            if c.task_id == task_id:
                task_claim = c
                break

        if task_claim is None:
            if json_output:
                fail(
                    "submit",
                    f"no active claim found for task '{task_id}'. "
                    f"Run `anvil claim {task_id}` first.",
                    code="no_active_claim",
                )
            typer.echo(
                f"Error: no active claim found for task '{task_id}'. "
                f"Run `anvil claim {task_id}` first.",
                err=True,
            )
            raise typer.Exit(code=1)

        if task_claim.claimed_by != resolved_actor:
            message = actor_mismatch_message(
                owner=task_claim.claimed_by,
                actual=resolved_actor,
                action="Evidence submission",
            )
            if json_output:
                fail_with(
                    "submit",
                    message,
                    code="actor_mismatch",
                    extra=actor_mismatch_data(
                        owner=task_claim.claimed_by, actual=resolved_actor
                    ),
                )
            typer.echo(f"Error: {message}", err=True)
            raise typer.Exit(code=1)

        # Coordinated root-set claims have a dedicated owner CLI surface that
        # validates every frozen root fact under the global coordinator.  The
        # legacy submit path must never flatten those roots or crash on the
        # backend's direct-write guard.
        if task_claim.root_set is not None:
            message = (
                "root-set evidence must be submitted through "
                "`anvil roots submit-evidence` with its retained owner manifest."
            )
            if json_output:
                fail("submit", message, code="root_set_authorization_required")
            typer.echo(f"Error: {message}", err=True)
            raise typer.Exit(code=1)

        # Parse repeatable / comma-separated arguments. --commands and
        # --files-changed are repeatable (one occurrence == one value), so a
        # value containing commas survives intact when the flag is repeated.
        # A single occurrence is still split on commas for backward
        # compatibility with the legacy comma-joined form (CL-2).
        commands_list = _split_repeatable(commands)
        files_list = _split_repeatable(files_changed)
        proof_files = command_proof_files or []
        screenshots_list = (
            [p.strip() for p in screenshots.split(",") if p.strip()]
            if screenshots
            else []
        )

        # Read and truncate output file content if provided.
        output_excerpt: str | None = None
        if output_file is not None:
            try:
                raw = output_file.read_text(encoding="utf-8", errors="replace")
                output_excerpt = raw[:8000]
            except OSError as exc:
                typer.echo(
                    f"Warning: cannot read --output-file {output_file}: {exc}",
                    err=True,
                )

        # Build a unique evidence ID with "EV" prefix (mirrors ClaimManager UUID pattern).
        evidence_id = "EV" + uuid.uuid4().hex[:8].upper()

        # T008: external/subagent proofs are accepted only through the strict,
        # claim-bound artifact boundary. Load and verify the entire batch before
        # constructing the single evidence event so one refusal imports nothing.
        claim_bound_proofs: tuple[ClaimCommandProof, ...] = ()
        loaded_claim_proofs = []
        proof_task = None
        proof_project = None
        proof_project_root = None
        if proof_files:
            from anvil import signing
            from anvil.claims.command_proof_artifact import (
                ClaimCommandProofError,
                load_claim_command_proof,
                verify_claim_command_proof_batch,
            )
            from anvil.cli.proof import _default_trust_path

            try:
                # Refuse hostile batch shapes before opening even the first
                # artifact. The verifier repeats these limits over loaded bytes;
                # this adapter guard bounds I/O and diagnostics at the public edge.
                if len(proof_files) > MAX_CLAIM_COMMAND_PROOF_BATCH_ITEMS:
                    raise ClaimCommandProofError(
                        "batch_size",
                        "command proof batch is outside limits",
                    )
                total_file_bytes = 0
                for proof_file in proof_files:
                    total_file_bytes += proof_file.stat().st_size
                    if total_file_bytes > MAX_CLAIM_COMMAND_PROOF_BATCH_BYTES:
                        raise ClaimCommandProofError(
                            "batch_too_large",
                            "command proof batch exceeds its byte limit",
                        )
                trusted = signing.load_trust_list(_default_trust_path())
                for proof_file in proof_files:
                    with proof_file.open("rb") as stream:
                        loaded_claim_proofs.append(
                            load_claim_command_proof(
                                stream, trusted_issuers=trusted
                            )
                        )
                proof_task = backend.get_task(task_id)
                proof_project = backend.get_project()
                proof_project_root = _resolve_project_dir(cwd)
                if proof_task is None or proof_project is None:
                    raise ClaimCommandProofError(
                        "context_missing",
                        "command proof requires an initialized project and task",
                    )
            except (OSError, ClaimCommandProofError) as exc:
                code = str(getattr(exc, "code", "command_proof_error"))
                if json_output:
                    fail("submit", str(exc), code=code)
                typer.echo(f"Error: {exc}", err=True)
                raise typer.Exit(code=1) from exc

        # SL-3 / B48: reconcile the per-claim evidence buffer (real exit codes
        # captured by the PostToolUse hook) into typed CommandProofs — the
        # observed proofs the gate trusts.
        try:
            buffer_inspection = inspect_command_buffer(state_dir, task_claim.id)
            command_proofs = list(buffer_inspection.proofs)
        except CommandProofImportOverflow as exc:
            if json_output:
                fail("submit", str(exc), code=exc.code)
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1) from exc

        # Refresh time only after all artifact and compatibility-buffer I/O.
        # The backend repeats the lease check under its append lock; this early
        # revalidation gives CLI callers a bounded command-proof refusal too.
        now = clock.now()
        if proof_files:
            assert proof_task is not None
            assert proof_project is not None
            assert proof_project_root is not None
            try:
                claim_bound_proofs = verify_claim_command_proof_batch(
                    loaded_claim_proofs,
                    claim=task_claim,
                    task=proof_task,
                    project_id=proof_project.id,
                    project_root=proof_project_root,
                    actor=resolved_actor,
                    declared_commands=commands_list,
                    now=now,
                )
            except ClaimCommandProofError as exc:
                if json_output:
                    fail("submit", str(exc), code=str(exc.code))
                typer.echo(f"Error: {exc}", err=True)
                raise typer.Exit(code=1) from exc
        all_command_proofs = [*command_proofs, *claim_bound_proofs]

        # T007 — zero-proof mismatch warning: if verification-pattern commands
        # ran this session but NO typed proof attached, the capture hook and
        # this submit likely disagree on identity (the retro incident). Name
        # both identities and the buffer path so it is diagnosable, not silent.
        from anvil.review.gates import _contains_test_keyword

        ran_verification = any(
            _contains_test_keyword(cmd.lower()) for cmd in commands_list
        )
        # T007 — scope to a genuine identity MISMATCH (the field's namesake).
        # Firing for every hooks-less single-actor submit that ran a test
        # command would be noise for the majority who never opted into typed
        # proofs (review angle 4); the mismatch case is the diagnosable one.
        proof_mismatch_warning: str | None = None
        if (
            ran_verification
            and not command_proofs
            and task_claim.claimed_by != resolved_actor
        ):
            proof_mismatch_warning = (
                "verification commands ran but zero typed proofs attached "
                f"(claim actor {task_claim.claimed_by!r} vs session actor "
                f"{resolved_actor!r}); a captured proof would buffer under "
                f"{state_dir / '.evidence-buffer'}/ (per-claim "
                f"{task_claim.id}.json, or orphan.json under concurrency). "
                "The claim gate will treat command proofs as unmet."
            )

        # #299 — what the claim branch really committed, against the claim's
        # scope and the list being reported. Advisory and non-fatal; computed
        # once before appending so the event and evidence row persist the
        # observed list without fetching.
        observed_files = _observed_files_block(
            task_id,
            backend,
            cwd,
            claim=task_claim,
            reported_files=files_list,
        )
        raw_observed = observed_files.get("files")
        persisted_observed_files: list[str] | None = (
            [str(path) for path in raw_observed]
            if isinstance(raw_observed, list)
            else None
        )

        payload: dict[str, object] = {
            "task_id": task_id,
            "claim_id": task_claim.id,
            "submitted_by": resolved_actor,
            "evidence_id": evidence_id,
            # T006 — omit the default so no-category rows keep the pre-v9
            # byte shape (T010 discipline).
            **({"category": category} if category != "completion" else {}),
            "commands_run": commands_list,
            "files_changed": files_list,
            "output_excerpt": output_excerpt,
            "pr_url": pr_url,
            "commit_sha": commit_sha,
            "screenshots": screenshots_list,
            "known_limitations": known_limitations,
            "proofs": [p.model_dump(mode="json") for p in all_command_proofs],
            **(
                {"observed_files": persisted_observed_files}
                if persisted_observed_files is not None
                else {}
            ),
        }

        draft = EventDraft(
            timestamp=now,
            actor=resolved_actor,
            action="evidence.submitted",
            target_kind="task",
            target_id=task_id,
            payload_json=payload,
        )
        try:
            backend.append(
                draft,
                pre_log_check=lambda: require_buffer_unchanged(
                    state_dir, task_claim.id, buffer_inspection,
                ),
            )
        except CommandProofImportOverflow as exc:
            if json_output:
                fail("submit", str(exc), code=exc.code)
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        except EventRejected as exc:
            # The engine re-judges the claim under the append lock, so a claim
            # released, reaped, or expired after the lookup above is refused
            # here rather than receiving evidence.
            if json_output:
                fail("submit", str(exc), code="event_rejected")
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1) from exc

        # Fetch the fresh task state and evidence for gates summary.
        fresh_task = backend.get_task(task_id)

        # T014: compute the next claimable task while the backend is still open
        # (the JSON envelope is emitted after the finally-block closes it). The
        # suggestion is dep/claim/conflict-group/file-overlap aware, and the
        # submitting actor's own (now-released) claim is excluded from the
        # file-conflict check so chained work on the same files stays eligible.
        next_ready = _compute_next_ready(
            backend, resolved_actor, prd_id=scoped_prd_id
        )
    finally:
        backend.close()

    # Compute the evidence gate once — used by both the JSON envelope and the
    # human gate-summary block below. Failures here are non-fatal (the gate is
    # informational); ``gate`` stays None and is reported as null / skipped.
    gate: tuple[bool, list[str]] | None = None
    legacy_missing: list[str] = []
    claim_bound_missing: list[str] = []
    if fresh_task is not None:
        try:
            from anvil.review.gates import evidence_complete
            from anvil.state.models import Evidence

            evidence_obj = Evidence(
                id=evidence_id,
                task_id=task_id,
                claim_id=task_claim.id,
                commands_run=commands_list,
                output_excerpt=output_excerpt,
                files_changed=files_list,
                pr_url=pr_url,
                commit_sha=commit_sha,
                screenshots=screenshots_list,
                known_limitations=known_limitations,
                proofs=all_command_proofs,
                category=category,
                observed_files=persisted_observed_files,
                submitted_at=now,
                submitted_by=resolved_actor,
            )
            gate = evidence_complete(fresh_task, evidence_obj)
            from anvil.review.gates import evidence_missing_details

            legacy_missing, claim_bound_missing = evidence_missing_details(
                fresh_task, evidence_obj
            )
            # evidence-contracts:T005 — show the contract verdict at submit
            # so the agent sees unproven claims BEFORE review.
            submit_verdict = _claim_verdict_block(fresh_task, evidence_obj, cwd)
        except Exception:  # noqa: BLE001
            gate = None  # gate summary is informational; never block the command
            submit_verdict = None

    if json_output:
        emit_success(
            "submit",
            {
                "evidence_id": evidence_id,
                "claim_id": task_claim.id,
                "submitted_by": resolved_actor,
                "commands_run": commands_list,
                "files_changed": files_list,
                "pr_url": pr_url,
                "commit_sha": commit_sha,
                "task": dump_model(fresh_task) if fresh_task is not None else None,
                "evidence_gate": (
                    {"passed": gate[0], "missing": gate[1]}
                    if gate is not None
                    else None
                ),
                "claim_verdict": _verdict_json(submit_verdict),  # T005
                "proof_mismatch_warning": proof_mismatch_warning,  # T007
                "claim_bound_command_proofs": _claim_command_proof_receipts(
                    claim_bound_proofs
                ),
                "hook_command_proofs": _hook_command_proof_receipts(
                    command_proofs
                ),
                "missing_claim_bound_proofs": claim_bound_missing,
                "missing_legacy_evidence": legacy_missing,
                "observed_files": observed_files,  # #299 — advisory
                "next_ready": next_ready,
                "actor_identity": actor_identity_data(resolved_actor),
            },
        )
        return

    typer.echo(f"Evidence submitted for task '{task_id}'.")
    typer.echo(f"  Evidence ID:  {evidence_id}")
    typer.echo(f"  Claim ID:     {task_claim.id} (auto-released)")
    typer.echo(f"  Submitted by: {safe_actor_label(resolved_actor)}")
    typer.echo(f"  Commands:     {commands_list}")
    typer.echo(f"  Files:        {files_list}")
    if pr_url:
        typer.echo(f"  PR URL:       {pr_url}")
    if commit_sha:
        typer.echo(f"  Commit SHA:   {commit_sha}")
    if claim_bound_proofs:
        typer.echo(
            f"  Claim-bound proofs: {len(claim_bound_proofs)} "
            "(validated; see --json for trust receipts)"
        )
    if command_proofs:
        typer.echo(f"  Claim-bound hook proofs: {len(command_proofs)}")
    typer.echo("")
    typer.echo(f"Task '{task_id}' status → needs_review.")
    if category == "blocked":
        typer.echo(
            "Category 'blocked' recorded: the claim could not be proven. "
            "Consider `anvil release` or holding the task rather than "
            "approving — a blocked submission always refuses the claim gate."
        )
    typer.echo(f"Run `anvil apply {task_id}` when ready for human review.")

    # Gate summary: reuse the gate computed above.
    if gate is not None:
        passed, missing = gate
        if passed:
            typer.echo("Evidence gate: PASSED — all required evidence present.")
        else:
            typer.echo("Evidence gate: INCOMPLETE")
            if legacy_missing:
                typer.echo("  Missing descriptive required_evidence:")
                for item in legacy_missing:
                    typer.echo(f"    - {item}")
            if claim_bound_missing:
                typer.echo("  Missing typed required_proofs:")
                for item in claim_bound_missing:
                    typer.echo(f"    - {item}")
                typer.echo(
                    "  --output-file is descriptive only and cannot satisfy "
                    "typed proofs."
                )
    _echo_claim_verdict(submit_verdict)
    _echo_observed_files_block(observed_files)
    if proof_mismatch_warning is not None:
        typer.echo(f"Warning: {proof_mismatch_warning}", err=True)
    for line in actor_notice_lines(resolved_actor):
        typer.echo(line)


# ---------------------------------------------------------------------------
# apply subcommand
# ---------------------------------------------------------------------------


def apply(
    task_id: str = typer.Argument(..., help="Task ID to apply a review decision to (e.g. T001)."),  # noqa: B008
    approve: bool = typer.Option(  # noqa: B008
        False,
        "--approve",
        help="Approve: transition needs_review → accepted → done.",
    ),
    reject: bool = typer.Option(  # noqa: B008
        False,
        "--reject",
        help="Reject: transition needs_review → rejected → drafted.",
    ),
    reason: str | None = typer.Option(  # noqa: B008
        None,
        "--reason",
        help="Review notes; required when using --reject.",
    ),
    reason_code: str | None = typer.Option(  # noqa: B008
        None,
        "--reason-code",
        help=(
            "Enumerated rejection assertion. The engine derives the accounting "
            "category from persisted evidence/claim state; callers never choose it."
        ),
    ),
    quality_finding: list[str] | None = typer.Option(  # noqa: B008
        None,
        "--quality-finding",
        help="Typed quality finding code; repeat for multiple findings.",
    ),
    reviewer: str | None = typer.Option(  # noqa: B008
        None,
        "--reviewer",
        help="Reviewer identity; defaults to $ANVIL_ACTOR, $USER, or 'human'.",
    ),
    invalidate_accepted: Path | None = typer.Option(  # noqa: B008
        None,
        "--invalidate-accepted",
        help="Reviewed exact accepted-attempt invalidation JSON; requires --reviewer.",
    ),
    invalidation_preview: bool = typer.Option(  # noqa: B008
        False,
        "--invalidation-preview",
        help="Read the exact accepted-attempt CAS binding without mutation.",
    ),
    strict: bool | None = typer.Option(  # noqa: B008
        None,
        "--strict/--no-strict",
        help=(
            "Enforce the completion-evidence gate: refuse --approve when "
            "required evidence is missing (exit 1). Overrides config "
            "strict_evidence for this invocation. Precedence: flag > "
            "ANVIL_STRICT_EVIDENCE > config > default (advisory). --reject "
            "is never affected."
        ),
    ),
    expected_evidence_id: str | None = typer.Option(  # noqa: B008
        None, "--expected-evidence-id", hidden=True,
        help="Require the exact evidence attempt shown in the review preview.",
    ),
    expected_task_updated_at: str | None = typer.Option(  # noqa: B008
        None, "--expected-task-updated-at", hidden=True,
        help="Require the exact task revision shown in the review preview.",
    ),
    json_output: bool = JSON_OPTION,
    cwd: Path | None = typer.Option(  # noqa: B008
        None,
        "--cwd",
        help=(
            "Project directory. Defaults to ANVIL_ROOT when set, else the "
            "current working directory."
        ),
        hidden=True,
    ),
) -> None:
    """Human review gate: transition needs_review → accepted (→ done) or → rejected (→ drafted).

    With ``--json`` emits ``{"ok": true, "command": "apply", "data": {...}}``.
    Both modes return the SAME ``data`` key set so a consumer can read the
    outcome uniformly: ``{task_id, status, decision, reviewer, reason,
    has_evidence, evidence_gate, task, next_ready, merge_check, observed_files,
    claim_verdict, intent_warnings, proof_path, rejection, rejection_metrics}``.
    ``observed_files`` (#299) is advisory and never gates: the files the task's
    branch committed since its base, with those outside the claim's
    ``expected_files`` and each way the list disagrees with the evidence's
    ``files_changed``, or ``{"skipped": reason}``.
    ``rejection`` contains immutable engine-derived rejection provenance and
    ``rejection_metrics`` contains the exact post-decision governor projection
    (both null outside a rejection). ``next_ready`` (T014)
    names the next claimable task — dependency-, claim-, conflict-group- and
    file-overlap-aware — or null when none is available. In review-only mode
    (neither
    --approve nor --reject) ``decision``/``reviewer``/``reason`` are null and
    ``status``/``task`` reflect the current needs_review task; with
    --approve/--reject ``decision``/``reviewer``/``reason`` are set and
    ``status``/``task`` reflect the post-apply task. Error paths (task not
    found, wrong status, both flags, --reject without --reason) yield a
    ``{"ok": false, ...}`` envelope with exit 1.

    Completion-evidence enforcement (T025/B25). When strict mode is in effect
    (``--strict`` flag, ``ANVIL_STRICT_EVIDENCE``, or ``strict_evidence: true`` in config;
    precedence: flag > env > config > default(False)), ``--approve`` REFUSES with exit 1 and the
    JSON error code ``evidence_incomplete`` (listing the missing required-
    evidence items) instead of transitioning the task to done. A complete gate,
    or a task that declares no ``required_evidence``, makes strict a no-op and
    apply proceeds normally. ``--reject`` is never affected. The DEFAULT (no
    flag, no env var, no config) keeps the historical advisory behaviour byte-for-byte:
    the gate is shown but approval proceeds.
    """
    import os

    preview_updated_at: datetime.datetime | None = None
    if expected_evidence_id is not None or expected_task_updated_at is not None:
        try:
            if (
                expected_evidence_id is None
                or not expected_evidence_id.strip()
                or len(expected_evidence_id) > 255
                or any(ord(character) < 32 for character in expected_evidence_id)
                or expected_task_updated_at is None
                or approve == reject
                or invalidation_preview
                or invalidate_accepted is not None
            ):
                raise ValueError
            preview_updated_at = datetime.datetime.fromisoformat(expected_task_updated_at)
            if preview_updated_at.tzinfo is None:
                raise ValueError
        except ValueError:
            message = (
                "Review preview requires --expected-evidence-id and a timezone-aware "
                "--expected-task-updated-at together with --approve or --reject."
            )
            if json_output:
                fail("apply", message, code="bad_request")
            typer.echo(f"Error: {message}", err=True)
            raise typer.Exit(code=1) from None

    state_dir = _resolve_state_dir(cwd)
    _require_state_dir(state_dir, command="apply", json_output=json_output)

    resolved_reviewer = (
        reviewer
        or (os.environ.get("ANVIL_ACTOR") or "").strip()
        or (os.environ.get("USER") or "").strip()
        or "human"
    )

    if invalidation_preview:
        from anvil.clock import SystemClock
        from anvil.state.backend import EventRejected
        from anvil.state.sqlite import (
            SchemaMismatch,
            SchemaProbeFailed,
            SqliteBackend,
            query_only_transaction,
        )

        try:
            if (
                approve
                or reject
                or reason
                or reason_code
                or quality_finding
                or invalidate_accepted is not None
            ):
                raise EventRejected(
                    "invalidation mode cannot be combined with ordinary review flags"
                )
            with query_only_transaction(state_dir / "state.db", state_dir / "events.jsonl") as (
                conn,
                _,
            ):
                reader = SqliteBackend(
                    db_path=str(state_dir / "state.db"),
                    events_path=str(state_dir / "events.jsonl"),
                    clock=SystemClock(),
                )
                data = reader.acceptance_invalidation_binding(task_id, connection=conn)
        except (OSError, ValueError, SchemaMismatch, SchemaProbeFailed, EventRejected) as exc:
            if json_output:
                fail("apply", str(exc), code="acceptance_invalidation_refused")
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        if json_output:
            emit_success("apply", data)
        else:
            typer.echo(json.dumps(data, indent=2))
        return

    backend = _open_backend(state_dir, project_root=_resolve_project_dir(cwd))
    try:
        _reap_stale_claims(backend)

        task = backend.get_task(task_id)
        if task is None:
            if json_output:
                fail("apply", f"task '{task_id}' not found.", code="not_found")
            typer.echo(f"Error: task '{task_id}' not found.", err=True)
            raise typer.Exit(code=1)

        if preview_updated_at is not None:
            preview_evidence = backend.get_latest_evidence(task_id)
            if (
                task.updated_at != preview_updated_at
                or preview_evidence is None
                or preview_evidence.id != expected_evidence_id
            ):
                message = "The task or evidence changed after preview; review it again."
                if json_output:
                    fail("apply", message, code="stale_preview")
                typer.echo(f"Error: {message}", err=True)
                raise typer.Exit(code=1)

        if invalidation_preview or invalidate_accepted is not None:
            from anvil.clock import SystemClock
            from anvil.roots.registry import RootSetError, RootSetRegistry
            from anvil.state.backend import EventRejected
            from anvil.state.payloads import AcceptedAttemptInvalidation

            try:
                if (
                    approve
                    or reject
                    or reason
                    or reason_code
                    or quality_finding
                    or (invalidation_preview and invalidate_accepted is not None)
                ):
                    raise EventRejected(
                        "invalidation mode cannot be combined with ordinary review flags"
                    )
                if invalidation_preview:
                    data = backend.acceptance_invalidation_binding(task_id)
                else:
                    if reviewer is None or not reviewer.strip():
                        raise EventRejected("invalidation requires an explicit --reviewer")
                    assert invalidate_accepted is not None
                    reference = AcceptedAttemptInvalidation.model_validate(
                        RootSetRegistry()._read_json_regular(invalidate_accepted, limit=65_536)
                    )
                    applied = backend.invalidate_task_acceptance(
                        task_id=task_id,
                        reviewer=reviewer,
                        reference=reference,
                        timestamp=SystemClock().now(),
                    )
                    result = backend.get_task(task_id)
                    assert result is not None
                    data = {
                        "task_id": task_id,
                        "status": result.status.value,
                        "invalidation": reference.model_dump(mode="json"),
                        "event_id": applied.id if applied is not None else None,
                        "already_retained": applied is None,
                    }
            except (OSError, ValueError, RootSetError, EventRejected) as exc:
                if json_output:
                    fail("apply", str(exc), code="acceptance_invalidation_refused")
                typer.echo(f"Error: {exc}", err=True)
                raise typer.Exit(code=1) from exc
            if json_output:
                emit_success("apply", data)
            else:
                typer.echo(json.dumps(data, indent=2))
            return
        if task.status.value != "needs_review":
            if json_output:
                fail(
                    "apply",
                    f"task '{task_id}' has status '{task.status.value}', "
                    "expected 'needs_review'. "
                    "Run `anvil submit` first to record completion evidence.",
                    code="invalid_status",
                )
            typer.echo(
                f"Error: task '{task_id}' has status '{task.status.value}', "
                "expected 'needs_review'. "
                "Run `anvil submit` first to record completion evidence.",
                err=True,
            )
            raise typer.Exit(code=1)

        if approve:
            bundle_blocker = backend.bundle_member_acceptance_blocker(task_id)
            if bundle_blocker is not None:
                if json_output:
                    fail("apply", bundle_blocker, code="bundle_review_required")
                typer.echo(f"Error: {bundle_blocker}", err=True)
                raise typer.Exit(code=1)

        # retro-opps T007 — cheap base-freshness probe alongside the evidence
        # gate. Computed once for review-only AND --approve; --reject is never
        # affected (rejecting a stale branch is exactly the right move).
        merge_mode, merge_block = (
            _merge_check_block(task_id, backend, state_dir, cwd)
            if not reject
            else ("off", None)
        )
        # #299 — what the branch really committed, shown wherever the merge
        # check is. Advisory on every path: it never gates a decision.
        observed_files = _observed_files_block(task_id, backend, cwd, merge_block)

        # evidence-contracts:T005 — per-claim contract verdict, computed once
        # for review-only AND --approve; --reject is never affected.
        require_verification = approve and (
            preview_updated_at is not None or _resolve_strict_evidence(strict, state_dir)
        )
        try:
            if require_verification and merge_mode == "strict" and merge_block is None:
                raise RuntimeError("Required merge verification could not run.")
            contract_verdict = (
                _claim_verdict_block(
                    task, backend.get_latest_evidence(task_id), cwd,
                    require_success=require_verification,
                )
                if not reject
                else None
            )
        except RuntimeError as exc:
            message = f"{exc} Task remains in needs_review."
            if json_output:
                fail("apply", message, code="verifier_unavailable")
            typer.echo(f"Error: {message}", err=True)
            raise typer.Exit(code=1) from exc

        # evidence-contracts:T008 — advisory intent linter, same lifecycle as
        # the verdict (review-only + approve, never on reject). Never gates.
        from anvil.review.gates import lint_intent

        intent_warnings = [] if reject else lint_intent(task)

        # Review-only mode: neither --approve nor --reject; show evidence summary.
        if not approve and not reject:
            # Fetch the latest evidence row for this task via the Backend protocol.
            evidence_obj = backend.get_latest_evidence(task_id)
            gate: tuple[bool, list[str]] | None = None
            if evidence_obj is not None:
                try:
                    from anvil.review.gates import evidence_complete

                    gate = evidence_complete(task, evidence_obj)
                except Exception:  # noqa: BLE001
                    gate = None

            if json_output:
                # T014: keep the unified key set — review-only mode reports the
                # same next_ready field as decision mode (state is unchanged, so
                # this is a read-only snapshot of the current next claimable task).
                review_only_next_ready = _compute_next_ready(
                    backend, resolved_reviewer
                )
                emit_success(
                    "apply",
                    {
                        "task_id": task_id,
                        "status": task.status.value,
                        "decision": None,
                        "reviewer": None,
                        "reason": None,
                        "has_evidence": evidence_obj is not None,
                        "next_ready": review_only_next_ready,
                        "evidence_gate": (
                            {"passed": gate[0], "missing": gate[1]}
                            if gate is not None
                            else None
                        ),
                        "task": dump_model(task),
                        "merge_check": merge_block,  # T007 — same block as --approve
                        "observed_files": observed_files,  # #299 — advisory
                        "claim_verdict": _verdict_json(contract_verdict),
                        "intent_warnings": intent_warnings,  # T008
                        # No decision in review-only mode, so no proof is emitted;
                        # carry the key (null) to keep the apply envelope uniform.
                        "proof_path": None,
                        "rejection": None,
                        "rejection_metrics": None,
                    },
                )
                return

            if evidence_obj is not None and gate is not None:
                passed, missing = gate
                typer.echo(f"Task '{task_id}' awaiting review (status: needs_review).")
                typer.echo("")
                if passed:
                    typer.echo("Evidence gate: PASSED — all required evidence present.")
                else:
                    typer.echo(
                        "Evidence gate: INCOMPLETE — missing items for required_evidence:"
                    )
                    for item in missing:
                        typer.echo(f"  - {item}")
            elif evidence_obj is not None:
                typer.echo(f"Task '{task_id}' awaiting review (status: needs_review).")
            else:
                typer.echo(f"Task '{task_id}' awaiting review (status: needs_review).")
                typer.echo("No evidence found — run `anvil submit` first.")
            _echo_merge_check_block(merge_block)
            _echo_observed_files_block(observed_files)
            _echo_claim_verdict(contract_verdict)
            _echo_intent_warnings(intent_warnings)
            typer.echo("")
            typer.echo(
                "Pass --approve to accept or --reject --reason TEXT to reject."
            )
            raise typer.Exit(code=0)

        # Mutual exclusion guard.
        if approve and reject:
            if json_output:
                fail(
                    "apply",
                    "pass either --approve or --reject, not both.",
                    code="bad_request",
                )
            typer.echo(
                "Error: pass either --approve or --reject, not both.",
                err=True,
            )
            raise typer.Exit(code=1)

        # --reject requires --reason.
        if reject and not reason:
            if json_output:
                fail(
                    "apply",
                    "--reject requires --reason TEXT.",
                    code="bad_request",
                )
            typer.echo(
                "Error: --reject requires --reason TEXT.",
                err=True,
            )
            raise typer.Exit(code=1)
        if not reject and (reason_code is not None or quality_finding):
            message = (
                "--reason-code and --quality-finding are valid only with --reject."
            )
            if json_output:
                fail("apply", message, code="bad_request")
            typer.echo(f"Error: {message}", err=True)
            raise typer.Exit(code=1)

        rejection_reason_code = RejectionReasonCode.unspecified_quality
        rejection_quality_findings: list[RejectionQualityFinding] = []
        if reject:
            try:
                if reason_code is not None:
                    rejection_reason_code = RejectionReasonCode(reason_code)
                elif quality_finding:
                    rejection_reason_code = RejectionReasonCode.quality_findings
                rejection_quality_findings = [
                    RejectionQualityFinding(code=RejectionQualityFindingCode(code))
                    for code in (quality_finding or [])
                ]
                # Revalidate the collection invariant (unique, bounded) through
                # the provenance model later; reject obvious duplicates here so
                # adapters return a stable pre-mutation request error.
                finding_codes = [finding.code for finding in rejection_quality_findings]
                if len(finding_codes) != len(set(finding_codes)):
                    raise ValueError("quality finding codes must be unique")
            except ValueError:
                allowed_reasons = ", ".join(code.value for code in RejectionReasonCode)
                allowed_findings = ", ".join(
                    code.value for code in RejectionQualityFindingCode
                )
                message = (
                    "invalid rejection provenance input; reason codes: "
                    f"{allowed_reasons}; quality finding codes: {allowed_findings}."
                )
                if json_output:
                    fail("apply", message, code="bad_request")
                typer.echo(f"Error: {message}", err=True)
                raise typer.Exit(code=1) from None

        # T025/B25 — completion-evidence ENFORCEMENT. Only --approve is gated;
        # --reject is never blocked (rejecting a task with missing evidence is
        # exactly the right move). When strict is in effect and the gate is
        # INCOMPLETE, refuse the approval BEFORE appending the task.applied
        # event, so the task stays in needs_review. A complete gate, or a task
        # with no required_evidence, makes this a no-op (strict_passed stays
        # True). The DEFAULT (flag absent, config absent/False) never enters the
        # refuse branch, so advisory behaviour is preserved byte-for-byte.
        if approve:
            strict_active = _resolve_strict_evidence(strict, state_dir)
            if strict_active:
                from anvil.review.gates import evidence_complete

                strict_evidence_obj = backend.get_latest_evidence(task_id)
                # No evidence at all when something is required is itself a
                # failure; gate against an evidence-less view by reusing the
                # gate with whatever the backend has. If required_evidence is
                # empty the gate passes (strict is a no-op).
                if strict_evidence_obj is not None:
                    gate_passed, gate_missing = evidence_complete(
                        task, strict_evidence_obj
                    )
                elif (
                    task.verification.required_evidence
                    or task.verification.required_proofs
                ):
                    # No evidence row at all but the task demands something —
                    # fail closed. Check BOTH surfaces (a planner-created task
                    # declares required_proofs, not required_evidence).
                    gate_passed, gate_missing = (
                        False,
                        list(task.verification.required_evidence)
                        + [r.label for r in task.verification.required_proofs],
                    )
                else:
                    gate_passed, gate_missing = True, []

                if not gate_passed:
                    if json_output:
                        # Error envelope with the stable code "evidence_incomplete"
                        # plus a structured "missing" list naming the unsatisfied
                        # required-evidence items. fail_with() prints to stdout
                        # and raises Exit(1).
                        from anvil.cli._json import fail_with

                        fail_with(
                            "apply",
                            f"strict evidence gate refused approval of task "
                            f"'{task_id}': required evidence is missing "
                            f"({', '.join(gate_missing)}). Task remains in "
                            "needs_review.",
                            code="evidence_incomplete",
                            extra={"missing": gate_missing},
                        )
                    typer.echo(
                        f"Error: strict evidence gate REFUSED approval of "
                        f"task '{task_id}': required evidence is missing. "
                        f"Task remains in needs_review.",
                        err=True,
                    )
                    for item in gate_missing:
                        typer.echo(f"  - {item}", err=True)
                    typer.echo(
                        "Submit the missing evidence and re-run, or use "
                        "--no-strict to override for this invocation.",
                        err=True,
                    )
                    raise typer.Exit(code=1)

            # retro-opps T007 — merge_check: strict refuses approval when the
            # branch is VERIFIABLY stale or conflicted, BEFORE the task.applied
            # event. Unverifiable probes (behind_count None) and offline
            # degradation never refuse — local-first. advisory/off never enter.
            if (
                merge_mode == "strict"
                and merge_block is not None
                and merge_block.get("stale")
            ):
                if json_output:
                    from anvil.cli._json import fail_with

                    fail_with(
                        "apply",
                        f"merge check refused approval of task '{task_id}': "
                        f"branch '{merge_block['branch']}' is stale against "
                        f"{merge_block['base_ref']}. Task remains in "
                        "needs_review.",
                        code="base_stale",
                        extra={
                            "merge_check": merge_block,
                            "observed_files": observed_files,
                        },
                    )
                typer.echo(
                    f"Error: merge check REFUSED approval of task '{task_id}': "
                    f"branch '{merge_block['branch']}' is stale against "
                    f"{merge_block['base_ref']}. Task remains in needs_review.",
                    err=True,
                )
                _echo_merge_check_block(merge_block)
                _echo_observed_files_block(observed_files)
                typer.echo(
                    "Rebase/merge the base and re-verify, or set "
                    "merge_check: advisory in config.yaml.",
                    err=True,
                )
                raise typer.Exit(code=1)

            # evidence-contracts:T005 — AUTO-STRICT: a task that declares an
            # evidence contract (claims / artifact assertions) is held to it,
            # independent of strict_evidence. Refuse BEFORE task.applied so
            # the task stays in needs_review. --reject is never gated.
            if contract_verdict is not None and contract_verdict.enforceable_unproven:
                unproven_names = [
                    cv.claim or "(task)"
                    for cv in contract_verdict.enforceable_unproven
                ]
                if json_output:
                    from anvil.cli._json import fail_with

                    fail_with(
                        "apply",
                        f"claim gate refused approval of task '{task_id}': "
                        f"unproven claim(s) {', '.join(unproven_names)}. "
                        "Task remains in needs_review.",
                        code="claim_unproven",
                        extra={"claim_verdict": _verdict_json(contract_verdict)},
                    )
                typer.echo(
                    f"Error: claim gate REFUSED approval of task '{task_id}': "
                    f"unproven claim(s): {', '.join(unproven_names)}. "
                    "Task remains in needs_review.",
                    err=True,
                )
                _echo_claim_verdict(contract_verdict)
                raise typer.Exit(code=1)

        from anvil.clock import SystemClock

        clock = SystemClock()
        now = clock.now()

        if approve:
            decision = "accepted"
        else:
            decision = "rejected"

        payload: dict[str, object] = {
            "schema_version": 1,
            "task_id": task_id,
            "reviewer": resolved_reviewer,
            "decision": decision,
            "notes": reason,
        }
        if preview_updated_at is not None:
            payload["expected_evidence_id"] = expected_evidence_id
            payload["expected_task_updated_at"] = preview_updated_at.isoformat()
        if approve:
            payload["bundle_review_guard_version"] = 1
            if expected_evidence_id is not None:
                payload["review_attempt_id"] = expected_evidence_id
            else:
                current_attempt = backend.get_latest_evidence(task_id)
                if current_attempt is not None:
                    payload["review_attempt_id"] = current_attempt.id
        rejection_provenance: TaskRejectionProvenance | None = None
        if reject:
            from anvil.state.backend import EventRejected

            try:
                rejection_provenance = backend.derive_task_rejection_provenance(
                    task_id,
                    reason_code=rejection_reason_code,
                    quality_findings=rejection_quality_findings,
                )
            except EventRejected as exc:
                if json_output:
                    fail("apply", str(exc), code="rejection_provenance_invalid")
                typer.echo(f"Error: {exc}", err=True)
                raise typer.Exit(code=1) from None
            payload["rejection"] = rejection_provenance.model_dump(mode="json")

        draft = EventDraft(
            timestamp=now,
            actor=resolved_reviewer,
            action="task.applied",
            target_kind="task",
            target_id=task_id,
            payload_json=payload,
        )
        from anvil.state.backend import EventRejected

        try:
            applied_event = backend.append(draft)
        except EventRejected as exc:
            if preview_updated_at is None:
                raise
            if json_output:
                fail("apply", str(exc), code="review_refused")
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1) from None

        # B48 part 2: on acceptance, emit a portable signed AcceptanceProof.
        # Best-effort and file-only (never blocks the accept, never touches
        # replayable state).
        proof_path: Path | None = None
        if approve and applied_event is not None:
            proof_path = emit_acceptance_proof(
                state_dir, backend, task_id, applied_event
            )

        # Re-fetch the post-transition task so the JSON envelope reports the
        # resulting status (done on approve; drafted on reject).
        result_task = backend.get_task(task_id)

        # Fetch the latest evidence + gate so the decision-mode JSON envelope
        # carries the SAME key set as review-only mode (has_evidence /
        # evidence_gate). Gate is evaluated against the pre-transition task
        # (which was needs_review and still holds the required_evidence list).
        decision_evidence = backend.get_latest_evidence(task_id)
        decision_gate: tuple[bool, list[str]] | None = None
        if decision_evidence is not None:
            try:
                from anvil.review.gates import evidence_complete

                decision_gate = evidence_complete(task, decision_evidence)
            except Exception:  # noqa: BLE001
                decision_gate = None

        # T014: name the next claimable task after this disposition (approving a
        # task to done can unblock dependents). Computed while the backend is
        # open; the JSON envelope below is emitted after the finally closes it.
        apply_next_ready = _compute_next_ready(backend, resolved_reviewer)
        rejection_metrics = (
            _rejection_metrics_block(
                backend,
                state_dir=state_dir,
                task_id=task_id,
                provenance=rejection_provenance,
                clock=clock,
                as_of=now,
            )
            if rejection_provenance is not None
            else None
        )
    finally:
        backend.close()

    if json_output:
        emit_success(
            "apply",
            {
                "task_id": task_id,
                "status": (
                    result_task.status.value if result_task is not None else None
                ),
                "decision": decision,
                "reviewer": resolved_reviewer,
                "reason": reason,
                "has_evidence": decision_evidence is not None,
                "evidence_gate": (
                    {"passed": decision_gate[0], "missing": decision_gate[1]}
                    if decision_gate is not None
                    else None
                ),
                "task": dump_model(result_task) if result_task is not None else None,
                "next_ready": apply_next_ready,
                "proof_path": str(proof_path) if proof_path is not None else None,
                "merge_check": merge_block,  # T007 — null when mode off/probe failed
                "observed_files": observed_files,  # #299 — advisory, never null
                "claim_verdict": _verdict_json(contract_verdict),  # T005
                "intent_warnings": intent_warnings,  # T008
                "rejection": (
                    rejection_provenance.model_dump(mode="json")
                    if rejection_provenance is not None
                    else None
                ),
                "rejection_metrics": rejection_metrics,
            },
        )
        return

    if approve:
        _echo_merge_check_block(merge_block)
        _echo_observed_files_block(observed_files)
        _echo_claim_verdict(contract_verdict)
        _echo_intent_warnings(intent_warnings)
        typer.echo(f"Task '{task_id}' approved by '{resolved_reviewer}' → done.")
        if proof_path is not None:
            typer.echo(f"  Signed proof: {proof_path}")
    else:
        typer.echo(
            f"Task '{task_id}' rejected by '{resolved_reviewer}' → drafted "
            "(rejection recorded; task returned to 'drafted' for rework)."
        )
        if reason:
            typer.echo(f"  Reason: {reason}")
        if rejection_provenance is not None:
            typer.echo(
                "  Classification: "
                f"{rejection_provenance.category.value} "
                f"(reason_code={rejection_provenance.reason_code.value}, "
                "counts_toward_accept_rate="
                f"{str(rejection_provenance.counts_toward_accept_rate).lower()})"
            )
            if rejection_metrics is not None:
                typer.echo(
                    "  Projected metrics: "
                    f"rate={rejection_metrics['rate']} "
                    f"numerator={rejection_metrics['numerator']} "
                    f"denominator={rejection_metrics['denominator']} "
                    f"window_days={rejection_metrics['window_days']} "
                    f"rejections={rejection_metrics['rejection_count']} "
                    f"required_floor={rejection_metrics['required_floor']}"
                )
                typer.echo(f"  Recovery: {rejection_metrics['guidance']}")


def evidence_preflight(
    task_id: str,
    prd: str | None = PRD_OPTION,
    observation_at: str | None = typer.Option(None, "--observation-at"),  # noqa: B008
    json_output: bool = JSON_OPTION,
    cwd: Path | None = typer.Option(None, "--cwd", hidden=True),  # noqa: B008
) -> None:
    """Read complete advisory command-proof coverage without changing State."""
    from anvil.attempt_view import read_evidence_preflight
    from anvil.project_snapshot import ProjectSnapshotError

    try:
        result = read_evidence_preflight(
            _resolve_state_dir(cwd), task_id, prd_id=prd, observation_at=observation_at,
        )
    except StateRootError:
        fail("evidence-preflight", "Project state is unavailable.", code="state_unavailable")
    except ProjectSnapshotError as exc:
        diagnostic = exc.error.model_dump(mode="json")
        fail_with("evidence-preflight", diagnostic.pop("message"),
                  code=diagnostic.pop("code"), extra=diagnostic)
    if json_output:
        emit_success("evidence-preflight", result)
    else:
        typer.echo(json.dumps(result, indent=2))
