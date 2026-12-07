"""Installed, isolated worker for human web actions; never execute reader argv as a writer."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from typing import Any

from anvil.cli._helpers import (
    _DEFAULT_PRD_IDS,
    PrdSourceIngestError,
    _lease_manager_kwargs,
    _load_config_optional,
    _open_backend,
    _reap_stale_claims,
    _resolve_state_dir,
    ingest_prd_source_for_id,
    replace_prd_source_for_id,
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
from anvil.state.backend import EventRejected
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
    state_dir = _resolve_state_dir(Path(repository.root))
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
        state_dir = _resolve_state_dir(Path(repository.root))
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
    state_dir = _resolve_state_dir(Path(repository.root))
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
    state_dir = _resolve_state_dir(Path(repository.root))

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
    state_dir = _resolve_state_dir(Path(repository.root))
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

    state_dir = _resolve_state_dir(Path(repository.root))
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
    state_dir = _resolve_state_dir(Path(repository.root))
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
    state_dir = _resolve_state_dir(Path(repository.root))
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

    state_dir = _resolve_state_dir(Path(repository.root))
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
    state_dir = _resolve_state_dir(Path(repository.root))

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
    state_dir = _resolve_state_dir(Path(repository.root))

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
    state_dir = _resolve_state_dir(Path(repository.root))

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
