"""Installed, isolated worker for human web actions; never execute reader argv as a writer."""

from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import os
import sqlite3
import sys
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from typing import Any

from anvil.cli._helpers import (
    _DEFAULT_PRD_IDS,
    PrdAmbiguityError,
    PrdSourceIngestError,
    _lease_manager_kwargs,
    _load_config_optional,
    _open_backend,
    _reap_stale_claims,
    _scores_complete,
    canonical_prd_id,
    ingest_prd_source_for_id,
    replace_prd_source_for_id,
    resolve_enrolled_state_dir,
    resolve_prd_id,
    selected_prd_source_path,
)
from anvil.clock import SystemClock
from anvil.execution import sync_directory
from anvil.project_snapshot import (
    _local_entity_id,
    captured_snapshot_transaction,
    snapshot_from_transaction,
)
from anvil.redaction import redact_secrets
from anvil.state.backend import EventRejected, SchemaProbeFailed, StateLocked
from anvil.state.models import ClaimStatus, EventDraft, PRDStatus, Task, TaskStatus
from anvil.state.sqlite import SqliteBackend, query_only_transaction
from anvil.task_actions import available_task_actions, revise_task, transition_task
from anvil.web import (
    _DISPATCH_OPERATIONS,
    BundleListRequest,
    ExecutionCapabilities,
    ExecutionOptions,
    ExecutionPreview,
    ExecutionStatus,
    Repository,
    WebError,
    _native_writer,
)

ACTION_LABELS = {
    "ready": ("Make ready", "ready"),
    "backlog": ("Return to backlog", "backlog"),
    "start": ("Start claimed work", "active"),
    "block": ("Mark blocked", "blocked"),
    "resume": ("Resume work", "active"),
    "approve": ("Approve and close", "closed"),
    "reject": ("Request changes", "backlog"),
    "close": ("Close without completion", "closed"),
}
RESOLUTIONS = [
    {"id": "duplicate", "label": "Duplicate"},
    {"id": "cancelled", "label": "Cancelled"},
    {"id": "wont_do", "label": "Won’t do"},
    {"id": "obsolete", "label": "Obsolete"},
    {"id": "cannot_reproduce", "label": "Cannot reproduce"},
]


@contextmanager
def _read_backend(
    repository: Repository,
    *, snapshot: bool = False,
) -> Iterator[tuple[SqliteBackend, sqlite3.Connection, Any]]:
    state_dir = resolve_enrolled_state_dir(Path(repository.root))
    transaction = (
        captured_snapshot_transaction(state_dir) if snapshot else
        query_only_transaction(state_dir / "state.db", state_dir / "events.jsonl")
    )
    with transaction as (
        connection,
        events_file,
    ):
        backend = SqliteBackend(
            db_path=str(state_dir / "state.db"),
            events_path=str(state_dir / "events.jsonl"),
            clock=SystemClock(),
            project_root=repository.root,
        )
        # Reuse typed query methods on the existing read-only transaction. No
        # initialize(), migrations, stale-claim reaping or second connection.
        backend._conn = connection
        try:
            project = backend.get_project()
            if project is None or project.id != repository.project_id:
                raise WebError("project_identity_changed", "Repository identity changed.")
            yield backend, connection, events_file
        finally:
            backend._conn = None


def _task_key(task: Task) -> str:
    return f"{task.prd_id}:{_local_entity_id(task.id, task.prd_id)}"


def _version(backend: SqliteBackend, task: Task) -> str:
    evidence = (
        backend.get_latest_evidence(task.id) if task.status == TaskStatus.needs_review else None
    )
    value = {"task": task.model_dump(mode="json"), "evidence": evidence.id if evidence else None}
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _actions(backend: SqliteBackend, task: Task, actor: str) -> list[dict[str, Any]]:
    actions = available_task_actions(backend, task, actor)
    if task.status == TaskStatus.needs_review:
        # These remain proposals: the existing apply command enforces the
        # evidence, review-attempt, bundle and configured merge gates on apply.
        if backend.bundle_member_acceptance_blocker(task.id) is None:
            actions.append("approve")
        actions.append("reject")
    return [
        {
            "id": action,
            "label": ACTION_LABELS[action][0],
            "column": ACTION_LABELS[action][1],
            "requires_reason": action in {"block", "reject", "close"},
        }
        for action in actions
    ]


def inspect_repository(repository: Repository, actor: str) -> dict[str, Any]:
    from anvil.cli.describe import API_VERSION
    from anvil.state.schema import get_schema_version

    with _read_backend(repository, snapshot=True) as (backend, connection, events_file):
        snapshot = snapshot_from_transaction(connection, events_file).model_dump(mode="json")
        snapshot.update(
            operation_id="state.project.snapshot",
            operation_version=1,
            output_schema_id="anvil.state.project-snapshot.v1",
            api_version=API_VERSION,
            schema_version=get_schema_version(),
            digest_algorithm="sha256",
            truncated=False,
        )
        tasks = backend.list_tasks()
        actions = {_task_key(task): _actions(backend, task, actor) for task in tasks}
        claims = {claim.task_id: claim for claim in backend.list_active_claims()}
        execution = {
            _task_key(task): {"run": (
                task.status == TaskStatus.ready
                or task.status in {TaskStatus.claimed, TaskStatus.in_progress}
                and task.id in claims and claims[task.id].claimed_by == actor
                and bool(claims[task.id].worktree_path)
            )} for task in tasks
        }
        versions = {
            _task_key(task): _version(backend, task) for task in tasks
            if actions[_task_key(task)] or execution[_task_key(task)]["run"]
        }
        closures = {
            _task_key(task): task.closure.model_dump(mode="json")
            for task in tasks
            if task.closure is not None
        }
        return {
            "snapshot": snapshot,
            "workflow": {
                "enabled": True,
                "reason": None,
                "actions": actions,
                "versions": versions,
                "closures": closures,
                "execution": execution,
                "review_blockers": {
                    _task_key(task): blocker for task in tasks
                    if task.status == TaskStatus.needs_review
                    and (blocker := backend.bundle_member_acceptance_blocker(task.id))
                },
            },
        }


def preview_action(repository: Repository, actor: str, request: dict[str, Any]) -> dict[str, Any]:
    with _read_backend(repository) as (backend, _, __):
        task_id = request["task_id"]
        prd_id = request["prd_id"]
        stored_id = task_id if prd_id == "default" else f"{prd_id}:{task_id}"
        task = backend.get_task(stored_id)
        if task is None or task.prd_id != prd_id:
            raise WebError("task_not_found", "Task does not belong to the selected campaign.")
        if _version(backend, task) != request["task_version"]:
            raise WebError("stale_preview", "This task changed. Refresh the board and try again.")
        action = request["action"]
        if action not in {item["id"] for item in _actions(backend, task, actor)}:
            raise WebError(
                "transition_refused", "This move is unavailable in the task’s current state."
            )
        evidence = backend.get_latest_evidence(task.id)
        details = [
            f"{task.prd_id} / {task_id}: {task.title}",
            f"Current status: {task.status.value}",
            f"Recorded actor: {actor}",
        ]
        if action == "approve":
            if evidence is None:
                raise WebError("evidence_missing", "Submit completion evidence before approval.")
            from anvil.review.gates import evidence_complete

            complete, missing = evidence_complete(task, evidence)
            if not complete:
                raise WebError(
                    "evidence_incomplete", "Required evidence missing: " + ", ".join(missing)
                )
            details += [
                f"Evidence: {evidence.id}",
                f"Submitted by: {evidence.submitted_by}",
                f"Commit: {evidence.commit_sha or 'not recorded'}",
                "Commands: " + "; ".join(evidence.commands_run),
                "Required evidence is present. Engine checks run again on confirmation.",
                "Approval records final acceptance. Confirm the required independent reviews "
                "and your project validation are complete.",
            ]
            if evidence.known_limitations:
                details.append("Known limitations: " + evidence.known_limitations)
        if action == "close":
            details.append(
                "This closes the task without claiming successful completion. "
                "Dependent tasks remain blocked until their dependencies are resolved."
            )
        return {
            "title": ACTION_LABELS[action][0],
            "details": [item[:8192] for item in details],
            "requires_reason": action in {"block", "reject", "close"},
            "resolutions": RESOLUTIONS if action == "close" else [],
            "requires_confirmation": True,
            "binding": {
                "kind": "task_transition",
                "task_id": task.id,
                "prd_id": task.prd_id,
                "action": action,
                "expected_status": task.status.value,
                "expected_updated_at": task.updated_at.isoformat(),
                "expected_evidence_id": evidence.id if evidence else None,
                "task_version": request["task_version"],
            },
        }


def execute_action(repository: Repository, actor: str, request: dict[str, Any]) -> dict[str, Any]:
    binding = request["binding"]
    if binding.get("kind") == "bundle_claim":
        return execute_bundle_claim(repository, actor, binding)
    # Only the selected task is compared: independent tasks can advance while a
    # human reviews this preview. The reducer repeats CAS under its writer lock.
    with _read_backend(repository) as (backend, _, __):
        task = backend.get_task(binding["task_id"])
        if (
            task is None
            or task.prd_id != binding["prd_id"]
            or _version(backend, task) != binding["task_version"]
        ):
            raise WebError("stale_preview", "This task or its evidence changed. Preview it again.")
        if binding["action"] not in {item["id"] for item in _actions(backend, task, actor)}:
            raise WebError("transition_refused", "This move is no longer available.")
    action = binding["action"]
    reason = request.get("reason")
    if action in {"block", "reject", "close"} and not (reason or "").strip():
        raise WebError("reason_required", "Enter a reason for this change.")
    if action == "close":
        # The closure model refuses these pairs. Said here, the answer names the
        # field; left to the model, it was "the result could not be confirmed".
        resolution, target = request.get("resolution"), request.get("duplicate_of")
        if resolution is None:
            raise WebError("invalid_request", "Choose a resolution for this close.")
        if (resolution == "duplicate") != (target is not None):
            raise WebError(
                "invalid_request",
                "Name the task this one duplicates."
                if target is None
                else "Only a duplicate names another task.",
            )
    if action in {"approve", "reject"}:
        from anvil.cli import app

        if binding["expected_evidence_id"] is None:
            raise WebError(
                "evidence_missing", "No submitted evidence is available for this review."
            )
        arguments = [
            "apply",
            binding["task_id"],
            "--" + action,
            "--strict",
            "--reviewer",
            actor,
            "--expected-evidence-id",
            binding["expected_evidence_id"],
            "--expected-task-updated-at",
            binding["expected_updated_at"],
            "--json",
            "--cwd",
            repository.root,
        ]
        if reason:
            arguments += ["--reason", reason]
        output = io.StringIO()
        with redirect_stdout(output):
            app(args=arguments, standalone_mode=False)
        response = json.loads(output.getvalue())
        if response.get("ok") is not True:
            error = response.get("error", {})
            raise WebError(
                error.get("code", "review_refused"), error.get("message", "Review refused.")
            )
    else:
        duplicate_of = request.get("duplicate_of")
        if duplicate_of:
            if ":" not in duplicate_of and binding["prd_id"] != "default":
                duplicate_of = f"{binding['prd_id']}:{duplicate_of}"
            elif duplicate_of.startswith("default:"):
                duplicate_of = duplicate_of.removeprefix("default:")
        state_dir = resolve_enrolled_state_dir(Path(repository.root))
        backend = _open_backend(state_dir, project_root=Path(repository.root))
        try:
            transition_task(
                backend,
                binding["task_id"],
                action,
                actor,
                expected_status=binding["expected_status"],
                expected_updated_at=binding["expected_updated_at"],
                reason=reason,
                resolution=request.get("resolution"),
                duplicate_of=duplicate_of,
            )
        finally:
            backend.close()
    return {"ok": True}


def inspect_bundles(
    repository: Repository, actor: str, request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from anvil.bundles.execution import build_bundle_execution_plan

    selection = BundleListRequest.model_validate(request or {})
    # Immutable IDs keep earlier status changes from shifting later pages.
    # Each page is fresh advice; refresh from the start to see earlier additions.
    with _read_backend(repository, snapshot=True) as (backend, connection, _):
        conditions = [
            "status IN ('planned', 'active', 'implemented_unreviewed', "
            "'reviewed_unintegrated', 'integrated', 'replan_required')",
        ]
        parameters = []
        if selection.prd_id is not None:
            if backend.get_prd(selection.prd_id) is None:
                raise WebError("invalid_batch_query", "Campaign is not in this repository.")
            conditions.append("prd_id = ?")
            parameters.append(selection.prd_id)
        if selection.after_bundle_id is not None:
            conditions.append("id > ?")
            parameters.append(selection.after_bundle_id)
        rows = connection.execute(
            "SELECT id FROM execution_bundles WHERE " + " AND ".join(conditions)
            + " ORDER BY id LIMIT 51", parameters,
        ).fetchall()
        return {
            "plans": [build_bundle_execution_plan(backend, row[0]) for row in rows[:50]],
            "truncated": len(rows) > 50,
            "actor": actor,
            "repository_id": repository.id,
            "project_id": repository.project_id,
            "prd_id": selection.prd_id,
            "pagination": {
                "after_bundle_id": selection.after_bundle_id,
                "next_after_bundle_id": rows[49][0] if len(rows) > 50 else None,
                "page_size": 50,
            },
        }


def preview_bundle_claim(
    repository: Repository, actor: str, request: dict[str, Any],
) -> dict[str, Any]:
    from anvil.bundles.execution import build_bundle_execution_plan

    with _read_backend(repository) as (backend, _, __):
        bundle = backend.get_bundle(request["bundle_id"])
        if bundle is None or bundle.status.value != "planned":
            raise WebError("bundle_unavailable", "Only a planned batch can be claimed.")
        if bundle.coordinator != actor:
            raise WebError("coordinator_mismatch", "This session is not the batch coordinator.")
        plan = build_bundle_execution_plan(backend, bundle.id)
        return {
            "title": "Claim execution batch",
            "details": [
                f"Batch: {bundle.id} · Campaign: {bundle.prd_id}",
                f"Coordinator: {actor} · Members: {len(bundle.task_ids)}",
                *[f"{member['task_id']}: {member['title']} ({member['status']})"
                  for member in plan["members"]],
                "Claims the exact member scope under one coordinator lease. "
                "Native source, dependency, conflict and isolation checks run on confirmation.",
                "Workers still submit individual evidence. This does not start workers "
                "or approve completion; pending review does not pause independent work.",
            ],
            "requires_reason": False,
            "resolutions": [],
            "requires_confirmation": True,
            "binding": {
                "kind": "bundle_claim", "bundle_id": bundle.id,
                "expected_scope_digest": plan["scope_digest"],
            },
        }


def execute_bundle_claim(
    repository: Repository, actor: str, binding: dict[str, Any],
) -> dict[str, Any]:
    from anvil.cli import app

    with _read_backend(repository):
        pass  # Recheck enrollment identity; scope CAS binds it again atomically.
    output = io.StringIO()
    # The existing CLI owns root locks, source/profile validation and claim
    # creation. Never carry a separate read lock across this call.
    with redirect_stdout(output):
        app(args=[
            "bundle", "claim", binding["bundle_id"], "--actor", actor,
            "--expected-scope-digest", binding["expected_scope_digest"],
            "--json", "--cwd", repository.root,
        ], standalone_mode=False)
    response = json.loads(output.getvalue())
    if response.get("ok") is not True:
        error = response.get("error", {})
        raise WebError(error.get("code", "claim_refused"), error.get("message", "Claim refused."))
    return {"ok": True, "bundle_id": binding["bundle_id"]}


_EXECUTION_MESSAGES = {
    "adapter_busy": "The configured execution owner is busy or needs reconciliation.",
    "adapter_changed": "The registered adapter changed. Preview again after reviewing it.",
    "adapter_unavailable": "The configured adapter is unavailable for this task.",
    "adapter_unregistered": "Configure an execution adapter with the native CLI first.",
    "task_not_ready": "Make the task ready or use its current owned claim.",
    "claim_changed": "The current claim does not match this operator or checkout.",
    "insufficient_lease": "Renew the native claim before previewing this execution.",
    "dirty_source": "The selected checkout has uncommitted changes.",
    "source_changed": "The source changed. Inspect it and create a new preview.",
    "scope_changed": "The approved task scope changed. Create a new preview.",
    "prd_unapproved": "The current task scope needs approval before execution.",
    "dependency_not_done": "Required dependencies have not completed.",
    "unsupported_bundle": "This task belongs to a coordinator-owned batch.",
    "unsupported_options": "The selected model or thinking option is unavailable.",
    "invalid_capabilities": "Verified model information is unavailable. Refresh it explicitly.",
    "continuation_unsupported": "The registered adapter does not support saved Continue.",
    "ephemeral_run": "This run has no saved conversation to continue.",
    "unsettled_run": "The previous run must settle before Continue can be previewed.",
    "continuation_lineage": "The saved run does not match the current task history or source.",
    "preview_expired": "The native preview expired. No execution was retried.",
    "preview_consumed": "This preview was already consumed. Inspect its existing execution.",
    "preview_mismatch": "The retained preview does not match this execution route.",
    "invalid_receipt": "Execution evidence is unavailable or incomplete; the outcome is unknown.",
}


def _execution_identity(repository: Repository) -> None:
    if not _native_writer(repository):
        raise WebError("read_only_repository", "Execution needs a compatible native writer.")
    with _read_backend(repository):
        pass


def _execution_checkout(
    repository: Repository, actor: str, request: dict[str, Any],
) -> tuple[Path, str]:
    with _read_backend(repository) as (backend, _, __):
        task_id = request["task_id"]
        if request["prd_id"] != "default":
            task_id = request["prd_id"] + ":" + task_id
        task = backend.get_task(task_id)
        if task is None or task.prd_id != request["prd_id"]:
            raise WebError("task_not_found", "Task does not belong to the selected campaign.")
        if _version(backend, task) != request["task_version"]:
            raise WebError("stale_preview", "This task changed. Refresh before previewing.")
        claims = [claim for claim in backend.list_active_claims() if claim.task_id == task_id]
        checkout = Path(repository.root)
        if claims:
            if len(claims) != 1 or claims[0].claimed_by != actor or not claims[0].worktree_path:
                raise WebError("claim_changed", _EXECUTION_MESSAGES["claim_changed"])
            checkout = Path(claims[0].worktree_path).resolve()
    # The claim is the only source of a non-enrollment checkout. Confirm its
    # State belongs to this enrollment before native source/claim admission.
    if checkout != Path(repository.root).resolve():
        with _read_backend(repository.model_copy(update={"root": str(checkout)})):
            pass
    return checkout, task_id


def _verified_options(cwd: Path, options: dict[str, Any]) -> dict[str, str]:
    from anvil.execution import RunOptions, read_execution_capabilities

    selected = RunOptions(**options).data()
    if not selected:
        return selected
    capabilities = read_execution_capabilities(cwd)
    if capabilities["status"] != "fresh":
        raise WebError("invalid_capabilities", _EXECUTION_MESSAGES["invalid_capabilities"])
    if (not selected.get("provider")
            or {"provider": selected["provider"], "id": selected["model"]}
            not in capabilities["models"]):
        raise WebError("unsupported_options", _EXECUTION_MESSAGES["unsupported_options"])
    if "thinking" in selected:
        thinking = capabilities.get("thinking", {})
        if (thinking.get("provider") != selected["provider"]
                or thinking.get("model") != selected["model"]
                or selected["thinking"] not in thinking.get("levels", [])):
            raise WebError("unsupported_options", _EXECUTION_MESSAGES["unsupported_options"])
    return selected


def _execution_status(
    repository: Repository, actor: str, binding: dict[str, Any],
) -> dict[str, Any]:
    from anvil.execution import inspect_execution_preview, inspect_run

    operation = binding["operation"]
    status = {
        "operation": operation, "state": "unknown", "dispatch_state": "unknown",
        "continuation": {"state": "unavailable", "reason": "No verified saved return."},
    }
    run_id = binding.get("run_id")
    if binding.get("native_preview_id"):
        observed = inspect_execution_preview(
            Path(binding["cwd"]), binding["native_preview_id"], actor,
        )
        if observed["operation"] != operation or observed["task_id"] != binding["task_id"]:
            raise WebError("preview_mismatch", _EXECUTION_MESSAGES["preview_mismatch"])
        status.update(dispatch_state=observed["state"], task_id=binding["task_id"])
        run_id = observed["run_id"]
        if observed["state"] == "unconsumed":
            status["state"] = "unconsumed"
    elif operation == "metadata" and not binding.get("confirmation_attempted"):
        status.update(state="unconsumed", dispatch_state="unconsumed")
    if run_id is not None:
        result = inspect_run(Path(binding["cwd"]), run_id)
        if result.get("prior_run_id") is not None:
            status["operation"] = "continue"
        # Known native CLI IDs share the enrolled project's status authority;
        # actor attribution is not a separate authentication mechanism.
        with _read_backend(repository) as (backend, _, __):
            if operation != "metadata" and backend.get_task(result["task_id"]) is None:
                raise WebError("task_not_found", "The run is not a task in this project.")
        allowed_states = {
            "dispatched", "running_or_interrupted", "reconciliation_required",
            "needs_review", "failed_stopped", "capabilities_ready",
        }
        status.update(
            run_id=run_id, dispatch_state="consumed",
            state=result["state"] if result["state"] in allowed_states else "unknown",
            task_id=None if operation == "metadata" else result["task_id"],
        )
        if type(result.get("local_children_stopped")) is bool:
            status["local_children_stopped"] = result["local_children_stopped"]
        continuation = result.get("continuation", {})
        if continuation.get("state") == "requires_preview":
            status["continuation"] = {
                "state": "requires_preview", "prior_run_id": run_id,
                "reason": "A fresh eligible task, source and claim must pass native preview.",
            }
        elif continuation.get("state") == "unknown":
            status["continuation"] = {"state": "unknown", "reason": "Saved return is incomplete."}
    return ExecutionStatus.model_validate(status).model_dump(exclude_none=True)


def execution_action(
    repository: Repository, actor: str, operation: str, request: dict[str, Any] | None,
) -> dict[str, Any]:
    from anvil.execution import (
        ExecutionError,
        RunOptions,
        confirm_continue,
        confirm_run,
        preview_continue,
        preview_run,
        read_execution_capabilities,
        refresh_execution_capabilities,
    )

    _execution_identity(repository)
    request = request or {}
    try:
        if operation == "execution_capabilities":
            native = read_execution_capabilities(Path(repository.root))
            selected = {key: native[key] for key in (
                "status", "models", "thinking", "effective", "observed_at",
            ) if key in native}
            return ExecutionCapabilities.model_validate(selected).model_dump(exclude_none=True)
        if operation == "execution_status":
            return _execution_status(repository, actor, request["binding"])
        if operation == "execution_inspect":
            binding = {"operation": "run", "run_id": request["run_id"], "cwd": repository.root}
            return {**_execution_status(repository, actor, binding), "binding": binding}
        if operation == "metadata_preview":
            selected = RunOptions(**request).data()
            capabilities = read_execution_capabilities(Path(repository.root))
            return {
                **ExecutionPreview(
                    operation="metadata", title="Refresh model information",
                    details=["Read verified model capabilities without sending a task prompt.",
                             "Selected model: "
                             + (" / ".join(selected.values()) or "inherited configuration")],
                    options=ExecutionOptions(**selected),
                ).model_dump(exclude_none=True),
                "binding": {
                    "kind": "execution_metadata", "operation": "metadata", "cwd": repository.root,
                    "options": selected, "registration_sha256": capabilities["registration_sha256"],
                },
            }
        if operation == "execution_preview":
            cwd, task_id = _execution_checkout(repository, actor, request)
            options = _verified_options(cwd, request.get("options", {}))
            prior_run_id = None
            if request["operation"] == "continue":
                prior = _execution_status(repository, actor, request["prior_binding"])
                if prior["continuation"]["state"] != "requires_preview":
                    raise WebError("unsettled_run", _EXECUTION_MESSAGES["unsettled_run"])
                prior_run_id = prior["run_id"]
                native = preview_continue(cwd, prior_run_id, actor, RunOptions(**options),
                                          request["wall_seconds"], task_id=task_id)
            else:
                native = preview_run(
                    cwd, task_id, actor, RunOptions(**options), request["wall_seconds"],
                )
            return {
                **ExecutionPreview(
                    operation=request["operation"],
                    title="Continue saved run" if prior_run_id else "Run task",
                    details=[f"Task: {task_id}", f"Operator: {actor}",
                             *([f"Prior run: {prior_run_id}"] if prior_run_id else []),
                             f"Source: {native['source_sha']}",
                             f"Budget: {native['wall_seconds']} seconds",
                             "Model options: "
                             + (json.dumps(options) if options else "inherited configuration"),
                             "Successful proof submission awaits review; "
                             "no acceptance is granted."],
                    options=ExecutionOptions(**options),
                ).model_dump(exclude_none=True),
                "binding": {
                    "kind": "execution_" + request["operation"], "operation": request["operation"],
                    "native_preview_id": native["preview_id"], "cwd": str(cwd), "task_id": task_id,
                    "prior_run_id": prior_run_id, "options": options,
                },
            }
        binding = request["binding"]
        cwd = Path(binding["cwd"])
        if operation == "metadata_confirm":
            native = refresh_execution_capabilities(
                cwd, **binding["options"],
                expected_registration_sha256=binding["registration_sha256"],
            )
        elif operation == "execution_confirm":
            _verified_options(cwd, binding["options"])
            if binding["operation"] == "continue":
                native = confirm_continue(
                    cwd, binding["prior_run_id"], actor, binding["native_preview_id"],
                )
            else:
                native = confirm_run(cwd, binding["task_id"], actor, binding["native_preview_id"])
        else:
            raise WebError("invalid_action", "Unknown execution operation.")
        return ExecutionStatus(
            operation=binding["operation"], state="dispatched", dispatch_state="consumed",
            run_id=native["run_id"], task_id=binding.get("task_id"),
            continuation={"state": "unavailable", "reason": "Execution has not returned."},
        ).model_dump(exclude_none=True)
    except (ExecutionError, EventRejected) as error:
        code = getattr(error, "code", "execution_refused")
        code = code if code in _EXECUTION_MESSAGES else "execution_refused"
        raise WebError(code, _EXECUTION_MESSAGES.get(
            code, "Native execution refused this request. Inspect it with the CLI.",
        )) from None


def _sanitize_message(
    message: str,
    repository: Repository,
    state_dir: Path | None = None,
    *,
    fallback: str = "Operation failed.",
) -> str:
    cleaned = redact_secrets(message or "")
    state_str = str(state_dir) if state_dir is not None else ""
    for path_value in (repository.root, state_str, str(Path.home())):
        if path_value:
            cleaned = cleaned.replace(path_value, "[path]")
    cleaned = cleaned.strip()
    if not cleaned:
        return fallback
    return cleaned[:4096]


def revise_task_action(
    repository: Repository, actor: str, request: dict[str, Any],
) -> dict[str, Any]:
    prd_id = str(request["prd_id"])
    task_id = str(request["task_id"])
    stored_id = task_id if prd_id == "default" else f"{prd_id}:{task_id}"
    with _read_backend(repository) as (backend, _, __):
        task = backend.get_task(stored_id)
        if task is None or task.prd_id != prd_id:
            raise WebError("task_not_found", "Task does not belong to the selected campaign.")
    state_dir = resolve_enrolled_state_dir(Path(repository.root))
    backend = _open_backend(state_dir, project_root=Path(repository.root))
    try:
        try:
            revised = revise_task(
                backend,
                stored_id,
                actor,
                expected_revision=int(request["expected_revision"]),
                expected_status=str(request["expected_status"]),
                expected_updated_at=str(request["expected_updated_at"]),
                title=request.get("title"),
                description=request.get("description"),
                priority=request.get("priority"),
                acceptance_criteria=request.get("acceptance_criteria"),
                verification_commands=request.get("verification_commands"),
                likely_files=request.get("likely_files"),
                note=request.get("note"),
            )
        except EventRejected as error:
            detail = str(error)
            if detail.startswith("task revision target not found"):
                raise WebError("task_not_found", "Task no longer exists.") from None
            if detail.startswith("stale_task:"):
                raise WebError(
                    "revision_conflict",
                    "Task changed since your last read. Refresh and retry.",
                ) from None
            if detail.startswith("task_revision_refused:"):
                raise WebError(
                    "task_not_editable",
                    _sanitize_message(
                        detail.split(":", 1)[1].strip(),
                        repository,
                        state_dir,
                        fallback="Task cannot be edited in its current state.",
                    ),
                ) from None
            raise WebError(
                "invalid_request",
                _sanitize_message(detail, repository, state_dir, fallback="Invalid task revision."),
            ) from None
    finally:
        backend.close()
    return {
        "ok": True,
        "prd_id": revised.prd_id,
        "task_id": _local_entity_id(revised.id, revised.prd_id),
        "stored_task_id": revised.id,
        "revision": revised.revision,
    }


def revise_prd_action(
    repository: Repository, actor: str, request: dict[str, Any],
) -> dict[str, Any]:
    _ = actor
    from anvil.planning.prd_persistence import (
        PrdRevisionError,
        build_prd_persistence_plan,
    )
    from anvil.planning.template import parse_prd

    prd_id = str(request["prd_id"])
    markdown = str(request["markdown"])
    expected_revision = int(request["expected_revision"])
    expected_source_digest = request.get("expected_source_digest")
    parse_prd_id = "prd" if prd_id == "default" else prd_id
    state_dir = resolve_enrolled_state_dir(Path(repository.root))

    parsed_result = parse_prd(markdown, prd_id=parse_prd_id)
    if parsed_result.errors:
        first_err = _sanitize_message(
            parsed_result.errors[0].message,
            repository,
            state_dir,
            fallback="Invalid PRD markdown.",
        )
        raise WebError(
            "parse_error",
            f"PRD parse failed with {len(parsed_result.errors)} error(s): {first_err}",
        )

    backend = _open_backend(state_dir, project_root=Path(repository.root))
    try:
        with backend.claim_operation_lock():
            project = backend.get_project()
            if project is None or project.id != repository.project_id:
                raise WebError("project_identity_changed", "Repository identity changed.")
            prd = backend.get_prd(prd_id)
            if prd is None:
                raise WebError("prd_not_found", "Campaign does not exist.")
            if prd.revision != expected_revision:
                raise WebError(
                    "revision_conflict",
                    "PRD revision changed since your last read. Refresh and retry.",
                )
            if (
                expected_source_digest is not None
                and prd.source_sha256 != expected_source_digest
            ):
                raise WebError(
                    "revision_conflict",
                    "PRD source digest changed since your last read. Refresh and retry.",
                )
            try:
                current = ingest_prd_source_for_id(state_dir, parse_prd_id)
            except PrdSourceIngestError as exc:
                raise WebError(
                    "prd_source_stale",
                    _sanitize_message(exc.message, repository, state_dir),
                ) from None
            if not prd.content_available or prd.source_sha256 != current.source_sha256:
                raise WebError(
                    "revision_conflict",
                    "PRD source on disk does not match the parsed revision. Refresh before saving.",
                )

            try:
                updated_source = replace_prd_source_for_id(
                    state_dir,
                    parse_prd_id,
                    expected_sha256=current.source_sha256,
                    markdown=markdown,
                )
            except PrdSourceIngestError as exc:
                code = (
                    "revision_conflict"
                    if exc.code == "source_changed"
                    else ("invalid_request" if exc.code == "source_limit_exceeded" else exc.code)
                )
                raise WebError(
                    code, _sanitize_message(exc.message, repository, state_dir),
                ) from None

            events_path = state_dir / "events.jsonl"
            log_size_before = events_path.stat().st_size
            persistence = None
            try:
                persistence = build_prd_persistence_plan(
                    backend,
                    parsed_result,
                    updated_source,
                    project_id=project.id,
                    is_default=(prd_id == "default"),
                    actor="anvil-cli",
                    clock=SystemClock(),
                    project_root=Path(repository.root),
                )
                if persistence.draft is not None:
                    backend.append(persistence.draft)
            except BaseException as exc:
                already_durable = (
                    persistence is not None
                    and persistence.draft is not None
                    and _event_appended_after(
                        events_path,
                        previous_size=log_size_before,
                        draft=persistence.draft,
                    )
                )
                if not already_durable:
                    try:
                        replace_prd_source_for_id(
                            state_dir,
                            parse_prd_id,
                            expected_sha256=updated_source.source_sha256,
                            markdown=current.markdown,
                        )
                    except BaseException:
                        raise WebError(
                            "outcome_unknown",
                            "PRD parse failed and restoring previous source "
                            "could not be confirmed.",
                        ) from None
                else:
                    raise WebError(
                        "outcome_unknown",
                        "PRD revision event landed in the log, "
                        "but SQLite confirmation could not complete.",
                    ) from None
                if isinstance(exc, (PrdRevisionError, EventRejected)):
                    raise WebError(
                        "revision_conflict",
                        _sanitize_message(
                            str(exc), repository, state_dir, fallback="PRD revision conflict.",
                        ),
                    ) from None
                if isinstance(exc, WebError):
                    raise
                raise
    finally:
        backend.close()
    return {"ok": True, "prd_id": prd_id}


def preview_task_lock_action(
    repository: Repository, actor: str, request: dict[str, Any],
) -> dict[str, Any]:
    from anvil.planning.prd_persistence import (
        PrdClaimBindingError,
        require_canonical_prd_claim_binding,
    )

    prd_id = str(request["prd_id"])
    task_id = str(request["task_id"])
    action = str(request["action"])
    stored_id = task_id if prd_id == "default" else f"{prd_id}:{task_id}"
    state_dir = resolve_enrolled_state_dir(Path(repository.root))
    with _read_backend(repository) as (backend, _, __):
        task = backend.get_task(stored_id)
        if task is None or task.prd_id != prd_id:
            raise WebError("task_not_found", "Task does not belong to the selected campaign.")
        if _version(backend, task) != request["task_version"]:
            raise WebError("stale_preview", "This task changed. Refresh the board and try again.")
        claims, bundle_owned = backend.task_action_context(task.id)
        if bundle_owned:
            raise WebError(
                "claim_conflict",
                "Task belongs to an active execution bundle; coordinate locks at the bundle level.",
            )
        active = next((claim for claim in claims if claim.status == ClaimStatus.active), None)
        claim_id: str | None = None
        if action == "claim":
            if active is not None or task.status != TaskStatus.ready:
                raise WebError("claim_conflict", "Task is not ready and unlocked for claiming.")
            try:
                require_canonical_prd_claim_binding(state_dir, backend.get_prd(task.prd_id))
            except PrdClaimBindingError as exc:
                raise WebError(
                    "prd_source_unapproved",
                    _sanitize_message(
                        str(exc),
                        repository,
                        state_dir,
                        fallback="Owning PRD is not approved and synchronized.",
                    ),
                ) from None
            title = "Claim task lock"
            details = [
                f"{task.prd_id} / {task_id}: {task.title}",
                f"Current status: {task.status.value}",
                f"Lock owner on confirm: {actor}",
            ]
        elif action == "release":
            if active is None:
                raise WebError("claim_conflict", "Task does not have an active claim to release.")
            if active.root_set is not None:
                raise WebError(
                    "root_set_unsupported",
                    "Coordinated root-set claims must be released via `anvil release`.",
                )
            if active.claimed_by != actor:
                raise WebError(
                    "claim_not_owned",
                    "Only the current lock owner can release this claim.",
                )
            claim_id = active.id
            title = "Release task lock"
            details = [
                f"{task.prd_id} / {task_id}: {task.title}",
                f"Active claim: {claim_id}",
                f"Owner: {active.claimed_by}",
                "Releasing returns the task to ready.",
            ]
        else:
            raise WebError("invalid_action", "Unknown lock action.")
        return {
            "title": title,
            "details": [item[:8192] for item in details],
            "requires_reason": False,
            "resolutions": [],
            "requires_confirmation": True,
            "binding": {
                "kind": "task_lock",
                "task_id": task.id,
                "prd_id": task.prd_id,
                "action": action,
                "task_version": request["task_version"],
                "claim_id": claim_id,
            },
        }


def execute_task_lock_action(
    repository: Repository, actor: str, request: dict[str, Any],
) -> dict[str, Any]:
    from anvil.claims.manager import ClaimError, ClaimManager
    from anvil.planning.prd_persistence import (
        PrdClaimBindingError,
        require_canonical_prd_claim_binding,
    )
    from anvil.roots.registry import RootSetError, RootSetRegistry

    binding = request["binding"]
    action = str(binding["action"])
    with _read_backend(repository) as (backend, _, __):
        task = backend.get_task(binding["task_id"])
        if (
            task is None
            or task.prd_id != binding["prd_id"]
            or _version(backend, task) != binding["task_version"]
        ):
            raise WebError("stale_preview", "This task changed. Preview the lock change again.")
        claims, bundle_owned = backend.task_action_context(task.id)
        if bundle_owned:
            raise WebError("claim_conflict", "Task belongs to an active execution bundle.")
        active = next((claim for claim in claims if claim.status == ClaimStatus.active), None)
        if action == "claim":
            if active is not None or task.status != TaskStatus.ready:
                raise WebError("claim_conflict", "Task is no longer ready for claiming.")
        elif action == "release":
            if active is None or active.id != binding.get("claim_id"):
                raise WebError("stale_preview", "Active claim changed. Preview again.")
            if active.claimed_by != actor:
                raise WebError(
                    "claim_not_owned",
                    "Only the current lock owner can release this claim.",
                )
        else:
            raise WebError("invalid_action", "Unknown lock action.")

    state_dir = resolve_enrolled_state_dir(Path(repository.root))
    backend = _open_backend(state_dir, project_root=Path(repository.root))
    try:
        if action == "claim":
            _reap_stale_claims(backend)
            cfg = _load_config_optional(state_dir)
            manager = ClaimManager(
                backend,
                SystemClock(),
                actor=actor,
                project_root=Path(repository.root),
                **_lease_manager_kwargs(cfg),
            )
            try:
                with RootSetRegistry().ordinary_claim_coordinator(Path(repository.root)):
                    with backend.claim_operation_lock():
                        project = backend.get_project()
                        if project is None or project.id != repository.project_id:
                            raise WebError(
                                "project_identity_changed", "Repository identity changed."
                            )
                        task_row = backend.get_task(binding["task_id"])
                        if task_row is None or task_row.prd_id != binding["prd_id"]:
                            raise WebError("task_not_found", "Task no longer exists.")
                        if _version(backend, task_row) != binding["task_version"]:
                            raise WebError(
                                "stale_preview",
                                "This task changed. Preview the lock change again.",
                            )
                        require_canonical_prd_claim_binding(
                            state_dir, backend.get_prd(task_row.prd_id),
                        )
                        result = manager.claim(
                            binding["task_id"],
                            expected_files=list(task_row.likely_files),
                            operation_locked=True,
                            pre_log_check=lambda: require_canonical_prd_claim_binding(
                                state_dir, backend.get_prd(task_row.prd_id),
                            ),
                        )
                return {"ok": True, "action": "claim", "claim_id": result.claim.id}
            except PrdClaimBindingError as exc:
                raise WebError(
                    "prd_source_unapproved",
                    _sanitize_message(
                        str(exc),
                        repository,
                        state_dir,
                        fallback="Owning PRD is not approved and synchronized.",
                    ),
                ) from None
            except RootSetError as exc:
                raise WebError(
                    exc.code,
                    _sanitize_message(
                        str(exc), repository, state_dir, fallback="Task lock refused.",
                    ),
                ) from None
            except (ClaimError, EventRejected) as error:
                raise WebError(
                    "claim_conflict",
                    _sanitize_message(
                        str(error), repository, state_dir, fallback="Task lock refused.",
                    ),
                ) from None
        with backend.claim_operation_lock():
            project = backend.get_project()
            if project is None or project.id != repository.project_id:
                raise WebError("project_identity_changed", "Repository identity changed.")
            task_row = backend.get_task(binding["task_id"])
            if (
                task_row is None
                or task_row.prd_id != binding["prd_id"]
                or _version(backend, task_row) != binding["task_version"]
            ):
                raise WebError("stale_preview", "This task changed. Preview the lock change again.")
            claims, bundle_owned = backend.task_action_context(task_row.id)
            if bundle_owned:
                raise WebError("claim_conflict", "Task belongs to an active execution bundle.")
            active = next((c for c in claims if c.status == ClaimStatus.active), None)
            if active is None or active.id != binding.get("claim_id"):
                raise WebError("stale_preview", "Active claim changed. Preview again.")
            if active.root_set is not None:
                raise WebError(
                    "root_set_unsupported",
                    "Coordinated root-set claims must be released via `anvil release`.",
                )
            if active.claimed_by != actor:
                raise WebError(
                    "claim_not_owned",
                    "Only the current lock owner can release this claim.",
                )
            manager = ClaimManager(
                backend, SystemClock(), actor=actor, project_root=Path(repository.root),
            )
            try:
                manager.release(str(binding["claim_id"]), reason=request.get("reason"))
                return {"ok": True, "action": "release", "claim_id": binding["claim_id"]}
            except (ClaimError, EventRejected) as error:
                raise WebError(
                    "claim_conflict",
                    _sanitize_message(
                        str(error), repository, state_dir, fallback="Task lock refused.",
                    ),
                ) from None
    finally:
        backend.close()


def preview_claim_renew(
    repository: Repository, actor: str, request: dict[str, Any],
) -> dict[str, Any]:
    from anvil.claims.manager import ClaimError, ClaimManager

    prd_id = str(request["prd_id"])
    task_id = str(request["task_id"])
    requested_claim_id = request.get("claim_id")
    lease_minutes = request.get("lease_minutes")
    stored_id = task_id if prd_id == "default" else f"{prd_id}:{task_id}"
    state_dir = resolve_enrolled_state_dir(Path(repository.root))
    cfg = _load_config_optional(state_dir)

    with _read_backend(repository) as (backend, _, __):
        task = backend.get_task(stored_id)
        if task is None or task.prd_id != prd_id:
            raise WebError("task_not_found", "Task does not belong to the selected campaign.")
        claims, bundle_owned = backend.task_action_context(task.id)
        if bundle_owned:
            raise WebError(
                "claim_conflict",
                "Task belongs to an active execution bundle; coordinate locks at the bundle level.",
            )
        active = next((claim for claim in claims if claim.status == ClaimStatus.active), None)
        if active is None:
            raise WebError("claim_conflict", "Task does not have an active claim to renew.")
        if requested_claim_id is not None and active.id != str(requested_claim_id):
            raise WebError("stale_preview", "Active claim changed. Refresh and preview again.")
        if active.root_set is not None:
            raise WebError(
                "root_set_unsupported",
                "Coordinated root-set claims must be renewed via `anvil renew`.",
            )
        if active.claimed_by != actor:
            raise WebError(
                "claim_not_owned",
                "Only the current lock owner can renew this claim.",
            )
        manager = ClaimManager(
            backend,
            SystemClock(),
            actor=actor,
            project_root=Path(repository.root),
            **_lease_manager_kwargs(cfg, lease_override=lease_minutes),
        )
        try:
            eligible = manager.renewal_is_eligible(active.id)
        except ClaimError as exc:
            raise WebError(
                "claim_conflict",
                _sanitize_message(
                    str(exc), repository, state_dir, fallback="Claim cannot be renewed.",
                ),
            ) from None

        lease_desc = (
            f"Requested extension: {float(lease_minutes):g} minute(s)"
            if lease_minutes is not None
            else "Requested extension: configured default lease"
        )
        progress_note = (
            "Progress verified: lease will extend on confirmation."
            if eligible
            else (
                "No recorded progress since last heartbeat; confirmation will return "
                "renewed=false without extending."
            )
        )
        return {
            "title": "Renew claim lease",
            "details": [
                item[:8192]
                for item in (
                    f"{task.prd_id} / {task_id}: {task.title}",
                    f"Active claim: {active.id} (owner: {active.claimed_by})",
                    f"Current lease expires: {active.lease_expires_at.isoformat()}",
                    lease_desc,
                    progress_note,
                )
            ],
            "requires_reason": False,
            "resolutions": [],
            "requires_confirmation": True,
            "binding": {
                "kind": "claim_renew",
                "task_id": task.id,
                "prd_id": task.prd_id,
                "claim_id": active.id,
                "expected_last_heartbeat_at": active.last_heartbeat_at.isoformat(),
                "lease_minutes": lease_minutes,
            },
        }


def execute_claim_renew(
    repository: Repository, actor: str, request: dict[str, Any],
) -> dict[str, Any]:
    from anvil.claims.manager import ClaimError, ClaimManager

    binding = request["binding"]
    lease_minutes = binding.get("lease_minutes")
    state_dir = resolve_enrolled_state_dir(Path(repository.root))
    backend = _open_backend(state_dir, project_root=Path(repository.root))
    try:
        with backend.claim_operation_lock():
            project = backend.get_project()
            if project is None or project.id != repository.project_id:
                raise WebError("project_identity_changed", "Repository identity changed.")
            task_row = backend.get_task(str(binding["task_id"]))
            if task_row is None or task_row.prd_id != binding["prd_id"]:
                raise WebError("task_not_found", "Task no longer exists.")
            claims, bundle_owned = backend.task_action_context(task_row.id)
            if bundle_owned:
                raise WebError(
                    "claim_conflict",
                    "Task belongs to an active execution bundle; "
                    "coordinate locks at the bundle level.",
                )
            active = next((c for c in claims if c.status == ClaimStatus.active), None)
            if (
                active is None
                or active.id != binding.get("claim_id")
                or active.last_heartbeat_at.isoformat()
                != binding.get("expected_last_heartbeat_at")
            ):
                raise WebError("stale_preview", "Active claim changed. Preview renewal again.")
            if active.root_set is not None:
                raise WebError(
                    "root_set_unsupported",
                    "Coordinated root-set claims must be renewed via `anvil renew`.",
                )
            if active.claimed_by != actor:
                raise WebError(
                    "claim_not_owned",
                    "Only the current lock owner can renew this claim.",
                )
            cfg = _load_config_optional(state_dir)
            manager = ClaimManager(
                backend,
                SystemClock(),
                actor=actor,
                project_root=Path(repository.root),
                **_lease_manager_kwargs(cfg, lease_override=lease_minutes),
            )
            try:
                renewal = manager.renew_with_result(active.id)
            except (ClaimError, EventRejected) as error:
                raise WebError(
                    "claim_conflict",
                    _sanitize_message(
                        str(error), repository, state_dir, fallback="Claim renewal refused.",
                    ),
                ) from None

            conn = backend._require_conn()  # noqa: SLF001
            rows = conn.execute(
                "SELECT timestamp, payload_json FROM events "
                "WHERE target_kind = 'claim' AND action = 'claim.renewed' "
                "AND target_id = ? ORDER BY rowid ASC",
                (active.id,),
            ).fetchall()
            last_renewed_at: str | None = None
            for ts_str, raw_payload in rows:
                candidate = ts_str if isinstance(ts_str, str) else None
                try:
                    payload = (
                        json.loads(raw_payload)
                        if isinstance(raw_payload, str)
                        else raw_payload
                    )
                except (TypeError, ValueError):
                    payload = None
                if isinstance(payload, dict) and isinstance(payload.get("last_heartbeat_at"), str):
                    candidate = payload["last_heartbeat_at"]
                if candidate:
                    last_renewed_at = candidate

            return {
                "ok": True,
                "claim_id": renewal.claim.id,
                "renewed": renewal.renewed,
                "progress_source": renewal.progress_source,
                "lease_expires_at": renewal.claim.lease_expires_at.isoformat(),
                "last_heartbeat_at": renewal.claim.last_heartbeat_at.isoformat(),
                "renewal_count": len(rows),
                "last_renewed_at": last_renewed_at,
            }
    finally:
        backend.close()


def _check_prd_create_target(state_dir: Path, parse_prd_id: str) -> tuple[Path, Path]:
    try:
        source_path = selected_prd_source_path(state_dir, parse_prd_id)
    except PrdSourceIngestError as exc:
        code = "prd_exists" if exc.code in {"source_case_alias", "source_ambiguous"} else exc.code
        raise WebError(code, exc.message) from None
    required_parent = state_dir if parse_prd_id in _DEFAULT_PRD_IDS else state_dir / "prds"
    if os.path.lexists(source_path):
        raise WebError("prd_exists", "A PRD source with this identifier already exists.")
    return source_path, required_parent


def _starter_prd_markdown(title: str, summary: str | None) -> str:
    safe_title = title.strip()
    safe_summary = (
        summary.strip()
        if summary and summary.strip()
        else f"Campaign specification for {safe_title}."
    )
    return (
        f"# Project: {safe_title}\n\n"
        f"## Summary\n\n{safe_summary}\n\n"
        "## Goals\n\n"
        f"- Deliver {safe_title} milestones cleanly.\n\n"
        "## Requirements\n\n"
        f"- R001: Define initial requirements for {safe_title}.\n"
    )


def preview_prd_create(
    repository: Repository, actor: str, request: dict[str, Any],
) -> dict[str, Any]:
    from anvil.planning.template import parse_prd

    prd_id = str(request["prd_id"])
    parse_prd_id = "prd" if prd_id == "default" else prd_id
    markdown = request.get("markdown")
    if markdown is None:
        title = str(request.get("title") or "").strip()
        if not title:
            raise WebError("invalid_request", "PRD title or markdown is required.")
        markdown = _starter_prd_markdown(title, request.get("summary"))
    else:
        markdown = str(markdown)

    state_dir = resolve_enrolled_state_dir(Path(repository.root))
    parsed_result = parse_prd(markdown, prd_id=parse_prd_id)
    if parsed_result.errors:
        first_err = _sanitize_message(
            parsed_result.errors[0].message,
            repository,
            state_dir,
            fallback="Invalid PRD markdown.",
        )
        raise WebError(
            "parse_error",
            f"PRD parse failed with {len(parsed_result.errors)} error(s): {first_err}",
        )

    with _read_backend(repository) as (backend, _, __):
        if backend.get_prd(prd_id) is not None:
            raise WebError("prd_exists", f"PRD '{prd_id}' already exists.")

    _check_prd_create_target(state_dir, parse_prd_id)
    markdown_sha256 = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    return {
        "title": "Create PRD",
        "details": [
            item[:8192]
            for item in (
                f"Campaign ID: {prd_id}",
                f"Title: {parsed_result.prd.title}",
                f"Requirements: {len(parsed_result.requirements)} · "
                f"Features: {len(parsed_result.features)} · Tasks: {len(parsed_result.tasks)}",
                f"Created by: {actor}",
            )
        ],
        "requires_reason": False,
        "resolutions": [],
        "requires_confirmation": True,
        "binding": {
            "kind": "prd_create",
            "prd_id": prd_id,
            "parse_prd_id": parse_prd_id,
            "markdown": markdown,
            "markdown_sha256": markdown_sha256,
        },
    }


def execute_prd_create(
    repository: Repository, actor: str, request: dict[str, Any],
) -> dict[str, Any]:
    _ = actor
    from anvil.planning.prd_persistence import (
        PrdRevisionError,
        build_prd_persistence_plan,
    )
    from anvil.planning.template import parse_prd

    binding = request["binding"]
    prd_id = str(binding["prd_id"])
    parse_prd_id = str(binding["parse_prd_id"])
    markdown = str(binding["markdown"])
    expected_sha256 = str(binding["markdown_sha256"])
    state_dir = resolve_enrolled_state_dir(Path(repository.root))

    parsed_result = parse_prd(markdown, prd_id=parse_prd_id)
    if parsed_result.errors:
        first_err = _sanitize_message(
            parsed_result.errors[0].message,
            repository,
            state_dir,
            fallback="Invalid PRD markdown.",
        )
        raise WebError(
            "parse_error",
            f"PRD parse failed with {len(parsed_result.errors)} error(s): {first_err}",
        )

    encoded = markdown.encode("utf-8", errors="strict")
    backend = _open_backend(state_dir, project_root=Path(repository.root))
    try:
        with backend.claim_operation_lock():
            project = backend.get_project()
            if project is None or project.id != repository.project_id:
                raise WebError("project_identity_changed", "Repository identity changed.")
            if backend.get_prd(prd_id) is not None:
                raise WebError("prd_exists", f"PRD '{prd_id}' already exists.")
            source_path, required_parent = _check_prd_create_target(state_dir, parse_prd_id)
            if required_parent != state_dir and not os.path.lexists(required_parent):
                required_parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            fd: int | None = None
            try:
                fd = os.open(
                    source_path,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o644,
                )
                view = memoryview(encoded)
                written = 0
                while written < len(encoded):
                    chunk = os.write(fd, view[written:])
                    if chunk <= 0:
                        raise OSError("Short write creating PRD source")
                    written += chunk
                os.fsync(fd)
                os.close(fd)
                fd = None
                sync_directory(required_parent)
            except FileExistsError:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                raise WebError(
                    "prd_exists", "A PRD source with this identifier already exists."
                ) from None
            except OSError as exc:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                source_path.unlink(missing_ok=True)
                raise WebError(
                    "source_unavailable",
                    _sanitize_message(
                        str(exc), repository, state_dir, fallback="Could not create PRD source."
                    ),
                ) from None

            try:
                created_source = ingest_prd_source_for_id(state_dir, parse_prd_id)
            except PrdSourceIngestError as exc:
                source_path.unlink(missing_ok=True)
                raise WebError(
                    exc.code,
                    _sanitize_message(exc.message, repository, state_dir),
                ) from None
            if created_source.source_sha256 != expected_sha256:
                source_path.unlink(missing_ok=True)
                raise WebError("stale_preview", "Created PRD source did not match preview digest.")

            events_path = state_dir / "events.jsonl"
            log_size_before = events_path.stat().st_size
            persistence = None
            try:
                persistence = build_prd_persistence_plan(
                    backend,
                    parsed_result,
                    created_source,
                    project_id=project.id,
                    is_default=(prd_id == "default"),
                    actor="anvil-cli",
                    clock=SystemClock(),
                    project_root=Path(repository.root),
                )
                if persistence.draft is not None:
                    backend.append(persistence.draft)
            except BaseException as exc:
                already_durable = (
                    persistence is not None
                    and persistence.draft is not None
                    and _event_appended_after(
                        events_path,
                        previous_size=log_size_before,
                        draft=persistence.draft,
                    )
                )
                if not already_durable:
                    source_path.unlink(missing_ok=True)
                    sync_directory(required_parent)
                else:
                    raise WebError(
                        "outcome_unknown",
                        "PRD creation event landed in the log, "
                        "but SQLite confirmation could not complete.",
                    ) from None
                if isinstance(exc, (PrdRevisionError, EventRejected)):
                    raise WebError(
                        "prd_exists" if "expected_absent" in str(exc) else "invalid_request",
                        _sanitize_message(
                            str(exc), repository, state_dir, fallback="PRD creation refused.",
                        ),
                    ) from None
                if isinstance(exc, WebError):
                    raise
                raise
    finally:
        backend.close()
    return {"ok": True, "prd_id": prd_id}


def preview_prd_action(
    repository: Repository, actor: str, request: dict[str, Any],
) -> dict[str, Any]:
    from anvil.planning.decisions import find_unresolved_decisions
    from anvil.planning.template import parse_prd

    prd_id = str(request["prd_id"])
    action = str(request["action"])
    expected_revision = int(request["expected_revision"])
    expected_status = request.get("expected_status")
    decision_id = request.get("decision_id")
    resolution = request.get("resolution")
    notes = request.get("notes")
    parse_prd_id = "prd" if prd_id == "default" else prd_id
    state_dir = resolve_enrolled_state_dir(Path(repository.root))

    with _read_backend(repository) as (backend, _, __):
        prd = backend.get_prd(prd_id)
        if prd is None:
            raise WebError("prd_not_found", "Campaign does not exist.")
        if prd.revision != expected_revision or (
            expected_status is not None and prd.status.value != expected_status
        ):
            raise WebError("stale_preview", "PRD changed since last read. Refresh and try again.")
        try:
            canonical = ingest_prd_source_for_id(state_dir, parse_prd_id)
        except PrdSourceIngestError as exc:
            raise WebError(
                "prd_source_stale",
                _sanitize_message(exc.message, repository, state_dir),
            ) from None
        if not prd.content_available or prd.source_sha256 != canonical.source_sha256:
            raise WebError(
                "prd_source_stale",
                "Canonical PRD source does not match the parsed revision. Re-parse first.",
            )
        if action == "review":
            if prd.status != PRDStatus.draft:
                raise WebError(
                    "transition_refused",
                    "PRD must be in draft status to mark reviewed.",
                )
            title = "Mark PRD reviewed"
            details = [
                f"Campaign: {prd.id} ({prd.title})",
                f"Status transition: {prd.status.value} -> reviewed",
                f"Reviewer: {actor}",
            ]
        elif action == "approve":
            if prd.status != PRDStatus.reviewed:
                raise WebError(
                    "transition_refused", "PRD must be in reviewed status before approval."
                )
            title = "Approve PRD"
            details = [
                f"Campaign: {prd.id} ({prd.title})",
                f"Status transition: {prd.status.value} -> approved",
                f"Approver: {actor}",
            ]
        elif action == "resolve_decision":
            if prd.status == PRDStatus.rejected:
                raise WebError(
                    "transition_refused",
                    "Cannot resolve decisions on a rejected PRD.",
                )
            if not decision_id:
                raise WebError("invalid_request", "Decision ID is required.")
            parsed = parse_prd(canonical.markdown, prd_id=parse_prd_id)
            if parsed.errors:
                raise WebError(
                    "parse_error",
                    "PRD source has parse errors; fix them before resolving decisions.",
                )
            tasks = backend.list_tasks(prd_id=prd.id)
            decisions = find_unresolved_decisions(
                canonical.markdown, prd=parsed.prd, tasks=tasks or None,
            )
            target = next((item for item in decisions if item.id == decision_id), None)
            if target is None:
                raise WebError("decision_not_found", "Unresolved decision not found in PRD.")
            title = f"Resolve decision {decision_id}"
            details = [
                f"Campaign: {prd.id} ({prd.title})",
                f"Decision: {target.id} ({target.kind.value})",
                f"Resolved by: {actor}",
            ]
        else:
            raise WebError("invalid_action", "Unknown PRD action.")
        return {
            "title": title,
            "details": [item[:8192] for item in details],
            "requires_reason": False,
            "resolutions": [],
            "requires_confirmation": True,
            "binding": {
                "kind": "prd_action",
                "prd_id": prd.id,
                "action": action,
                "expected_revision": prd.revision,
                "expected_status": prd.status.value,
                "expected_source_sha256": prd.source_sha256,
                "decision_id": decision_id,
                "resolution": resolution,
                "notes": notes,
            },
        }


def execute_prd_action(
    repository: Repository, actor: str, request: dict[str, Any],
) -> dict[str, Any]:
    binding = request["binding"]
    prd_id = str(binding["prd_id"])
    action = str(binding["action"])
    parse_prd_id = "prd" if prd_id == "default" else prd_id
    state_dir = resolve_enrolled_state_dir(Path(repository.root))

    if action in {"review", "approve"}:
        notes = request.get("notes") if request.get("notes") is not None else binding.get("notes")
        backend = _open_backend(state_dir, project_root=Path(repository.root))
        try:
            with backend.claim_operation_lock():
                project = backend.get_project()
                if project is None or project.id != repository.project_id:
                    raise WebError("project_identity_changed", "Repository identity changed.")
                prd = backend.get_prd(prd_id)
                if (
                    prd is None
                    or prd.revision != binding["expected_revision"]
                    or prd.status.value != binding["expected_status"]
                    or prd.source_sha256 != binding["expected_source_sha256"]
                ):
                    raise WebError(
                        "stale_preview", "PRD changed since preview. Refresh and preview again."
                    )
                try:
                    canonical = ingest_prd_source_for_id(state_dir, parse_prd_id)
                except PrdSourceIngestError as exc:
                    raise WebError(
                        "prd_source_stale",
                        _sanitize_message(exc.message, repository, state_dir),
                    ) from None
                if (
                    not prd.content_available
                    or prd.source_bytes != canonical.source_bytes
                    or prd.source_sha256 != canonical.source_sha256
                    or prd.material_sha256 is None
                    or prd.content_event_id is None
                ):
                    raise WebError(
                        "stale_preview",
                        "Canonical PRD source is not synchronized with the parsed revision.",
                    )

                def _scope(payload: dict[str, object]) -> dict[str, object]:
                    if prd.id not in _DEFAULT_PRD_IDS:
                        payload["prd_id"] = prd.id
                    return payload

                now = SystemClock().now()
                if action == "approve":
                    if prd.status != PRDStatus.reviewed:
                        raise WebError(
                            "prd_review_refused",
                            "PRD must be in reviewed status before approval.",
                        )
                    draft = EventDraft(
                        timestamp=now,
                        actor="anvil-cli",
                        action="prd.approved",
                        target_kind="prd",
                        target_id=project.id,
                        payload_json=_scope(
                            {
                                "project_id": project.id,
                                "expected_revision": prd.revision,
                                "expected_status": prd.status.value,
                                "binding_version": 1,
                                "source_sha256": prd.source_sha256,
                                "material_sha256": prd.material_sha256,
                                "content_event_id": prd.content_event_id,
                                "review_event_id": prd.review_event_id,
                                "approver": actor,
                            }
                        ),
                    )
                else:
                    if prd.status != PRDStatus.draft:
                        raise WebError(
                            "prd_review_refused",
                            "PRD must be in draft status before review.",
                        )
                    draft = EventDraft(
                        timestamp=now,
                        actor="anvil-cli",
                        action="prd.reviewed",
                        target_kind="prd",
                        target_id=project.id,
                        payload_json=_scope(
                            {
                                "project_id": project.id,
                                "expected_revision": prd.revision,
                                "expected_status": prd.status.value,
                                "binding_version": 1,
                                "source_sha256": prd.source_sha256,
                                "material_sha256": prd.material_sha256,
                                "content_event_id": prd.content_event_id,
                                "reviewer": actor,
                                "notes": str(notes) if notes is not None else None,
                            }
                        ),
                    )
                try:
                    backend.append(draft)
                except EventRejected as exc:
                    raise WebError(
                        "prd_review_refused",
                        _sanitize_message(
                            str(exc), repository, state_dir, fallback="PRD review refused.",
                        ),
                    ) from None
        finally:
            backend.close()
        return {"ok": True, "prd_id": prd_id, "action": action}

    if action == "resolve_decision":
        from anvil.planning.decisions import (
            ResolutionError,
            apply_decision_to_markdown,
            find_unresolved_decisions,
        )
        from anvil.planning.prd_persistence import build_prd_persistence_plan
        from anvil.planning.template import parse_prd
        from anvil.state.transitions import TransitionError, prd_decision_resolved

        resolution = request.get("resolution")
        if resolution is None:
            resolution = binding.get("resolution")
        if not isinstance(resolution, str) or not resolution.strip():
            raise WebError("invalid_request", "A non-empty resolution is required.")

        backend = _open_backend(state_dir, project_root=Path(repository.root))
        try:
            with backend.claim_operation_lock():
                project = backend.get_project()
                if project is None or project.id != repository.project_id:
                    raise WebError("project_identity_changed", "Repository identity changed.")
                prd = backend.get_prd(prd_id)
                if (
                    prd is None
                    or prd.revision != binding["expected_revision"]
                    or prd.status.value != binding["expected_status"]
                    or prd.source_sha256 != binding["expected_source_sha256"]
                ):
                    raise WebError(
                        "stale_preview", "PRD changed since preview. Refresh and preview again."
                    )
                try:
                    canonical = ingest_prd_source_for_id(state_dir, parse_prd_id)
                except PrdSourceIngestError as exc:
                    raise WebError(
                        "prd_source_stale",
                        _sanitize_message(exc.message, repository, state_dir),
                    ) from None
                if (
                    not prd.content_available
                    or prd.source_bytes != canonical.source_bytes
                    or prd.source_sha256 != canonical.source_sha256
                    or prd.material_sha256 is None
                    or prd.content_event_id is None
                ):
                    raise WebError(
                        "stale_preview",
                        "Canonical PRD source is not synchronized with the parsed revision.",
                    )
                parsed = parse_prd(canonical.markdown, prd_id=parse_prd_id)
                if parsed.errors:
                    raise WebError(
                        "parse_error",
                        "PRD source has parse errors; fix them before resolving decisions.",
                    )
                tasks = backend.list_tasks(prd_id=prd.id)
                decisions = find_unresolved_decisions(
                    canonical.markdown, prd=parsed.prd, tasks=tasks or None,
                )
                target = next((d for d in decisions if d.id == binding["decision_id"]), None)
                if target is None:
                    raise WebError("decision_not_found", "Unresolved decision not found in PRD.")
                now = SystemClock().now()
                try:
                    transition_payload = prd_decision_resolved(
                        prd,
                        decision_id=target.id,
                        prd_ref=target.prd_ref,
                        resolution=resolution,
                        resolved_by=actor,
                        now=now,
                    )
                    resolution_result = apply_decision_to_markdown(
                        canonical.markdown, decision=target, resolution=resolution
                    )
                except TransitionError as exc:
                    raise WebError(
                        exc.code,
                        _sanitize_message(exc.message, repository, state_dir),
                    ) from None
                except ResolutionError as exc:
                    raise WebError(
                        "resolution_failed",
                        _sanitize_message(str(exc), repository, state_dir),
                    ) from None

                re_parsed = parse_prd(resolution_result.markdown, prd_id=parse_prd_id)
                if re_parsed.errors:
                    raise WebError(
                        "parse_error",
                        "Resolved PRD markdown failed validation.",
                    )
                try:
                    updated_source = replace_prd_source_for_id(
                        state_dir,
                        parse_prd_id,
                        expected_sha256=canonical.source_sha256,
                        markdown=resolution_result.markdown,
                    )
                except PrdSourceIngestError as exc:
                    code = "stale_preview" if exc.code == "source_changed" else exc.code
                    raise WebError(
                        code, _sanitize_message(exc.message, repository, state_dir),
                    ) from None

                decision_draft = EventDraft(
                    timestamp=now,
                    actor="anvil-cli",
                    action="prd.decision_resolved",
                    target_kind="prd",
                    target_id=prd.id,
                    payload_json={
                        "project_id": project.id,
                        "prd_id": prd.id,
                        "decision_id": target.id,
                        "decision_kind": target.kind.value,
                        "prd_ref": transition_payload["prd_ref"],
                        "resolution": transition_payload["resolution"],
                        "resolved_by": actor,
                        "section": resolution_result.section,
                        "before": resolution_result.before,
                        "after": resolution_result.after,
                    },
                )
                events_path = state_dir / "events.jsonl"
                log_size_before = events_path.stat().st_size
                try:
                    backend.append(decision_draft)
                except BaseException as exc:
                    if not _event_appended_after(
                        events_path, previous_size=log_size_before, draft=decision_draft
                    ):
                        try:
                            replace_prd_source_for_id(
                                state_dir,
                                parse_prd_id,
                                expected_sha256=updated_source.source_sha256,
                                markdown=canonical.markdown,
                            )
                        except BaseException:
                            raise WebError(
                                "outcome_unknown",
                                "Decision resolution failed and disk restore "
                                "could not be confirmed.",
                            ) from None
                        if isinstance(exc, EventRejected):
                            raise WebError(
                                "resolution_failed",
                                _sanitize_message(
                                    str(exc),
                                    repository,
                                    state_dir,
                                    fallback="Decision resolution refused.",
                                ),
                            ) from None
                        raise
                    raise WebError(
                        "outcome_unknown",
                        "Decision recorded on disk, but refreshing state could not be confirmed.",
                    ) from None

                try:
                    persistence = build_prd_persistence_plan(
                        backend,
                        re_parsed,
                        updated_source,
                        project_id=project.id,
                        is_default=(prd_id == "default"),
                        actor="anvil-cli",
                        clock=SystemClock(),
                        project_root=Path(repository.root),
                    )
                    if persistence.draft is not None:
                        backend.append(persistence.draft)
                except BaseException:
                    raise WebError(
                        "outcome_unknown",
                        "Decision recorded on disk, but refreshing state could not be confirmed.",
                    ) from None
        finally:
            backend.close()
        return {
            "ok": True,
            "prd_id": prd_id,
            "action": action,
            "decision_id": binding["decision_id"],
        }

    raise WebError("invalid_action", "Unknown PRD action.")


def _load_effective_config(
    state_dir: Path,
    project_name: str,
    project_id: str,
    repository: Repository,
) -> Any:
    from anvil.config import (
        Config,
        _normalize_config_aliases,
        _read_yaml_mapping,
        global_config_path,
        load_merged_config,
    )

    config_path = state_dir / "config.yaml"
    if config_path.exists():
        try:
            return load_merged_config(config_path)
        except Exception as exc:
            raise WebError(
                "invalid_config",
                _sanitize_message(
                    f"Invalid project configuration: {exc}",
                    repository,
                    state_dir,
                    fallback="Invalid project configuration.",
                ),
            ) from None

    base = Config(project_name=project_name, project_id=project_id)
    gpath = global_config_path()
    if not gpath.exists():
        return base
    try:
        mapping = _normalize_config_aliases(_read_yaml_mapping(gpath))
    except Exception as exc:
        raise WebError(
            "invalid_config",
            _sanitize_message(
                f"Invalid global configuration: {exc}",
                repository,
                state_dir,
                fallback="Invalid global configuration.",
            ),
        ) from None

    updates: dict[str, Any] = {}
    for key in (
        "llm_provider",
        "llm_allow_api",
        "llm_model",
        "llm_tier",
        "llm_reasoning_effort",
        "auto_expand",
        "auto_expand_threshold",
        "score_ceiling",
        "bedrock_region",
        "bedrock_profile",
        "custom_base_url",
        "custom_api_key_env",
    ):
        if key in mapping and mapping[key] is not None:
            updates[key] = mapping[key]
    if "auto_expand" in updates and not isinstance(updates["auto_expand"], bool):
        updates.pop("auto_expand")
    if "llm_allow_api" in updates and not isinstance(updates["llm_allow_api"], bool):
        raise WebError("invalid_config", "llm_allow_api in global config must be a boolean.")
    try:
        return dataclasses.replace(base, **updates)
    except (TypeError, ValueError) as exc:
        raise WebError(
            "invalid_config",
            _sanitize_message(
                f"Invalid global configuration: {exc}",
                repository,
                state_dir,
                fallback="Invalid global configuration.",
            ),
        ) from None


def _resolve_overseer_provider(
    config: Any,
    *,
    use_llm: bool,
    provider_name: str | None,
    model_name: str | None,
    reasoning_effort: str | None,
    repository: Repository,
    state_dir: Path,
) -> tuple[Any | None, str | None]:
    if not use_llm:
        return None, None
    from anvil.planning.llm_planner import PlannerProviderUnavailable, resolve_planner_provider

    effective = config
    if provider_name is not None:
        if provider_name != effective.llm_provider and model_name is None:
            effective = dataclasses.replace(
                effective,
                llm_provider=provider_name,
                llm_model=None,
                llm_tier=None,
            )
        else:
            effective = dataclasses.replace(effective, llm_provider=provider_name)
    if reasoning_effort is not None:
        effective = dataclasses.replace(effective, llm_reasoning_effort=reasoning_effort)
    try:
        return resolve_planner_provider(effective, model_override=model_name)
    except PlannerProviderUnavailable as exc:
        raise WebError(
            "provider_unavailable",
            _sanitize_message(
                str(exc),
                repository,
                state_dir,
                fallback="Selected LLM provider is unavailable.",
            ),
        ) from None


def _resolve_scope_prd(
    backend: SqliteBackend,
    *,
    prd_id: str | None,
    all_prds: bool,
    repository: Repository,
    state_dir: Path,
) -> str | None:
    if all_prds:
        return None
    try:
        resolved = canonical_prd_id(resolve_prd_id(backend, prd_id))
    except PrdAmbiguityError as exc:
        raise WebError(
            "prd_ambiguous",
            _sanitize_message(str(exc), repository, state_dir, fallback="Ambiguous PRD selection."),
        ) from None
    if backend.get_prd(resolved) is None:
        raise WebError("prd_not_found", "Selected PRD was not found in state.")
    return resolved


def _lookup_scoped_task(
    backend: SqliteBackend,
    *,
    scoped_prd_id: str | None,
    task_id: str,
) -> Task:
    if ":" in task_id:
        task = backend.get_task(task_id)
        if task is None or (scoped_prd_id is not None and task.prd_id != scoped_prd_id):
            raise WebError("task_not_found", "Task was not found in the selected PRD.")
        return task
    lookup_id = (
        task_id
        if scoped_prd_id is None or scoped_prd_id in _DEFAULT_PRD_IDS
        else f"{scoped_prd_id}:{task_id}"
    )
    task = backend.get_task(lookup_id)
    if task is None:
        raise WebError("task_not_found", "Task was not found in the selected PRD.")
    return task


def preview_score_action(
    repository: Repository,
    actor: str,
    request: dict[str, Any],
) -> dict[str, Any]:
    _ = actor
    prd_id = request.get("prd_id")
    all_prds = bool(request.get("all_prds", False))
    task_id = request.get("task_id")
    rescore = bool(request.get("rescore", False))
    use_llm = bool(request.get("use_llm", False))
    provider_name = request.get("provider")
    model_name = request.get("model")
    reasoning_effort = request.get("reasoning_effort")
    state_dir = resolve_enrolled_state_dir(Path(repository.root))

    with _read_backend(repository) as (backend, _, __):
        project = backend.get_project()
        assert project is not None
        scoped_prd_id = _resolve_scope_prd(
            backend,
            prd_id=prd_id,
            all_prds=all_prds,
            repository=repository,
            state_dir=state_dir,
        )
        config = _load_effective_config(state_dir, project.name, project.id, repository)
        _, provider_slug = _resolve_overseer_provider(
            config,
            use_llm=use_llm,
            provider_name=provider_name,
            model_name=model_name,
            reasoning_effort=reasoning_effort,
            repository=repository,
            state_dir=state_dir,
        )
        if task_id is not None:
            task = _lookup_scoped_task(backend, scoped_prd_id=scoped_prd_id, task_id=str(task_id))
            tasks_to_score = [task]
            resolved_task_id: str | None = task.id
        else:
            all_tasks = backend.list_tasks(prd_id=scoped_prd_id)
            tasks_to_score = [
                t for t in all_tasks if rescore or not _scores_complete(t)
            ]
            resolved_task_id = None

    scope_label = (
        f"Task {resolved_task_id}"
        if resolved_task_id is not None
        else ("All PRDs" if all_prds else f"PRD {scoped_prd_id}")
    )
    mode_label = (
        f"LLM-augmented ({provider_slug})"
        if use_llm and provider_slug
        else "Deterministic heuristic"
    )
    details = [
        f"Scope: {scope_label}",
        f"Tasks queued for scoring: {len(tasks_to_score)}",
        f"Mode: {mode_label}",
    ]
    if model_name:
        details.append(f"Model override: {model_name}")
    if reasoning_effort:
        details.append(f"Reasoning effort: {reasoning_effort}")
    if not tasks_to_score:
        details.append("All tasks in scope already have complete scores.")

    return {
        "title": "Score tasks",
        "details": [item[:8192] for item in details],
        "requires_reason": False,
        "resolutions": [],
        "requires_confirmation": True,
        "binding": {
            "kind": "score",
            "prd_id": scoped_prd_id,
            "all_prds": all_prds,
            "task_id": resolved_task_id,
            "rescore": rescore,
            "use_llm": use_llm,
            "provider": provider_name,
            "model": model_name,
            "reasoning_effort": reasoning_effort,
        },
    }


def execute_score_action(
    repository: Repository,
    actor: str,
    request: dict[str, Any],
) -> dict[str, Any]:
    from anvil.config import DEFAULT_AUTO_EXPAND_THRESHOLD
    from anvil.planning.scoring import (
        IncompleteScoreError,
        build_recursive_expansion_queue,
        require_complete_score,
        score_task,
    )

    binding = request["binding"]
    scoped_prd_id: str | None = binding.get("prd_id")
    all_prds = bool(binding.get("all_prds", False))
    task_id: str | None = binding.get("task_id")
    rescore = bool(binding.get("rescore", False))
    use_llm = bool(binding.get("use_llm", False))
    provider_name = binding.get("provider")
    model_name = binding.get("model")
    reasoning_effort = binding.get("reasoning_effort")
    state_dir = resolve_enrolled_state_dir(Path(repository.root))

    with _read_backend(repository) as (backend, _, __):
        project = backend.get_project()
        assert project is not None
        if not all_prds and scoped_prd_id is not None and backend.get_prd(scoped_prd_id) is None:
            raise WebError("prd_not_found", "Selected PRD was not found in state.")
        config = _load_effective_config(state_dir, project.name, project.id, repository)
        provider, provider_used = _resolve_overseer_provider(
            config,
            use_llm=use_llm,
            provider_name=provider_name,
            model_name=model_name,
            reasoning_effort=reasoning_effort,
            repository=repository,
            state_dir=state_dir,
        )
        if task_id is not None:
            task = _lookup_scoped_task(backend, scoped_prd_id=scoped_prd_id, task_id=task_id)
            tasks_to_score = [task]
        else:
            all_tasks = backend.list_tasks(prd_id=scoped_prd_id)
            tasks_to_score = [
                t for t in all_tasks if rescore or not _scores_complete(t)
            ]

    auto_expand = config.auto_expand if config is not None else True
    expand_threshold = (
        config.auto_expand_threshold if config is not None else DEFAULT_AUTO_EXPAND_THRESHOLD
    )

    if not tasks_to_score:
        with _read_backend(repository) as (backend, _, __):
            queue = (
                build_recursive_expansion_queue(
                    backend.list_tasks(prd_id=scoped_prd_id), threshold=expand_threshold
                )
                if auto_expand
                else []
            )
        return {
            "prd_id": scoped_prd_id,
            "all_prds": all_prds,
            "count": 0,
            "scored_task_ids": [],
            "provider_used": provider_used,
            "expansion_queue": [c._asdict() for c in queue],
        }

    # Compute LLM / deterministic scores outside SQLite lock so concurrent writes stay responsive.
    scored_tasks: list[tuple[Task, Any]] = []
    for task in tasks_to_score:
        try:
            computed = require_complete_score(score_task(task, provider=provider))
        except IncompleteScoreError as exc:
            raise WebError(
                "score_incomplete",
                _sanitize_message(
                    str(exc), repository, state_dir, fallback="Incomplete task score."
                ),
            ) from None
        scored_tasks.append((task, computed))

    backend = _open_backend(state_dir, project_root=Path(repository.root))
    try:
        with backend.claim_operation_lock():
            project = backend.get_project()
            if project is None or project.id != repository.project_id:
                raise WebError("project_identity_changed", "Repository identity changed.")
            clock = SystemClock()
            recorded_ids: list[str] = []
            for task, computed_score in scored_tasks:
                if backend.get_task(task.id) is None:
                    raise WebError("task_not_found", f"Task '{task.id}' no longer exists.")
                now = clock.now()
                draft = EventDraft(
                    timestamp=now,
                    actor=actor,
                    action="task.scored",
                    target_kind="task",
                    target_id=task.id,
                    payload_json={
                        "task_id": task.id,
                        "scores": {
                            "complexity": computed_score.complexity,
                            "parallelizability": computed_score.parallelizability,
                            "context_load": computed_score.context_load,
                            "blast_radius": computed_score.blast_radius,
                            "review_risk": computed_score.review_risk,
                            "agent_suitability": computed_score.agent_suitability,
                        },
                        "explanation": computed_score.explanation,
                    },
                )
                backend.append(draft)
                recorded_ids.append(task.id)

            expansion_queue = (
                build_recursive_expansion_queue(
                    backend.list_tasks(prd_id=scoped_prd_id), threshold=expand_threshold
                )
                if auto_expand
                else []
            )
    finally:
        backend.close()

    return {
        "prd_id": scoped_prd_id,
        "all_prds": all_prds,
        "count": len(recorded_ids),
        "scored_task_ids": recorded_ids,
        "provider_used": provider_used,
        "expansion_queue": [c._asdict() for c in expansion_queue],
    }


def _collect_plan_warnings(parsed: Any) -> list[str]:
    if not parsed.errors:
        return []
    from anvil.planning.diagnostics import format_parse_error, parse_diagnostic_report

    report = parse_diagnostic_report(parsed.errors)
    return [format_parse_error(err) for err in report.entries]


def _unsafe_orphan_error(
    backend: SqliteBackend,
    classification: Any,
    repository: Repository,
    state_dir: Path,
) -> WebError:
    from anvil.planning._plan_helpers import orphan_prune_advice

    advice = orphan_prune_advice(backend, classification, force_option="--prune-force")
    active = {c.task_id: c for c in backend.list_active_claims()}
    orphan_lines = [
        f"{t.id} ({t.status.value}): {t.title}"
        + (f" [claim {active[t.id].bundle_claim_id or active[t.id].id}]" if t.id in active else "")
        for t in classification.unsafe_task_orphans
    ]
    message = (
        f"{len(classification.unsafe_task_orphans)} orphan task(s) were removed from the PRD "
        f"but have advanced past ready status: {'; '.join(orphan_lines)}. {advice}"
    )
    return WebError(
        "unsafe_orphans",
        _sanitize_message(
            message, repository, state_dir, fallback="Unsafe orphan tasks block plan."
        ),
    )


def preview_plan_action(
    repository: Repository,
    actor: str,
    request: dict[str, Any],
) -> dict[str, Any]:
    _ = actor
    from anvil.config import DEFAULT_BUNDLE_MAX_SERIAL_STAGES, DEFAULT_BUNDLE_MAX_TASKS
    from anvil.planning._plan_helpers import classify_orphans, has_tasks_section
    from anvil.planning.inference import (
        BundlePlanningError,
        PathIdentityError,
        build_bundle_plan,
        infer_conflict_groups,
        infer_dependencies,
    )
    from anvil.planning.template import parse_prd
    from anvil.state.models import TERMINAL_TASK_STATUSES

    prd_id = request.get("prd_id")
    expected_prd_revision = request.get("expected_prd_revision")
    expected_source_digest = request.get("expected_source_digest")
    use_llm = bool(request.get("use_llm", False))
    no_llm = bool(request.get("no_llm", True))
    provider_name = request.get("provider")
    model_name = request.get("model")
    reasoning_effort = request.get("reasoning_effort")
    prune_force = bool(request.get("prune_force", False))
    propose_bundles = bool(request.get("propose_bundles", False))
    acknowledge_bundle_limits = bool(request.get("acknowledge_bundle_limits", False))
    state_dir = resolve_enrolled_state_dir(Path(repository.root))
    project_root = Path(repository.root)

    with _read_backend(repository) as (backend, _, __):
        project = backend.get_project()
        assert project is not None
        scope_prd_id = _resolve_scope_prd(
            backend,
            prd_id=prd_id,
            all_prds=False,
            repository=repository,
            state_dir=state_dir,
        )
        assert scope_prd_id is not None
        stored_prd = backend.get_prd(scope_prd_id)
        assert stored_prd is not None
        if expected_prd_revision is not None and stored_prd.revision != int(expected_prd_revision):
            raise WebError("stale_preview", "PRD changed since last read. Refresh and try again.")
        parse_prd_id = "prd" if scope_prd_id == "default" else scope_prd_id
        try:
            source = ingest_prd_source_for_id(state_dir, parse_prd_id)
        except PrdSourceIngestError as exc:
            raise WebError(
                exc.code,
                _sanitize_message(
                    exc.message, repository, state_dir, fallback="PRD source unavailable."
                ),
            ) from None
        if expected_source_digest is not None and source.source_sha256 != expected_source_digest:
            raise WebError(
                "stale_preview", "PRD source changed since last read. Refresh and try again."
            )

        config = _load_effective_config(state_dir, project.name, project.id, repository)
        parsed = parse_prd(source.markdown, prd_id=parse_prd_id)
        needs_backstop = (
            len(parsed.tasks) == 0
            and len(parsed.features) > 0
            and not no_llm
            and not has_tasks_section(source.markdown)
        )
        if no_llm and len(parsed.tasks) == 0 and len(parsed.features) > 0:
            raise WebError(
                "no_tasks",
                "PRD has features but no tasks. "
                "Author tasks under ## Tasks or enable LLM generation.",
            )
        _, provider_slug = _resolve_overseer_provider(
            config,
            use_llm=use_llm or needs_backstop,
            provider_name=provider_name,
            model_name=model_name,
            reasoning_effort=reasoning_effort,
            repository=repository,
            state_dir=state_dir,
        )

        classification = classify_orphans(
            backend.list_tasks(prd_id=scope_prd_id),
            {t.id for t in parsed.tasks},
            backend.list_features(prd_id=scope_prd_id),
            {f.id for f in parsed.features},
        )
        if classification.unsafe_task_orphans and not prune_force:
            raise _unsafe_orphan_error(backend, classification, repository, state_dir)

        subset_ids = {t.id for t in parsed.tasks}
        orphan_ids = {
            t.id
            for t in (classification.safe_task_orphans + classification.unsafe_task_orphans)
        }
        other_prd_tasks = [
            t
            for t in backend.list_tasks()
            if (
                t.id not in subset_ids
                and t.id not in orphan_ids
                and t.status not in TERMINAL_TASK_STATUSES
            )
        ]
        try:
            subset_with_deps = infer_dependencies(parsed.tasks, project_root=project_root)
            _, conflict_groups = infer_conflict_groups(
                subset_with_deps + other_prd_tasks,
                project_root=project_root,
            )
            bundle_report = None
            if propose_bundles:
                bundle_report = build_bundle_plan(
                    parsed.tasks,
                    max_tasks=config.bundle_max_tasks if config else DEFAULT_BUNDLE_MAX_TASKS,
                    max_serial_stages=(
                        config.bundle_max_serial_stages
                        if config
                        else DEFAULT_BUNDLE_MAX_SERIAL_STAGES
                    ),
                    project_root=project_root,
                )
        except PathIdentityError as exc:
            raise WebError(
                "path_identity_error",
                _sanitize_message(str(exc), repository, state_dir, fallback="Invalid task path."),
            ) from None
        except BundlePlanningError as exc:
            raise WebError(
                "invalid_bundle_graph",
                _sanitize_message(
                    str(exc), repository, state_dir, fallback="Invalid bundle graph."
                ),
            ) from None

        if (
            bundle_report is not None
            and bundle_report.limit_breaches
            and not acknowledge_bundle_limits
        ):
            raise WebError(
                "bundle_limits_exceeded",
                "Bundle execution wave exceeds configured throughput limits; "
                "replan the graph or acknowledge bundle limits.",
            )

    details = [
        f"Campaign: {scope_prd_id} (revision {stored_prd.revision})",
        f"Parsed features: {len(parsed.features)}, tasks: {len(parsed.tasks)}",
        f"Inferred conflict groups: {len(conflict_groups)}",
    ]
    if classification.safe_task_orphans or classification.unsafe_task_orphans:
        details.append(
            f"Orphan tasks to prune: "
            f"{len(classification.safe_task_orphans) + len(classification.unsafe_task_orphans)}"
        )
    if bundle_report is not None:
        details.append(f"Proposed bundles: {len(bundle_report.proposed_bundles)}")
    if use_llm or needs_backstop:
        details.append(f"LLM augmentation: {provider_slug or 'default'}")
    warnings = _collect_plan_warnings(parsed)
    if warnings:
        details.append(f"Parse warnings: {len(warnings)}")

    return {
        "title": f"Plan PRD '{scope_prd_id}'",
        "details": [item[:8192] for item in details],
        "requires_reason": False,
        "resolutions": [],
        "requires_confirmation": True,
        "binding": {
            "kind": "plan",
            "prd_id": scope_prd_id,
            "parse_prd_id": parse_prd_id,
            "expected_prd_revision": stored_prd.revision,
            "expected_prd_source_sha256": stored_prd.source_sha256,
            "expected_disk_source_sha256": source.source_sha256,
            "use_llm": use_llm,
            "no_llm": no_llm,
            "provider": provider_name,
            "model": model_name,
            "reasoning_effort": reasoning_effort,
            "prune_force": prune_force,
            "propose_bundles": propose_bundles,
            "acknowledge_bundle_limits": acknowledge_bundle_limits,
        },
    }


def execute_plan_action(
    repository: Repository,
    actor: str,
    request: dict[str, Any],
) -> dict[str, Any]:
    from anvil.config import DEFAULT_BUNDLE_MAX_SERIAL_STAGES, DEFAULT_BUNDLE_MAX_TASKS
    from anvil.planning._plan_helpers import (
        build_prd_revision_draft,
        build_prune_event_drafts,
        classify_orphans,
        emit_planning_batch,
        has_tasks_section,
        planning_refusal_text,
    )
    from anvil.planning.inference import (
        BundlePlanningError,
        InferenceResult,
        PathIdentityError,
        build_bundle_plan,
        infer_conflict_groups,
        infer_dependencies,
    )
    from anvil.planning.llm import LLMProviderError
    from anvil.planning.llm_planner import TaskGenerationError, generate_tasks_markdown
    from anvil.planning.scoring import preserve_unchanged_scores
    from anvil.planning.template import parse_prd
    from anvil.state.models import TERMINAL_TASK_STATUSES

    binding = request["binding"]
    scope_prd_id = str(binding["prd_id"])
    parse_prd_id = str(binding["parse_prd_id"])
    expected_prd_revision = int(binding["expected_prd_revision"])
    expected_prd_source_sha256 = binding.get("expected_prd_source_sha256")
    expected_disk_source_sha256 = str(binding["expected_disk_source_sha256"])
    use_llm = bool(binding.get("use_llm", False))
    no_llm = bool(binding.get("no_llm", True))
    provider_name = binding.get("provider")
    model_name = binding.get("model")
    reasoning_effort = binding.get("reasoning_effort")
    prune_force = bool(binding.get("prune_force", False))
    propose_bundles = bool(binding.get("propose_bundles", False))
    acknowledge_bundle_limits = bool(binding.get("acknowledge_bundle_limits", False))

    state_dir = resolve_enrolled_state_dir(Path(repository.root))
    project_root = Path(repository.root)

    with _read_backend(repository) as (read_backend, _, __):
        project = read_backend.get_project()
        assert project is not None
        stored_prd = read_backend.get_prd(scope_prd_id)
        if (
            stored_prd is None
            or stored_prd.revision != expected_prd_revision
            or stored_prd.source_sha256 != expected_prd_source_sha256
        ):
            raise WebError(
                "stale_preview", "PRD changed since preview. Refresh and preview again."
            )
        try:
            source = ingest_prd_source_for_id(state_dir, parse_prd_id)
        except PrdSourceIngestError as exc:
            raise WebError(
                exc.code,
                _sanitize_message(
                    exc.message, repository, state_dir, fallback="PRD source unavailable."
                ),
            ) from None
        if source.source_sha256 != expected_disk_source_sha256:
            raise WebError(
                "stale_preview", "PRD source changed since preview. Refresh and preview again."
            )
        config = _load_effective_config(state_dir, project.name, project.id, repository)

    pre_parsed = parse_prd(source.markdown, prd_id=parse_prd_id)
    needs_backstop = (
        len(pre_parsed.tasks) == 0
        and len(pre_parsed.features) > 0
        and not no_llm
        and not has_tasks_section(source.markdown)
    )
    if no_llm and len(pre_parsed.tasks) == 0 and len(pre_parsed.features) > 0:
        raise WebError(
            "no_tasks",
            "PRD has features but no tasks. Author tasks under ## Tasks or enable LLM generation.",
        )

    provider, provider_used = _resolve_overseer_provider(
        config,
        use_llm=use_llm or needs_backstop,
        provider_name=provider_name,
        model_name=model_name,
        reasoning_effort=reasoning_effort,
        repository=repository,
        state_dir=state_dir,
    )

    llm_generated_count = 0
    if needs_backstop:
        assert provider is not None
        try:
            gen_result = generate_tasks_markdown(
                source.markdown,
                pre_parsed.features,
                provider=provider,
                prd_id=parse_prd_id,
            )
        except (LLMProviderError, TaskGenerationError) as exc:
            raise WebError(
                "task_generation_failed",
                _sanitize_message(
                    str(exc), repository, state_dir, fallback="LLM task generation failed."
                ),
            ) from None
        new_markdown = source.markdown.rstrip() + "\n\n" + gen_result.markdown.strip() + "\n"
        prospective = parse_prd(new_markdown, prd_id=parse_prd_id, provider=provider)
        try:
            updated_source = replace_prd_source_for_id(
                state_dir,
                parse_prd_id,
                expected_sha256=source.source_sha256,
                markdown=new_markdown,
            )
        except PrdSourceIngestError as exc:
            code = "stale_preview" if exc.code == "source_changed" else exc.code
            raise WebError(
                code,
                _sanitize_message(
                    exc.message, repository, state_dir, fallback="Could not update PRD source."
                ),
            ) from None
        source = updated_source
        parsed = prospective
        llm_generated_count = len(parsed.tasks)
        provider_used = gen_result.provider_used
    else:
        parsed = parse_prd(source.markdown, prd_id=parse_prd_id, provider=provider)

    bundle_report = None
    if propose_bundles:
        try:
            bundle_report = build_bundle_plan(
                parsed.tasks,
                max_tasks=config.bundle_max_tasks if config else DEFAULT_BUNDLE_MAX_TASKS,
                max_serial_stages=(
                    config.bundle_max_serial_stages
                    if config
                    else DEFAULT_BUNDLE_MAX_SERIAL_STAGES
                ),
                project_root=project_root,
            )
        except PathIdentityError as exc:
            raise WebError(
                "path_identity_error",
                _sanitize_message(str(exc), repository, state_dir, fallback="Invalid task path."),
            ) from None
        except BundlePlanningError as exc:
            raise WebError(
                "invalid_bundle_graph",
                _sanitize_message(
                    str(exc), repository, state_dir, fallback="Invalid bundle graph."
                ),
            ) from None
        if bundle_report.limit_breaches and not acknowledge_bundle_limits:
            raise WebError(
                "bundle_limits_exceeded",
                "Bundle execution wave exceeds configured throughput limits; "
                "replan the graph or acknowledge bundle limits.",
            )

    backend = _open_backend(state_dir, project_root=project_root)
    try:
        with backend.claim_operation_lock():
            project = backend.get_project()
            if project is None or project.id != repository.project_id:
                raise WebError("project_identity_changed", "Repository identity changed.")
            stored_prd = backend.get_prd(scope_prd_id)
            if (
                stored_prd is None
                or stored_prd.revision != expected_prd_revision
                or stored_prd.source_sha256 != expected_prd_source_sha256
            ):
                raise WebError(
                    "stale_preview", "PRD changed since preview. Refresh and preview again."
                )

            clock = SystemClock()
            classification = classify_orphans(
                backend.list_tasks(prd_id=scope_prd_id),
                {t.id for t in parsed.tasks},
                backend.list_features(prd_id=scope_prd_id),
                {f.id for f in parsed.features},
            )
            if classification.unsafe_task_orphans and not prune_force:
                raise _unsafe_orphan_error(backend, classification, repository, state_dir)

            try:
                prd_revision_draft = build_prd_revision_draft(
                    backend,
                    parsed,
                    source,
                    actor=actor,
                    clock=clock,
                    project_root=project_root,
                )
            except ValueError:
                raise WebError(
                    "invalid_prd_revision",
                    "Planning source could not be bound to the persisted PRD.",
                ) from None

            subset_ids = {t.id for t in parsed.tasks}
            orphan_ids = {
                t.id
                for t in (classification.safe_task_orphans + classification.unsafe_task_orphans)
            }
            other_prd_tasks = [
                t
                for t in backend.list_tasks()
                if (
                    t.id not in subset_ids
                    and t.id not in orphan_ids
                    and t.status not in TERMINAL_TASK_STATUSES
                )
            ]
            try:
                subset_with_deps = infer_dependencies(parsed.tasks, project_root=project_root)
                all_with_cgs, conflict_groups = infer_conflict_groups(
                    subset_with_deps + other_prd_tasks,
                    project_root=project_root,
                )
            except BundlePlanningError as exc:
                raise WebError(
                    "path_identity_error",
                    _sanitize_message(
                        str(exc), repository, state_dir, fallback="Invalid task path."
                    ),
                ) from None
            cgs_by_id = {t.id: t for t in all_with_cgs}

            if (
                bundle_report is not None
                and bundle_report.limit_breaches
                and acknowledge_bundle_limits
            ):
                now = clock.now()
                backend.append(
                    EventDraft(
                        timestamp=now,
                        actor=actor,
                        action="bundle.plan_acknowledged",
                        target_kind="prd",
                        target_id=scope_prd_id,
                        payload_json={
                            "prd_id": scope_prd_id,
                            "breaches": list(bundle_report.limit_breaches),
                            "acknowledged_by": actor,
                            "created_at": now.isoformat(),
                        },
                    )
                )

            operations, prune_result = build_prune_event_drafts(
                classification,
                actor=actor,
                clock=clock,
                prune_force=prune_force,
            )
            if prd_revision_draft is not None:
                operations.insert(0, prd_revision_draft)

            def _with_prd_id(payload: dict[str, Any], model_prd_id: str) -> dict[str, Any]:
                payload["prd_id"] = model_prd_id
                return payload

            for feature in parsed.features:
                operations.append(
                    EventDraft(
                        timestamp=clock.now(),
                        actor=actor,
                        action="feature.created",
                        target_kind="feature",
                        target_id=feature.id,
                        payload_json=_with_prd_id(feature.model_dump(mode="json"), feature.prd_id),
                    )
                )

            promoted_to_drafted: list[str] = []
            for base_task in subset_with_deps:
                inferred_task = preserve_unchanged_scores(
                    backend.get_task(base_task.id),
                    cgs_by_id[base_task.id],
                )
                current = backend.get_task(inferred_task.id)
                operations.append(
                    EventDraft(
                        timestamp=clock.now(),
                        actor=actor,
                        action="task.created",
                        target_kind="task",
                        target_id=inferred_task.id,
                        payload_json=_with_prd_id(
                            inferred_task.model_dump(mode="json", exclude={"revision"}),
                            inferred_task.prd_id,
                        ),
                    )
                )
                if current is None or current.status.value == "proposed":
                    operations.append(
                        EventDraft(
                            timestamp=clock.now(),
                            actor=actor,
                            action="task.status_changed",
                            target_kind="task",
                            target_id=inferred_task.id,
                            payload_json={
                                "task_id": inferred_task.id,
                                "from": "proposed",
                                "to": "drafted",
                                "reason": "plan: initial draft after inference",
                            },
                        )
                    )
                    promoted_to_drafted.append(inferred_task.id)

            for base_task in other_prd_tasks:
                inferred_task = cgs_by_id[base_task.id]
                if inferred_task.conflict_groups == base_task.conflict_groups:
                    continue
                operations.append(
                    EventDraft(
                        timestamp=clock.now(),
                        actor=actor,
                        action="task.created",
                        target_kind="task",
                        target_id=inferred_task.id,
                        payload_json=_with_prd_id(
                            inferred_task.model_dump(mode="json", exclude={"revision"}),
                            inferred_task.prd_id,
                        ),
                    )
                )

            inference_result = InferenceResult(
                tasks=[cgs_by_id[t.id] for t in subset_with_deps],
                conflict_groups=conflict_groups,
            )
            for cg in inference_result.conflict_groups:
                operations.append(
                    EventDraft(
                        timestamp=clock.now(),
                        actor=actor,
                        action="conflict_group.upserted",
                        target_kind="conflict_group",
                        target_id=cg.id,
                        payload_json=cg.model_dump(mode="json"),
                    )
                )

            try:
                emit_planning_batch(
                    backend,
                    operations,
                    actor=actor,
                    clock=clock,
                    prd_id=scope_prd_id,
                    expected_prd_revision=stored_prd.revision,
                    expected_prd_source_sha256=stored_prd.source_sha256,
                )
            except EventRejected as exc:
                refusal = planning_refusal_text(exc)
                raise WebError(
                    "plan_refused",
                    _sanitize_message(
                        refusal, repository, state_dir, fallback="Planning batch refused."
                    ),
                ) from None
    finally:
        backend.close()

    warnings = _collect_plan_warnings(parsed)
    return {
        "ok": True,
        "prd_id": scope_prd_id,
        "features": len(parsed.features),
        "tasks": len(parsed.tasks),
        "promoted_to_drafted": promoted_to_drafted,
        "conflict_groups": len(inference_result.conflict_groups),
        "pruned_task_ids": list(prune_result.pruned_task_ids),
        "pruned_feature_ids": list(prune_result.pruned_feature_ids),
        "warnings": warnings,
        "warning_count": len(warnings),
        "llm_generated": llm_generated_count,
        "llm_provider_used": provider_used,
        "bundle_plan": bundle_report.to_dict() if bundle_report is not None else None,
    }


def _review_tasks_digest(tasks: list[Task]) -> str:
    rows = sorted(
        (
            t.id,
            t.status.value,
            t.revision,
            t.updated_at.isoformat(),
            list(t.acceptance_criteria),
            list(t.verification.commands),
        )
        for t in tasks
    )
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode("utf-8")).hexdigest()


def _resolve_review_task_selection(
    backend: SqliteBackend,
    *,
    scoped_prd_id: str | None,
    requested_task_ids: list[str] | None,
) -> list[Task]:
    if requested_task_ids is None:
        return backend.list_tasks(prd_id=scoped_prd_id)
    selected: list[Task] = []
    seen: set[str] = set()
    for raw_id in requested_task_ids:
        task = _lookup_scoped_task(backend, scoped_prd_id=scoped_prd_id, task_id=raw_id)
        if task.id not in seen:
            seen.add(task.id)
            selected.append(task)
    return selected


def preview_review_tasks_action(
    repository: Repository,
    actor: str,
    request: dict[str, Any],
) -> dict[str, Any]:
    _ = actor
    from anvil.state.transitions import (
        TransitionError,
        task_drafted_to_reviewed,
        task_reviewed_to_ready,
    )

    prd_id = request.get("prd_id")
    all_prds = bool(request.get("all_prds", False))
    requested_task_ids = request.get("task_ids")
    state_dir = resolve_enrolled_state_dir(Path(repository.root))

    with _read_backend(repository) as (backend, _, __):
        scoped_prd_id = _resolve_scope_prd(
            backend,
            prd_id=prd_id,
            all_prds=all_prds,
            repository=repository,
            state_dir=state_dir,
        )
        scoped_tasks = _resolve_review_task_selection(
            backend,
            scoped_prd_id=scoped_prd_id,
            requested_task_ids=requested_task_ids,
        )
        now = SystemClock().now()
        to_reviewed = 0
        to_ready = 0
        blocked_count = 0
        for task in scoped_tasks:
            if task.status == TaskStatus.drafted:
                try:
                    reviewed_copy = task_drafted_to_reviewed(task, now)
                    to_reviewed += 1
                    task_reviewed_to_ready(reviewed_copy, now)
                    to_ready += 1
                except TransitionError:
                    blocked_count += 1
            elif task.status == TaskStatus.reviewed:
                try:
                    task_reviewed_to_ready(task, now)
                    to_ready += 1
                except TransitionError:
                    blocked_count += 1

        digest = _review_tasks_digest(scoped_tasks)

    scope_label = "All PRDs" if all_prds else f"PRD {scoped_prd_id}"
    details = [
        f"Scope: {scope_label}",
        f"Drafted -> reviewed candidates: {to_reviewed}",
        f"Reviewed -> ready candidates: {to_ready}",
        f"Blocked by readiness gates: {blocked_count}",
    ]
    return {
        "title": "Promote drafted tasks to ready",
        "details": [item[:8192] for item in details],
        "requires_reason": False,
        "resolutions": [],
        "requires_confirmation": True,
        "binding": {
            "kind": "review_tasks",
            "prd_id": scoped_prd_id,
            "all_prds": all_prds,
            "task_ids": [t.id for t in scoped_tasks] if requested_task_ids is not None else None,
            "state_digest": digest,
        },
    }


def execute_review_tasks_action(
    repository: Repository,
    actor: str,
    request: dict[str, Any],
) -> dict[str, Any]:
    from anvil.cli.plan import confirm_task_risk_scores
    from anvil.state.transitions import (
        TransitionError,
        task_drafted_to_reviewed,
        task_reviewed_to_ready,
    )

    binding = request["binding"]
    scoped_prd_id: str | None = binding.get("prd_id")
    all_prds = bool(binding.get("all_prds", False))
    requested_task_ids: list[str] | None = binding.get("task_ids")
    expected_digest = str(binding["state_digest"])
    state_dir = resolve_enrolled_state_dir(Path(repository.root))

    backend = _open_backend(state_dir, project_root=Path(repository.root))
    try:
        with backend.claim_operation_lock():
            project = backend.get_project()
            if project is None or project.id != repository.project_id:
                raise WebError("project_identity_changed", "Repository identity changed.")
            if (
                not all_prds
                and scoped_prd_id is not None
                and backend.get_prd(scoped_prd_id) is None
            ):
                raise WebError("prd_not_found", "Selected PRD was not found in state.")
            scoped_tasks = _resolve_review_task_selection(
                backend,
                scoped_prd_id=scoped_prd_id,
                requested_task_ids=requested_task_ids,
            )
            if _review_tasks_digest(scoped_tasks) != expected_digest:
                raise WebError(
                    "stale_preview", "Tasks changed since preview. Refresh and preview again."
                )

            clock = SystemClock()
            scoped_prds = (
                backend.list_prds()
                if all_prds
                else ([backend.get_prd(scoped_prd_id)] if scoped_prd_id is not None else [])
            )
            prd_status_hint = (
                "draft"
                if any(item is not None and item.status == PRDStatus.draft for item in scoped_prds)
                else None
            )

            drafted_tasks = [t for t in scoped_tasks if t.status == TaskStatus.drafted]
            reviewed_ids = {t.id for t in scoped_tasks if t.status == TaskStatus.reviewed}

            promoted_to_reviewed: list[str] = []
            promoted_to_ready: list[str] = []
            blocked: list[dict[str, str]] = []

            for task in drafted_tasks:
                now = clock.now()
                try:
                    task_drafted_to_reviewed(task, now)
                except TransitionError as exc:
                    blocked.append({"task_id": task.id, "reason": exc.message})
                    continue
                backend.append(
                    EventDraft(
                        timestamp=now,
                        actor=actor,
                        action="task.status_changed",
                        target_kind="task",
                        target_id=task.id,
                        payload_json={
                            "task_id": task.id,
                            "from": "drafted",
                            "to": "reviewed",
                            "reason": "review tasks: gate passed",
                        },
                    )
                )
                promoted_to_reviewed.append(task.id)

            refreshed = _resolve_review_task_selection(
                backend,
                scoped_prd_id=scoped_prd_id,
                requested_task_ids=requested_task_ids,
            )
            target_reviewed = set(promoted_to_reviewed) | reviewed_ids
            for task in refreshed:
                if task.status != TaskStatus.reviewed or task.id not in target_reviewed:
                    continue
                now = clock.now()
                try:
                    task_reviewed_to_ready(task, now)
                except TransitionError as exc:
                    blocked.append({"task_id": task.id, "reason": exc.message})
                    continue
                backend.append(
                    EventDraft(
                        timestamp=now,
                        actor=actor,
                        action="task.status_changed",
                        target_kind="task",
                        target_id=task.id,
                        payload_json={
                            "task_id": task.id,
                            "from": "reviewed",
                            "to": "ready",
                            "reason": "review tasks: promoted to ready",
                        },
                    )
                )
                confirm_task_risk_scores(backend, task, now, actor)
                promoted_to_ready.append(task.id)
    finally:
        backend.close()

    return {
        "ok": True,
        "prd_id": scoped_prd_id,
        "all_prds": all_prds,
        "promoted_to_reviewed": promoted_to_reviewed,
        "promoted_to_ready": promoted_to_ready,
        "blocked": blocked,
        "prd_status_hint": prd_status_hint,
    }


def _validate_bundle_create_inputs(
    backend: SqliteBackend,
    *,
    bundle_id: str,
    prd_id: str,
    task_ids: list[str],
    coordinator: str,
) -> tuple[str, str, list[str]]:
    from anvil.actors import ActorIdentityError, canonicalize_new_actor

    resolved_prd_id = canonical_prd_id(prd_id)
    if backend.get_prd(resolved_prd_id) is None:
        raise WebError("prd_not_found", f"PRD '{resolved_prd_id}' was not found in state.")
    if backend.get_bundle(bundle_id) is not None:
        raise WebError("bundle_exists", f"Bundle '{bundle_id}' already exists.")

    try:
        canonical_coord = canonicalize_new_actor(coordinator)
    except ActorIdentityError as exc:
        raise WebError("invalid_actor", str(exc)) from None

    existing = {claim.claimed_by for claim in backend.list_claims()}
    existing.update(b.coordinator for b in backend.list_bundles())
    for persisted in existing:
        if unicodedata.normalize("NFC", persisted) == canonical_coord and not (
            persisted == canonical_coord and coordinator == canonical_coord
        ):
            raise WebError(
                "invalid_actor",
                "Coordinator identity collides with an existing owner after NFC normalization.",
            )

    qualified_ids: list[str] = []
    seen: set[str] = set()
    active_bundles = backend.list_bundles()
    active_bundle_members: dict[str, str] = {}
    for b in active_bundles:
        if b.status.value not in {"merged", "completed", "superseded", "withdrawn"}:
            for tid in b.task_ids:
                active_bundle_members[tid] = b.id
    active_claims = {c.task_id: c for c in backend.list_active_claims()}

    for raw_tid in task_ids:
        q_tid = (
            f"{resolved_prd_id}:{raw_tid}"
            if resolved_prd_id != "default" and ":" not in raw_tid
            else raw_tid
        )
        if q_tid in seen:
            raise WebError("invalid_request", f"Duplicate member task '{q_tid}'.")
        seen.add(q_tid)
        task = backend.get_task(q_tid)
        if task is None:
            raise WebError("task_not_found", f"Member task '{q_tid}' not found.")
        if task.prd_id != resolved_prd_id:
            raise WebError(
                "invalid_request",
                f"Member task '{q_tid}' belongs to PRD '{task.prd_id}', not '{resolved_prd_id}'.",
            )
        if task.status == TaskStatus.closed:
            raise WebError("bundle_refused", f"Closed task '{q_tid}' cannot enter a bundle.")
        if q_tid in active_bundle_members:
            raise WebError(
                "bundle_refused",
                f"Task '{q_tid}' already belongs to active bundle "
                f"'{active_bundle_members[q_tid]}'.",
            )
        if q_tid in active_claims and (
            active_claims[q_tid].claimed_by != canonical_coord
            or active_claims[q_tid].bundle_claim_id is not None
        ):
            raise WebError(
                "bundle_refused",
                f"Task '{q_tid}' has an incompatible active claim.",
            )
        qualified_ids.append(q_tid)
    return resolved_prd_id, canonical_coord, qualified_ids


def preview_bundle_create_action(
    repository: Repository,
    actor: str,
    request: dict[str, Any],
) -> dict[str, Any]:
    bundle_id = str(request["bundle_id"])
    prd_id = str(request.get("prd_id") or "default")
    task_ids = [str(item) for item in request["task_ids"]]
    raw_coordinator = request.get("coordinator") or actor
    max_tasks = int(request.get("max_tasks", 12))
    max_serial_stages = int(request.get("max_serial_stages", 6))
    max_reviews = int(request.get("max_reviews", 3))
    max_rereviews = int(request.get("max_rereviews", 1))
    required_angles = [str(item) for item in (request.get("required_angles") or [])]

    with _read_backend(repository) as (backend, _, __):
        resolved_prd_id, canonical_coord, qualified_ids = _validate_bundle_create_inputs(
            backend,
            bundle_id=bundle_id,
            prd_id=prd_id,
            task_ids=task_ids,
            coordinator=str(raw_coordinator),
        )

    details = [
        f"Bundle: {bundle_id}",
        f"Campaign: {resolved_prd_id}",
        f"Coordinator: {canonical_coord}",
        f"Members ({len(qualified_ids)}): {', '.join(qualified_ids[:10])}",
        f"Budget: max_tasks={max_tasks}, max_serial_stages={max_serial_stages}",
    ]
    return {
        "title": f"Create execution bundle {bundle_id}",
        "details": [item[:8192] for item in details],
        "requires_reason": False,
        "resolutions": [],
        "requires_confirmation": True,
        "binding": {
            "kind": "bundle_create",
            "bundle_id": bundle_id,
            "prd_id": resolved_prd_id,
            "task_ids": qualified_ids,
            "coordinator": str(raw_coordinator),
            "max_tasks": max_tasks,
            "max_serial_stages": max_serial_stages,
            "max_reviews": max_reviews,
            "max_rereviews": max_rereviews,
            "required_angles": required_angles,
        },
    }


def execute_bundle_create_action(
    repository: Repository,
    actor: str,
    request: dict[str, Any],
) -> dict[str, Any]:
    from anvil.bundles.catalog import BundleCatalog, BundleCatalogError
    from anvil.bundles.execution import build_bundle_execution_plan
    from anvil.state.models import BundleReviewPolicy, BundleThroughputBudget

    binding = request["binding"]
    bundle_id = str(binding["bundle_id"])
    prd_id = str(binding["prd_id"])
    task_ids = [str(item) for item in binding["task_ids"]]
    coordinator = str(binding["coordinator"])
    state_dir = resolve_enrolled_state_dir(Path(repository.root))

    backend = _open_backend(state_dir, project_root=Path(repository.root))
    try:
        with backend.claim_operation_lock():
            project = backend.get_project()
            if project is None or project.id != repository.project_id:
                raise WebError("project_identity_changed", "Repository identity changed.")
            _reap_stale_claims(backend)
            try:
                bundle = BundleCatalog(backend, SystemClock(), actor=actor).create(
                    bundle_id,
                    prd_id=prd_id,
                    task_ids=task_ids,
                    coordinator=coordinator,
                    review_policy=BundleReviewPolicy(
                        max_reviews=int(binding["max_reviews"]),
                        max_rereviews=int(binding["max_rereviews"]),
                        required_angles=list(binding["required_angles"]),
                    ),
                    throughput_budget=BundleThroughputBudget(
                        max_tasks=int(binding["max_tasks"]),
                        max_serial_stages=int(binding["max_serial_stages"]),
                    ),
                )
            except (BundleCatalogError, ValueError) as exc:
                raise WebError(
                    "bundle_refused",
                    _sanitize_message(
                        str(exc), repository, state_dir, fallback="Bundle creation refused."
                    ),
                ) from None
            execution_plan = build_bundle_execution_plan(backend, bundle.id)
    finally:
        backend.close()

    return {
        "ok": True,
        "bundle": bundle.model_dump(mode="json"),
        "execution_plan": execution_plan,
    }


def preview_bundle_checkpoint_action(
    repository: Repository,
    actor: str,
    request: dict[str, Any],
) -> dict[str, Any]:
    bundle_id = str(request["bundle_id"])
    commit_sha = request.get("commit_sha")
    pr_url = request.get("pr_url")

    with _read_backend(repository) as (backend, _, __):
        bundle = backend.get_bundle(bundle_id)
        if bundle is None:
            raise WebError("bundle_not_found", f"Bundle '{bundle_id}' was not found.")
        if actor != bundle.coordinator:
            raise WebError("claim_not_owned", "Only the bundle coordinator may checkpoint.")

    details = [
        f"Bundle: {bundle.id} ({bundle.status.value})",
        f"Coordinator: {actor}",
    ]
    if commit_sha:
        details.append(f"Commit SHA: {commit_sha}")
    if pr_url:
        details.append(f"PR URL: {pr_url}")

    return {
        "title": f"Checkpoint bundle {bundle.id}",
        "details": [item[:8192] for item in details],
        "requires_reason": False,
        "resolutions": [],
        "requires_confirmation": True,
        "binding": {
            "kind": "bundle_checkpoint",
            "bundle_id": bundle.id,
            "creation_event_id": bundle.creation_event_id,
            "commit_sha": commit_sha,
            "pr_url": pr_url,
        },
    }


def execute_bundle_checkpoint_action(
    repository: Repository,
    actor: str,
    request: dict[str, Any],
) -> dict[str, Any]:
    from anvil.bundles.delivery import BundleDeliveryError, BundleDeliveryManager

    binding = request["binding"]
    bundle_id = str(binding["bundle_id"])
    expected_creation_event_id = str(binding["creation_event_id"])
    commit_sha = binding.get("commit_sha")
    pr_url = binding.get("pr_url")
    state_dir = resolve_enrolled_state_dir(Path(repository.root))

    backend = _open_backend(state_dir, project_root=Path(repository.root))
    try:
        with backend.claim_operation_lock():
            project = backend.get_project()
            if project is None or project.id != repository.project_id:
                raise WebError("project_identity_changed", "Repository identity changed.")
            bundle = backend.get_bundle(bundle_id)
            if bundle is None:
                raise WebError("bundle_not_found", f"Bundle '{bundle_id}' was not found.")
            if bundle.creation_event_id != expected_creation_event_id:
                raise WebError("stale_preview", "Bundle changed since preview.")
            try:
                checkpoint = BundleDeliveryManager(backend, SystemClock(), actor=actor).checkpoint(
                    bundle_id,
                    commit_sha=commit_sha,
                    pr_url=pr_url,
                )
            except (BundleDeliveryError, ValueError) as exc:
                msg = str(exc)
                code = "claim_not_owned" if "coordinator" in msg.lower() else "bundle_refused"
                raise WebError(
                    code,
                    _sanitize_message(
                        msg, repository, state_dir, fallback="Bundle checkpoint refused."
                    ),
                ) from None
            updated = backend.get_bundle(bundle_id)
            assert updated is not None
    finally:
        backend.close()

    return {
        "ok": True,
        "bundle_id": bundle_id,
        "commit_sha": checkpoint.commit_sha,
        "pr_url": checkpoint.pr_url,
        "recorded_at": checkpoint.recorded_at.isoformat(),
        "recorded_by": checkpoint.recorded_by,
        "status": updated.status.value,
    }


_MAX_EVENT_RECOVERY_BYTES = 16 * 1024 * 1024


def _event_appended_after(
    events_path: Path,
    *,
    previous_size: int,
    draft: EventDraft,
) -> bool:
    """Return True iff one exact complete matching EventDraft line landed after previous_size."""
    try:
        with events_path.open("rb") as stream:
            stream.seek(previous_size)
            appended = stream.read(_MAX_EVENT_RECOVERY_BYTES + 1)
    except OSError:
        return False
    if (
        not appended
        or len(appended) > _MAX_EVENT_RECOVERY_BYTES
        or not appended.endswith(b"\n")
        or appended.count(b"\n") != 1
    ):
        return False
    try:
        record = json.loads(appended.decode("utf-8", errors="strict"))
    except (UnicodeError, json.JSONDecodeError):
        return False
    return (
        isinstance(record, dict)
        and record.get("action") == draft.action
        and record.get("target_kind") == draft.target_kind
        and record.get("target_id") == draft.target_id
        and record.get("actor") == draft.actor
        and record.get("payload_json") == draft.payload_json
    )


def main() -> None:
    operation = ""
    try:
        operation, encoded = sys.argv[1:]
        if encoded == "--stdin":
            stdin_buffer = getattr(sys.stdin, "buffer", None)
            if stdin_buffer is not None:
                raw_bytes = stdin_buffer.read(1_048_577)
                if len(raw_bytes) > 1_048_576:
                    raise WebError(
                        "invalid_request", "Worker payload exceeds its bounded stdin limit."
                    )
                raw_payload = raw_bytes.decode("utf-8", errors="strict")
            else:
                raw_payload = sys.stdin.read(1_048_577)
                if len(raw_payload.encode("utf-8")) > 1_048_576:
                    raise WebError(
                        "invalid_request", "Worker payload exceeds its bounded stdin limit."
                    )
        else:
            raw_payload = encoded
        request = json.loads(raw_payload)
        repository = Repository.model_validate(request["repository"])
        actor = request["actor"]
        if not isinstance(actor, str) or not actor.strip() or len(actor) > 256:
            raise WebError("invalid_actor", "A configured operator identity is required.")
        if operation == "snapshot":
            result = inspect_repository(repository, actor)
        elif operation == "preview":
            result = preview_action(repository, actor, request["request"])
        elif operation == "bundles":
            result = inspect_bundles(repository, actor, request.get("request"))
        elif operation == "bundle_preview":
            result = preview_bundle_claim(repository, actor, request["request"])
        elif operation == "execute":
            result = execute_action(repository, actor, request["request"])
        elif operation == "task_revise":
            result = revise_task_action(repository, actor, request["request"])
        elif operation == "prd_revise":
            result = revise_prd_action(repository, actor, request["request"])
        elif operation == "task_lock_preview":
            result = preview_task_lock_action(repository, actor, request["request"])
        elif operation == "task_lock_execute":
            result = execute_task_lock_action(repository, actor, request["request"])
        elif operation == "claim_renew_preview":
            result = preview_claim_renew(repository, actor, request["request"])
        elif operation == "claim_renew_execute":
            result = execute_claim_renew(repository, actor, request["request"])
        elif operation == "prd_action_preview":
            result = preview_prd_action(repository, actor, request["request"])
        elif operation == "prd_action_execute":
            result = execute_prd_action(repository, actor, request["request"])
        elif operation == "prd_create_preview":
            result = preview_prd_create(repository, actor, request["request"])
        elif operation == "prd_create_execute":
            result = execute_prd_create(repository, actor, request["request"])
        elif operation == "score_preview":
            result = preview_score_action(repository, actor, request["request"])
        elif operation == "score_execute":
            result = execute_score_action(repository, actor, request["request"])
        elif operation == "plan_preview":
            result = preview_plan_action(repository, actor, request["request"])
        elif operation == "plan_execute":
            result = execute_plan_action(repository, actor, request["request"])
        elif operation == "review_tasks_preview":
            result = preview_review_tasks_action(repository, actor, request["request"])
        elif operation == "review_tasks_execute":
            result = execute_review_tasks_action(repository, actor, request["request"])
        elif operation == "bundle_create_preview":
            result = preview_bundle_create_action(repository, actor, request["request"])
        elif operation == "bundle_create_execute":
            result = execute_bundle_create_action(repository, actor, request["request"])
        elif operation == "bundle_checkpoint_preview":
            result = preview_bundle_checkpoint_action(repository, actor, request["request"])
        elif operation == "bundle_checkpoint_execute":
            result = execute_bundle_checkpoint_action(repository, actor, request["request"])
        elif operation.startswith("execution_") or operation in {
            "metadata_preview", "metadata_confirm",
        }:
            result = execution_action(repository, actor, operation, request.get("request"))
        else:
            raise WebError("invalid_action", "Unknown action operation.")
        print(json.dumps({"ok": True, "data": result}))
    except (WebError, EventRejected) as error:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": {
                        "code": getattr(error, "code", "transition_refused"),
                        "message": str(error)[:8192],
                    },
                }
            )
        )
    except (SchemaProbeFailed, StateLocked):
        code = "outcome_unknown" if operation in _DISPATCH_OPERATIONS else "busy"
        message = (
            "The result could not be confirmed. Refresh and inspect "
            "the task before trying another change."
            if operation in _DISPATCH_OPERATIONS
            else "Repository state is temporarily busy; retry shortly."
        )
        print(json.dumps({"ok": False, "error": {"code": code, "message": message}}))
    except Exception:
        # Don't leak local paths/configuration/tracebacks into the browser.
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": {
                        "code": (
                            "outcome_unknown"
                            if operation in _DISPATCH_OPERATIONS else "action_failed"
                        ),
                        "message": "The result could not be confirmed. Refresh and inspect "
                        "the task before trying another change.",
                    },
                }
            )
        )


if __name__ == "__main__":
    main()
