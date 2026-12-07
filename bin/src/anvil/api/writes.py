"""HTTP POST routing, validation, and preview-confirm guards for Anvil API v2."""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from anvil.web import (
    MAX_OUTPUT_BYTES,
    PREVIEW_LIFETIME_SECONDS,
    ActionConfirmation,
    ExecutionConfirmation,
    ExecutionPreviewRequest,
    MetadataPreviewRequest,
    Repository,
    WebError,
    _native_writer,
    load_config,
)

from .models import ApiV2Error
from .reads import (
    _sanitize_error_message,
    build_prd_document,
    build_task_inspection,
    validate_identifier,
)
from .server import _send_json, _send_v2_error

MAX_REVISION_BYTES = 524_288

_TASK_REVISE_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/tasks/([^/]+)/([^/]+)/revise$"
)
_PRD_REVISE_RE = re.compile(r"^/api/v2/repositories/([0-9a-f]{24})/prds/([^/]+)/revise$")
_TASK_ACTION_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/tasks/([^/]+)/([^/]+)/(preview|confirm)$"
)
_PRD_ACTION_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/prds/([^/]+)/actions/(preview|confirm)$"
)
_BUNDLE_CLAIM_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/bundles/([^/]+)/claim/(preview|confirm)$"
)
_EXECUTION_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/execution/(preview|confirm)$"
)
_EXECUTION_META_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/execution/metadata/(preview|confirm)$"
)

_SAFE_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")

_NOT_FOUND_CODES = frozenset(
    {
        "repository_not_found",
        "task_not_found",
        "prd_not_found",
        "bundle_not_found",
        "decision_not_found",
        "not_found",
    }
)
_BAD_REQUEST_CODES = frozenset(
    {
        "invalid_request",
        "invalid_identifier",
        "parse_error",
        "reason_required",
        "invalid_action",
    }
)


class TaskReviseRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_revision: int = Field(ge=1)
    expected_status: str = Field(min_length=1, max_length=64)
    expected_updated_at: str = Field(min_length=1, max_length=128)
    title: str | None = Field(default=None, min_length=1, max_length=512)
    description: str | None = Field(default=None, max_length=65_536)
    priority: Literal["critical", "high", "medium", "low"] | None = None
    acceptance_criteria: list[str] | None = Field(default=None, max_length=256)
    verification_commands: list[str] | None = Field(default=None, max_length=256)
    likely_files: list[str] | None = Field(default=None, max_length=512)
    note: str | None = Field(default=None, max_length=4096)

    @model_validator(mode="after")
    def require_at_least_one_field(self) -> TaskReviseRequestV2:
        editable = (
            self.title,
            self.description,
            self.priority,
            self.acceptance_criteria,
            self.verification_commands,
            self.likely_files,
            self.note,
        )
        if all(value is None for value in editable):
            raise ValueError("Task revision must include at least one updated field or note")
        return self


class PrdReviseRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_revision: int = Field(ge=1)
    expected_source_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    markdown: str = Field(min_length=1, max_length=MAX_REVISION_BYTES)

    @field_validator("markdown")
    @classmethod
    def reject_nul_bytes(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("PRD markdown cannot contain NUL bytes")
        return value


class TaskActionPreviewRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal[
        "ready",
        "backlog",
        "start",
        "block",
        "resume",
        "approve",
        "reject",
        "close",
        "claim",
        "release",
    ]
    task_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    snapshot_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class PrdActionPreviewRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal["review", "approve", "resolve_decision"]
    expected_revision: int = Field(ge=1)
    expected_status: Literal["draft", "reviewed", "approved"] | None = None
    decision_id: str | None = Field(default=None, min_length=1, max_length=128)
    resolution: str | None = Field(default=None, min_length=1, max_length=8192)
    notes: str | None = Field(default=None, max_length=4096)

    @model_validator(mode="after")
    def validate_action_fields(self) -> PrdActionPreviewRequestV2:
        if self.action == "resolve_decision":
            if not self.decision_id:
                raise ValueError("decision_id is required when resolving a PRD decision")
            if self.notes is not None:
                raise ValueError("notes cannot be supplied when resolving a PRD decision")
        else:
            if self.decision_id is not None or self.resolution is not None:
                raise ValueError("decision_id and resolution apply only to resolve_decision")
        return self


class PrdActionConfirmRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    preview_id: str = Field(min_length=32, max_length=128)
    confirmed: Literal[True]
    notes: str | None = Field(default=None, max_length=4096)
    resolution: str | None = Field(default=None, min_length=1, max_length=8192)

    @field_validator("confirmed", mode="before")
    @classmethod
    def require_confirmed_true(cls, value: Any) -> Any:
        if value is not True:
            raise ValueError("Explicit confirmation is required")
        return value


class BundleClaimPreviewRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    bundle_id: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$",
        max_length=128,
    )


class BundleClaimConfirmRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    preview_id: str = Field(min_length=32, max_length=128)
    confirmed: Literal[True]

    @field_validator("confirmed", mode="before")
    @classmethod
    def require_confirmed_true(cls, value: Any) -> Any:
        if value is not True:
            raise ValueError("Explicit confirmation is required")
        return value


def _status_for_web_error(code: str) -> int:
    if code == "busy":
        return 503
    if code == "read_only_repository":
        return 403
    if code in _NOT_FOUND_CODES:
        return 404
    if code in _BAD_REQUEST_CODES:
        return 400
    return 409


def _validate_prd_task(prd_id: str, task_id: str) -> tuple[str, str, str]:
    prd_id = validate_identifier(unquote(prd_id), field="prd_id")
    if ":" in prd_id:
        raise ApiV2Error("invalid_identifier", "Invalid prd_id identifier.", status_code=400)
    task_id = validate_identifier(unquote(task_id), field="task_id")
    if ":" in task_id:
        raise ApiV2Error("invalid_identifier", "Invalid task_id identifier.", status_code=400)
    stored_id = task_id if prd_id == "default" else f"{prd_id}:{task_id}"
    return prd_id, task_id, stored_id


def _validate_bundle_id(bundle_id: str) -> str:
    decoded = unquote(bundle_id)
    if (
        not decoded
        or len(decoded) > 128
        or _SAFE_BUNDLE_ID_RE.fullmatch(decoded) is None
        or ".." in decoded
    ):
        raise ApiV2Error("invalid_identifier", "Invalid bundle_id identifier.", status_code=400)
    return decoded


def _store_preview(
    *,
    previews: dict[str, tuple[float, Repository, dict[str, Any]]],
    preview_lock: threading.Lock,
    repository: Repository,
    binding: dict[str, Any],
) -> str:
    preview_id = secrets.token_urlsafe(32)
    with preview_lock:
        now = time.monotonic()
        for key, (expires, _, __) in list(previews.items()):
            if expires <= now:
                del previews[key]
        if len(previews) >= 128:
            raise WebError("busy", "Too many pending previews. Try again shortly.")
        previews[preview_id] = (now + PREVIEW_LIFETIME_SECONDS, repository, binding)
    return preview_id


def _pop_preview(
    *,
    previews: dict[str, tuple[float, Repository, dict[str, Any]]],
    preview_lock: threading.Lock,
    preview_id: str,
    repository: Repository,
    expected_kinds: set[str],
    mark_attempted: bool = False,
) -> dict[str, Any]:
    with preview_lock:
        pending = previews.pop(preview_id, None)
        if pending is None or pending[0] <= time.monotonic():
            raise WebError(
                "preview_expired",
                "This preview expired or was already used. Preview the action again.",
            )
        if pending[1] != repository:
            raise WebError(
                "repository_changed",
                "Repository configuration changed. Preview the action again.",
            )
        binding = pending[2]
        if binding.get("kind") not in expected_kinds:
            raise WebError("preview_kind_mismatch", "Preview does not match this action.")
        if mark_attempted:
            binding["confirmation_attempted"] = True
        return binding


def dispatch_api_v2_post(
    *,
    handler: BaseHTTPRequestHandler,
    request_path: str,
    query: str,
    raw_body: bytes,
    config_path: Path,
    actor: str,
    action_worker: Callable[[Repository, str, str, Any], dict[str, Any]],
    previews: dict[str, tuple[float, Repository, dict[str, Any]]],
    preview_lock: threading.Lock,
    retain_inspection: Callable[[Repository, dict[str, Any]], str],
    inspection_binding: Callable[[Repository, str], dict[str, Any]],
) -> None:
    """Handle one authenticated, CSRF-verified POST request targeting /api/v2/..."""
    forbidden_paths: tuple[str, ...] = ()
    try:
        if query:
            raise ApiV2Error(
                "invalid_request",
                "API v2 mutation endpoints do not accept query parameters.",
                status_code=400,
            )

        def lookup_writable_repo(repository_id: str) -> Repository:
            nonlocal forbidden_paths
            repo = next(
                (
                    item
                    for item in load_config(config_path).repositories
                    if item.id == repository_id
                ),
                None,
            )
            if repo is None:
                raise ApiV2Error(
                    "repository_not_found",
                    "Repository is not enrolled.",
                    status_code=404,
                )
            forbidden_paths = (repo.root,)
            if not _native_writer(repo):
                raise WebError(
                    "read_only_repository",
                    "A separate reader cannot be used to change this repository.",
                )
            return repo

        status_code = 200
        response_bytes: bytes

        if (match := _TASK_REVISE_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            prd_id, task_id, _ = _validate_prd_task(match[2], match[3])
            req = TaskReviseRequestV2.model_validate_json(raw_body)
            action_worker(
                repository,
                actor,
                "task_revise",
                {"prd_id": prd_id, "task_id": task_id, **req.model_dump(exclude_none=True)},
            )
            try:
                response_bytes = (
                    build_task_inspection(
                        repository, prd_id, task_id, allow_writes=True, actor=actor
                    )
                    .model_dump_json()
                    .encode("utf-8")
                )
            except (ApiV2Error, WebError) as exc:
                raise WebError(
                    "outcome_unknown",
                    "Revision was dispatched, but the updated view could not be confirmed. "
                    "Refresh before retrying.",
                ) from exc
        elif (match := _PRD_REVISE_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            prd_id = validate_identifier(unquote(match[2]), field="prd_id")
            if ":" in prd_id:
                raise ApiV2Error(
                    "invalid_identifier", "Invalid prd_id identifier.", status_code=400
                )
            prd_req = PrdReviseRequestV2.model_validate_json(raw_body)
            action_worker(
                repository,
                actor,
                "prd_revise",
                {"prd_id": prd_id, **prd_req.model_dump(exclude_none=True)},
            )
            try:
                response_bytes = (
                    build_prd_document(repository, prd_id).model_dump_json().encode("utf-8")
                )
            except (ApiV2Error, WebError) as exc:
                raise WebError(
                    "outcome_unknown",
                    "PRD revision was dispatched, but the updated document could not be confirmed. "
                    "Refresh before retrying.",
                ) from exc
        elif (match := _TASK_ACTION_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            prd_id, task_id, stored_id = _validate_prd_task(match[2], match[3])
            phase = match[4]
            if phase == "preview":
                task_prev = TaskActionPreviewRequestV2.model_validate_json(raw_body)
                if task_prev.action in {"claim", "release"}:
                    result = action_worker(
                        repository,
                        actor,
                        "task_lock_preview",
                        {
                            "prd_id": prd_id,
                            "task_id": task_id,
                            "action": task_prev.action,
                            "task_version": task_prev.task_version,
                        },
                    )
                else:
                    result = action_worker(
                        repository,
                        actor,
                        "preview",
                        {
                            "prd_id": prd_id,
                            "task_id": task_id,
                            "action": task_prev.action,
                            "task_version": task_prev.task_version,
                            "snapshot_digest": task_prev.snapshot_digest or ("0" * 64),
                        },
                    )
                binding = result.pop("binding")
                result["preview_id"] = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=repository,
                    binding=binding,
                )
                response_bytes = json.dumps(result).encode("utf-8")
            else:
                task_conf = ActionConfirmation.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=task_conf.preview_id,
                    repository=repository,
                    expected_kinds={"task_transition", "task_lock"},
                )
                if binding.get("prd_id") != prd_id or binding.get("task_id") != stored_id:
                    raise WebError(
                        "preview_kind_mismatch",
                        "Preview does not match this task.",
                    )
                if binding.get("kind") == "task_lock":
                    if task_conf.resolution is not None or task_conf.duplicate_of is not None:
                        raise WebError(
                            "invalid_request",
                            "Task locks do not accept closure resolution fields.",
                        )
                    if binding.get("action") == "claim" and task_conf.reason is not None:
                        raise WebError(
                            "invalid_request",
                            "Task claims do not accept a release reason.",
                        )
                    payload: dict[str, Any] = {"binding": binding}
                    if task_conf.reason is not None:
                        payload["reason"] = task_conf.reason
                    result = action_worker(repository, actor, "task_lock_execute", payload)
                else:
                    result = action_worker(
                        repository,
                        actor,
                        "execute",
                        {
                            **task_conf.model_dump(
                                exclude={"preview_id", "confirmed"}, exclude_none=True
                            ),
                            "binding": binding,
                        },
                    )
                response_bytes = json.dumps(result).encode("utf-8")
        elif (match := _PRD_ACTION_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            prd_id = validate_identifier(unquote(match[2]), field="prd_id")
            if ":" in prd_id:
                raise ApiV2Error(
                    "invalid_identifier", "Invalid prd_id identifier.", status_code=400
                )
            phase = match[3]
            if phase == "preview":
                prd_prev = PrdActionPreviewRequestV2.model_validate_json(raw_body)
                result = action_worker(
                    repository,
                    actor,
                    "prd_action_preview",
                    {"prd_id": prd_id, **prd_prev.model_dump(exclude_none=True)},
                )
                binding = result.pop("binding")
                result["preview_id"] = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=repository,
                    binding=binding,
                )
                response_bytes = json.dumps(result).encode("utf-8")
            else:
                prd_conf = PrdActionConfirmRequestV2.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=prd_conf.preview_id,
                    repository=repository,
                    expected_kinds={"prd_action"},
                )
                if binding.get("prd_id") != prd_id:
                    raise WebError("preview_kind_mismatch", "Preview does not match this campaign.")
                if binding.get("action") == "resolve_decision" and prd_conf.notes is not None:
                    raise WebError(
                        "invalid_request",
                        "Decision confirmation does not accept review notes.",
                    )
                if binding.get("action") != "resolve_decision" and prd_conf.resolution is not None:
                    raise WebError(
                        "invalid_request",
                        "PRD review confirmation does not accept resolution text.",
                    )
                action_worker(
                    repository,
                    actor,
                    "prd_action_execute",
                    {
                        **prd_conf.model_dump(
                            exclude={"preview_id", "confirmed"}, exclude_none=True
                        ),
                        "binding": binding,
                    },
                )
                try:
                    response_bytes = (
                        build_prd_document(repository, prd_id).model_dump_json().encode("utf-8")
                    )
                except (ApiV2Error, WebError) as exc:
                    raise WebError(
                        "outcome_unknown",
                        "PRD action was dispatched, but the updated document could not be "
                        "confirmed. Refresh before retrying.",
                    ) from exc
        elif (match := _BUNDLE_CLAIM_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            bundle_id = _validate_bundle_id(match[2])
            phase = match[3]
            if phase == "preview":
                bundle_prev = BundleClaimPreviewRequestV2.model_validate_json(raw_body)
                if bundle_prev.bundle_id is not None and bundle_prev.bundle_id != bundle_id:
                    raise ApiV2Error(
                        "invalid_request",
                        "Body bundle_id does not match URL bundle_id.",
                        status_code=400,
                    )
                result = action_worker(
                    repository,
                    actor,
                    "bundle_preview",
                    {"bundle_id": bundle_id},
                )
                binding = result.pop("binding")
                result["preview_id"] = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=repository,
                    binding=binding,
                )
                response_bytes = json.dumps(result).encode("utf-8")
            else:
                bundle_conf = BundleClaimConfirmRequestV2.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=bundle_conf.preview_id,
                    repository=repository,
                    expected_kinds={"bundle_claim"},
                )
                if binding.get("bundle_id") != bundle_id:
                    raise WebError("preview_kind_mismatch", "Preview does not match this bundle.")
                result = action_worker(
                    repository,
                    actor,
                    "execute",
                    {"binding": binding},
                )
                response_bytes = json.dumps(result).encode("utf-8")
        elif (match := _EXECUTION_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            phase = match[2]
            if phase == "preview":
                exec_prev = ExecutionPreviewRequest.model_validate_json(raw_body)
                exec_req = exec_prev.model_dump(exclude_none=True)
                if exec_prev.prior_inspection_id is not None:
                    exec_req["prior_binding"] = inspection_binding(
                        repository, exec_prev.prior_inspection_id
                    )
                result = action_worker(repository, actor, "execution_preview", exec_req)
                binding = result.pop("binding")
                inspection_id = retain_inspection(repository, binding)
                binding["inspection_id"] = inspection_id
                preview_id = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=repository,
                    binding=binding,
                )
                result.update(preview_id=preview_id, inspection_id=inspection_id)
                response_bytes = json.dumps(result).encode("utf-8")
            else:
                exec_conf = ExecutionConfirmation.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=exec_conf.preview_id,
                    repository=repository,
                    expected_kinds={"execution_run", "execution_continue"},
                    mark_attempted=True,
                )
                result = action_worker(
                    repository, actor, "execution_confirm", {"binding": binding}
                )
                with preview_lock:
                    binding["run_id"] = result["run_id"]
                result["inspection_id"] = binding["inspection_id"]
                response_bytes = json.dumps(result).encode("utf-8")
                status_code = 202
        elif (match := _EXECUTION_META_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            phase = match[2]
            if phase == "preview":
                meta_prev = MetadataPreviewRequest.model_validate_json(raw_body)
                result = action_worker(
                    repository,
                    actor,
                    "metadata_preview",
                    meta_prev.model_dump(exclude_none=True),
                )
                binding = result.pop("binding")
                inspection_id = retain_inspection(repository, binding)
                binding["inspection_id"] = inspection_id
                preview_id = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=repository,
                    binding=binding,
                )
                result.update(preview_id=preview_id, inspection_id=inspection_id)
                response_bytes = json.dumps(result).encode("utf-8")
            else:
                meta_conf = ExecutionConfirmation.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=meta_conf.preview_id,
                    repository=repository,
                    expected_kinds={"execution_metadata"},
                    mark_attempted=True,
                )
                result = action_worker(
                    repository, actor, "metadata_confirm", {"binding": binding}
                )
                with preview_lock:
                    binding["run_id"] = result["run_id"]
                result["inspection_id"] = binding["inspection_id"]
                response_bytes = json.dumps(result).encode("utf-8")
                status_code = 202
        else:
            _send_v2_error(
                handler,
                code="not_found",
                message="API v2 endpoint not found.",
                status=404,
            )
            return

        if len(response_bytes) > MAX_OUTPUT_BYTES:
            raise ApiV2Error(
                "response_limit",
                "API v2 response exceeds its bounded budget.",
                status_code=502,
            )
        _send_json(handler, response_bytes, status=status_code)
    except ValidationError:
        _send_v2_error(
            handler,
            code="invalid_request",
            message="Invalid request body.",
            status=400,
        )
    except ApiV2Error as exc:
        _send_v2_error(
            handler,
            code=exc.code,
            message=_sanitize_error_message(
                str(exc),
                fallback="API v2 request refused.",
                forbidden_paths=forbidden_paths,
            ),
            status=exc.status_code,
        )
    except WebError as error:
        _send_v2_error(
            handler,
            code=error.code,
            message=_sanitize_error_message(
                str(error),
                fallback="Mutation refused.",
                forbidden_paths=forbidden_paths,
            ),
            status=_status_for_web_error(error.code),
        )
