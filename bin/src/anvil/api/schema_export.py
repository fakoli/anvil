"""Deterministic OpenAPI 3.1.0 exporter for Anvil API v2."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import JsonSchemaMode, models_json_schema

from anvil.web import (
    ActionConfirmation,
    ExecutionConfirmation,
    ExecutionOptions,
    ExecutionPreviewRequest,
    ExecutionStatus,
    MetadataPreviewRequest,
)

from .models import (
    API_V2_VERSION,
    BundlesResponseV2,
    CatalogResponseV2,
    CatalogWorkflowV2,
    FrontierEventV2,
    FrontierRepoStateV2,
    GitDiffFileStatV2,
    GitDiffSummaryV2,
    InboxDecisionItemV2,
    InboxRepoErrorV2,
    InboxResponseV2,
    InboxSummaryV2,
    InboxTaskItemV2,
    MachineIdentityV2,
    PrdDecisionItemV2,
    PrdDocumentResponseV2,
    RepositorySnapshotResponseV2,
    RepositorySummaryV2,
    TaskEditabilityV2,
    TaskInspectionResponseV2,
)
from .writes import (
    BundleClaimConfirmRequestV2,
    BundleClaimPreviewRequestV2,
    PrdActionConfirmRequestV2,
    PrdActionPreviewRequestV2,
    PrdReviseRequestV2,
    TaskActionPreviewRequestV2,
    TaskReviseRequestV2,
)

__all__ = [
    "ActionOutcomeV2",
    "ApiV2ErrorDetail",
    "ApiV2ErrorEnvelope",
    "BundleClaimOutcomeV2",
    "ExecutionPreviewResponseV2",
    "PreviewResolutionV2",
    "PreviewResponseV2",
    "TaskLockOutcomeV2",
    "build_openapi_v2",
    "main",
    "render_openapi_v2_json",
]


class ApiV2ErrorDetail(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    code: str = Field(min_length=1, max_length=128)
    message: str


class ApiV2ErrorEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    ok: Literal[False] = False
    error: ApiV2ErrorDetail


class PreviewResolutionV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(min_length=1, max_length=128)
    label: str = Field(min_length=1, max_length=256)


class PreviewResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    title: str
    details: list[str]
    requires_reason: bool = False
    resolutions: list[PreviewResolutionV2] = Field(default_factory=list)
    requires_confirmation: Literal[True] = True
    preview_id: str = Field(min_length=32, max_length=128)


class ExecutionPreviewResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    title: str
    details: list[str]
    requires_confirmation: Literal[True] = True
    preview_id: str = Field(min_length=32, max_length=128)
    inspection_id: str = Field(min_length=32, max_length=128)
    capabilities: dict[str, Any] | None = None


class ActionOutcomeV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    ok: Literal[True] = True


class TaskLockOutcomeV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    ok: Literal[True] = True
    action: Literal["claim", "release"]
    claim_id: str = Field(min_length=1, max_length=128)


class BundleClaimOutcomeV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    ok: Literal[True] = True
    bundle_id: str = Field(min_length=1, max_length=128)
    claim_id: str = Field(min_length=1, max_length=128)


def _json_content(schema_name: str) -> dict[str, Any]:
    return {"application/json": {"schema": {"$ref": f"#/components/schemas/{schema_name}"}}}


def _error_response(description: str) -> dict[str, Any]:
    return {
        "description": description,
        "content": _json_content("ApiV2ErrorEnvelope"),
    }


def _repo_id_param() -> dict[str, Any]:
    return {
        "name": "repository_id",
        "in": "path",
        "required": True,
        "schema": {"type": "string", "pattern": "^[0-9a-f]{24}$"},
    }


def _prd_id_param() -> dict[str, Any]:
    return {
        "name": "prd_id",
        "in": "path",
        "required": True,
        "schema": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"},
    }


def _task_id_param() -> dict[str, Any]:
    return {
        "name": "task_id",
        "in": "path",
        "required": True,
        "schema": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"},
    }


def _bundle_id_param() -> dict[str, Any]:
    return {
        "name": "bundle_id",
        "in": "path",
        "required": True,
        "schema": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"},
    }


def _common_error_responses(*, include_write: bool = False) -> dict[str, Any]:
    responses: dict[str, Any] = {
        "400": _error_response("Invalid request or identifier."),
        "403": _error_response("Origin, CSRF, or read-only repository guard refused request."),
        "404": _error_response("Repository, PRD, task, decision, or bundle not found."),
        "502": _error_response("Repository snapshot or projection failed."),
        "503": _error_response("Concurrency limit or stream capacity exceeded."),
    }
    if include_write:
        responses["405"] = _error_response("Writes disabled on read-only server.")
        responses["409"] = _error_response("CAS conflict, preview expired, or outcome unknown.")
        responses["413"] = _error_response("Request body exceeds configured limit.")
    return responses


def _schema_pairs() -> list[tuple[type[BaseModel], JsonSchemaMode]]:
    models: list[type[BaseModel]] = [
        ActionConfirmation,
        ActionOutcomeV2,
        ApiV2ErrorDetail,
        ApiV2ErrorEnvelope,
        BundleClaimConfirmRequestV2,
        BundleClaimOutcomeV2,
        BundleClaimPreviewRequestV2,
        BundlesResponseV2,
        CatalogResponseV2,
        CatalogWorkflowV2,
        ExecutionConfirmation,
        ExecutionOptions,
        ExecutionPreviewRequest,
        ExecutionPreviewResponseV2,
        ExecutionStatus,
        FrontierEventV2,
        FrontierRepoStateV2,
        GitDiffFileStatV2,
        GitDiffSummaryV2,
        InboxDecisionItemV2,
        InboxRepoErrorV2,
        InboxResponseV2,
        InboxSummaryV2,
        InboxTaskItemV2,
        MachineIdentityV2,
        MetadataPreviewRequest,
        PrdActionConfirmRequestV2,
        PrdActionPreviewRequestV2,
        PrdDecisionItemV2,
        PrdDocumentResponseV2,
        PrdReviseRequestV2,
        PreviewResolutionV2,
        PreviewResponseV2,
        RepositorySnapshotResponseV2,
        RepositorySummaryV2,
        TaskActionPreviewRequestV2,
        TaskEditabilityV2,
        TaskInspectionResponseV2,
        TaskLockOutcomeV2,
        TaskReviseRequestV2,
    ]
    return [(model, "validation") for model in models]


def _normalize_schema_refs(node: Any) -> Any:
    if isinstance(node, dict):
        return {
            key: _normalize_schema_refs(value)
            for key, value in node.items()
            if key != "$defs"
        }
    if isinstance(node, list):
        return [_normalize_schema_refs(item) for item in node]
    return node


def build_openapi_v2() -> dict[str, Any]:
    """Build the canonical OpenAPI 3.1.0 specification for Anvil API v2."""
    _, top_level = models_json_schema(
        _schema_pairs(),
        ref_template="#/components/schemas/{model}",
    )
    raw_defs = top_level.get("$defs", {})
    schemas = {
        name: _normalize_schema_refs(schema)
        for name, schema in sorted(raw_defs.items())
    }

    post_security: list[dict[str, list[str]]] = [{"AnvilCsrfHeader": []}]

    def post_op(
        *,
        operation_id: str,
        summary: str,
        request_schema: str,
        ok_status: str,
        ok_schema: str,
        ok_description: str,
        parameters: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        op: dict[str, Any] = {
            "operationId": operation_id,
            "summary": summary,
            "security": post_security,
            "requestBody": {
                "required": True,
                "content": _json_content(request_schema),
            },
            "responses": {
                ok_status: {"description": ok_description, "content": _json_content(ok_schema)},
                **_common_error_responses(include_write=True),
            },
        }
        if parameters:
            op["parameters"] = parameters
        return op

    paths: dict[str, Any] = {
        "/api/v2/catalog": {
            "get": {
                "operationId": "getCatalog",
                "summary": (
                    "List local machine identity, enrolled repositories, workflow mode, "
                    "and CSRF token."
                ),
                "responses": {
                    "200": {
                        "description": "Repository catalog and workflow status.",
                        "content": _json_content("CatalogResponseV2"),
                    },
                    **_common_error_responses(),
                },
            }
        },
        "/api/v2/inbox": {
            "get": {
                "operationId": "getInbox",
                "summary": (
                    "Aggregate human review tasks and unresolved PRD decisions across repositories."
                ),
                "responses": {
                    "200": {
                        "description": "Cross-repository review inbox.",
                        "content": _json_content("InboxResponseV2"),
                    },
                    **_common_error_responses(),
                },
            }
        },
        "/api/v2/events": {
            "get": {
                "operationId": "streamEvents",
                "summary": (
                    "Subscribe to bounded SSE event-frontier invalidations across "
                    "enrolled repositories."
                ),
                "parameters": [
                    {
                        "name": "repository_id",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string", "pattern": "^[0-9a-f]{24}$"},
                    }
                ],
                "responses": {
                    "200": {
                        "description": "Server-Sent Events stream of FrontierEventV2 payloads.",
                        "content": {
                            "text/event-stream": {
                                "schema": {"$ref": "#/components/schemas/FrontierEventV2"}
                            }
                        },
                    },
                    **_common_error_responses(),
                },
            }
        },
        "/api/v2/repositories/{repository_id}/snapshot": {
            "get": {
                "operationId": "getRepositorySnapshot",
                "summary": (
                    "Read repository snapshot, task revisions, editability, "
                    "and workflow availability."
                ),
                "parameters": [_repo_id_param()],
                "responses": {
                    "200": {
                        "description": "Repository snapshot and API v2 projections.",
                        "content": _json_content("RepositorySnapshotResponseV2"),
                    },
                    **_common_error_responses(),
                },
            }
        },
        "/api/v2/repositories/{repository_id}/tasks/{prd_id}/{task_id}/inspection": {
            "get": {
                "operationId": "getTaskInspection",
                "summary": (
                    "Inspect task details, claims, evidence, attempt view, preflight, "
                    "reviews, and diff."
                ),
                "parameters": [_repo_id_param(), _prd_id_param(), _task_id_param()],
                "responses": {
                    "200": {
                        "description": "Full task inspection dossier.",
                        "content": _json_content("TaskInspectionResponseV2"),
                    },
                    **_common_error_responses(),
                },
            }
        },
        "/api/v2/repositories/{repository_id}/prds/{prd_id}": {
            "get": {
                "operationId": "getPrdDocument",
                "summary": (
                    "Read PRD markdown, source digest, revision, and unresolved decision markers."
                ),
                "parameters": [_repo_id_param(), _prd_id_param()],
                "responses": {
                    "200": {
                        "description": "Canonical PRD document and decision items.",
                        "content": _json_content("PrdDocumentResponseV2"),
                    },
                    **_common_error_responses(),
                },
            }
        },
        "/api/v2/repositories/{repository_id}/bundles": {
            "get": {
                "operationId": "listBundles",
                "summary": "List active and planned execution bundles for a repository.",
                "parameters": [
                    _repo_id_param(),
                    {
                        "name": "prd_id",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_.-]*$"},
                    },
                    {
                        "name": "after_bundle_id",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_.:-]*$"},
                    },
                ],
                "responses": {
                    "200": {
                        "description": "Paginated bundle execution plans.",
                        "content": _json_content("BundlesResponseV2"),
                    },
                    **_common_error_responses(),
                },
            }
        },
        "/api/v2/repositories/{repository_id}/tasks/{prd_id}/{task_id}/revise": {
            "post": post_op(
                operation_id="reviseTask",
                summary="Save a direct CAS-checked inline task specification revision.",
                parameters=[_repo_id_param(), _prd_id_param(), _task_id_param()],
                request_schema="TaskReviseRequestV2",
                ok_status="200",
                ok_schema="TaskInspectionResponseV2",
                ok_description="Updated task inspection dossier.",
            )
        },
        "/api/v2/repositories/{repository_id}/prds/{prd_id}/revise": {
            "post": post_op(
                operation_id="revisePrd",
                summary="Save a direct CAS-checked PRD markdown revision with atomic disk/DB sync.",
                parameters=[_repo_id_param(), _prd_id_param()],
                request_schema="PrdReviseRequestV2",
                ok_status="200",
                ok_schema="PrdDocumentResponseV2",
                ok_description="Updated PRD document and decision list.",
            )
        },
        "/api/v2/repositories/{repository_id}/tasks/{prd_id}/{task_id}/preview": {
            "post": post_op(
                operation_id="previewTaskAction",
                summary=(
                    "Create a single-use preview token for a task lifecycle transition "
                    "or lock operation."
                ),
                parameters=[_repo_id_param(), _prd_id_param(), _task_id_param()],
                request_schema="TaskActionPreviewRequestV2",
                ok_status="200",
                ok_schema="PreviewResponseV2",
                ok_description="Single-use confirmation preview payload.",
            )
        },
        "/api/v2/repositories/{repository_id}/tasks/{prd_id}/{task_id}/confirm": {
            "post": {
                "operationId": "confirmTaskAction",
                "summary": (
                    "Consume a single-use preview token to apply a task transition "
                    "or lock change."
                ),
                "security": post_security,
                "parameters": [_repo_id_param(), _prd_id_param(), _task_id_param()],
                "requestBody": {
                    "required": True,
                    "content": _json_content("ActionConfirmation"),
                },
                "responses": {
                    "200": {
                        "description": "Task transition or lock confirmation result.",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "oneOf": [
                                        {"$ref": "#/components/schemas/ActionOutcomeV2"},
                                        {"$ref": "#/components/schemas/TaskLockOutcomeV2"},
                                    ]
                                }
                            }
                        },
                    },
                    **_common_error_responses(include_write=True),
                },
            }
        },
        "/api/v2/repositories/{repository_id}/prds/{prd_id}/actions/preview": {
            "post": post_op(
                operation_id="previewPrdAction",
                summary=(
                    "Create a single-use preview token for PRD review, approval, "
                    "or decision resolution."
                ),
                parameters=[_repo_id_param(), _prd_id_param()],
                request_schema="PrdActionPreviewRequestV2",
                ok_status="200",
                ok_schema="PreviewResponseV2",
                ok_description="Single-use PRD action preview payload.",
            )
        },
        "/api/v2/repositories/{repository_id}/prds/{prd_id}/actions/confirm": {
            "post": post_op(
                operation_id="confirmPrdAction",
                summary=(
                    "Consume a single-use preview token for PRD review, approval, "
                    "or decision resolution."
                ),
                parameters=[_repo_id_param(), _prd_id_param()],
                request_schema="PrdActionConfirmRequestV2",
                ok_status="200",
                ok_schema="PrdDocumentResponseV2",
                ok_description="Refreshed PRD document after action application.",
            )
        },
        "/api/v2/repositories/{repository_id}/bundles/{bundle_id}/claim/preview": {
            "post": post_op(
                operation_id="previewBundleClaim",
                summary="Create a single-use preview token to claim an execution bundle.",
                parameters=[_repo_id_param(), _bundle_id_param()],
                request_schema="BundleClaimPreviewRequestV2",
                ok_status="200",
                ok_schema="PreviewResponseV2",
                ok_description="Single-use bundle claim preview payload.",
            )
        },
        "/api/v2/repositories/{repository_id}/bundles/{bundle_id}/claim/confirm": {
            "post": post_op(
                operation_id="confirmBundleClaim",
                summary="Consume a single-use preview token to claim an execution bundle.",
                parameters=[_repo_id_param(), _bundle_id_param()],
                request_schema="BundleClaimConfirmRequestV2",
                ok_status="200",
                ok_schema="BundleClaimOutcomeV2",
                ok_description="Claimed bundle result.",
            )
        },
        "/api/v2/repositories/{repository_id}/execution/preview": {
            "post": post_op(
                operation_id="previewExecution",
                summary=(
                    "Create a single-use execution preview and inspection handle "
                    "for Run or Continue."
                ),
                parameters=[_repo_id_param()],
                request_schema="ExecutionPreviewRequest",
                ok_status="200",
                ok_schema="ExecutionPreviewResponseV2",
                ok_description="Execution preview and retained inspection handle.",
            )
        },
        "/api/v2/repositories/{repository_id}/execution/confirm": {
            "post": post_op(
                operation_id="confirmExecution",
                summary="Consume a single-use execution preview token and dispatch the run.",
                parameters=[_repo_id_param()],
                request_schema="ExecutionConfirmation",
                ok_status="202",
                ok_schema="ExecutionStatus",
                ok_description="Dispatched execution handle and status.",
            )
        },
        "/api/v2/repositories/{repository_id}/execution/metadata/preview": {
            "post": post_op(
                operation_id="previewExecutionMetadata",
                summary="Create a single-use preview to probe execution provider metadata.",
                parameters=[_repo_id_param()],
                request_schema="MetadataPreviewRequest",
                ok_status="200",
                ok_schema="ExecutionPreviewResponseV2",
                ok_description="Metadata probe preview and retained inspection handle.",
            )
        },
        "/api/v2/repositories/{repository_id}/execution/metadata/confirm": {
            "post": post_op(
                operation_id="confirmExecutionMetadata",
                summary="Consume a single-use preview to dispatch execution metadata probing.",
                parameters=[_repo_id_param()],
                request_schema="ExecutionConfirmation",
                ok_status="202",
                ok_schema="ExecutionStatus",
                ok_description="Dispatched metadata probe handle and status.",
            )
        },
    }

    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Anvil API v2",
            "version": API_V2_VERSION,
            "description": (
                "Local-first HTTP/SSE contract shared by the Anvil web workbench "
                "and native macOS GPUI app."
            ),
        },
        "servers": [
            {
                "url": "http://127.0.0.1:4193",
                "description": "Local Anvil loopback workbench daemon",
            }
        ],
        "paths": paths,
        "components": {
            "securitySchemes": {
                "AnvilCsrfHeader": {
                    "type": "apiKey",
                    "in": "header",
                    "name": "X-Anvil-CSRF",
                    "description": (
                        "Single ASCII CSRF token from GET /api/v2/catalog "
                        "when workflow.enabled=true."
                    ),
                }
            },
            "schemas": schemas,
        },
    }


def render_openapi_v2_json() -> str:
    """Serialize build_openapi_v2() into canonical deterministic JSON."""
    return json.dumps(build_openapi_v2(), indent=2, sort_keys=True) + "\n"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", closefd=True) as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export or verify Anvil API v2 OpenAPI 3.1 contract."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--output", type=Path, help="Write deterministic OpenAPI JSON to PATH.")
    mode.add_argument(
        "--check", type=Path, help="Verify PATH matches generated OpenAPI JSON byte-for-byte."
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    rendered = render_openapi_v2_json()
    if args.check is not None:
        target = args.check
        if not target.is_file():
            return 1
        return 0 if target.read_text(encoding="utf-8") == rendered else 1
    if args.output is not None:
        _atomic_write_text(args.output, rendered)
        return 0
    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
