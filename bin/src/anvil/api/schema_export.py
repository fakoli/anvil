"""Deterministic OpenAPI 3.1.0 exporter for Anvil API v2."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import JsonSchemaMode, models_json_schema

from anvil.web import (
    ActionConfirmation,
    ExecutionConfirmation,
    ExecutionOptions,
    ExecutionPreviewRequest,
    ExecutionStatus,
    MetadataPreviewRequest,
    WebConfig,
)

from .models import (
    API_V2_VERSION,
    ActiveClaimSummaryV2,
    BundleCheckpointOutcomeV2,
    BundleCreateOutcomeV2,
    BundlesResponseV2,
    CatalogResponseV2,
    CatalogWorkflowV2,
    ClaimRenewOutcomeV2,
    ClaimTelemetryV2,
    ConflictGroupItemV2,
    ConflictsResponseV2,
    FilesystemBrowseResponseV2,
    FilesystemEntryV2,
    FilesystemRootV2,
    FrontierEventV2,
    FrontierRepoStateV2,
    GitDiffFileStatV2,
    GitDiffSummaryV2,
    GlobalSettingsResponseV2,
    HarnessCapabilityV2,
    HarnessesResponseV2,
    HostDiagnosticsResponseV2,
    HostDirectoryResponseV2,
    HostLogEntryV2,
    HostWritePolicyV2,
    InboxDecisionItemV2,
    InboxRepoErrorV2,
    InboxResponseV2,
    InboxSummaryV2,
    InboxTaskItemV2,
    MachineIdentityV2,
    MergeCheckResponseV2,
    MergeCheckSharedSurfaceHitV2,
    MergeCheckSiblingConflictV2,
    MergeCheckSiblingHolderV2,
    MergeCheckSiblingSkippedV2,
    MergeCheckSiblingSurfaceV2,
    MergeCheckSiblingsV2,
    MergeCheckSurfaceSkippedV2,
    PlanOutcomeV2,
    PrdDecisionItemV2,
    PrdDocumentResponseV2,
    RemoteHostSummaryV2,
    RepositoryCloseResponseV2,
    RepositoryOpenRequestV2,
    RepositoryOpenResponseV2,
    RepositorySnapshotResponseV2,
    RepositorySummaryV2,
    ReviewTaskBlockedItemV2,
    ReviewTasksOutcomeV2,
    ScoreExpansionCandidateV2,
    ScoreJobListResponseV2,
    ScoreJobStatusV2,
    SettingsPreviewResponseV2,
    SettingsUpdateOutcomeV2,
    TaskEditabilityV2,
    TaskInspectionResponseV2,
)
from .writes import (
    BundleCheckpointConfirmRequestV2,
    BundleCheckpointPreviewRequestV2,
    BundleClaimConfirmRequestV2,
    BundleClaimPreviewRequestV2,
    BundleCreateConfirmRequestV2,
    BundleCreatePreviewRequestV2,
    ClaimRenewConfirmRequestV2,
    ClaimRenewPreviewRequestV2,
    PlanConfirmRequestV2,
    PlanPreviewRequestV2,
    PrdActionConfirmRequestV2,
    PrdActionPreviewRequestV2,
    PrdCreateConfirmRequestV2,
    PrdCreatePreviewRequestV2,
    PrdReviseRequestV2,
    ReviewTasksConfirmRequestV2,
    ReviewTasksPreviewRequestV2,
    ScoreConfirmRequestV2,
    ScorePreviewRequestV2,
    SettingsConfirmRequestV2,
    SettingsUpdatePreviewRequestV2,
    TaskActionPreviewRequestV2,
    TaskReviseRequestV2,
)

__all__ = [
    "ActionOutcomeV2",
    "ApiV2ErrorDetail",
    "ApiV2ErrorEnvelope",
    "BundleClaimOutcomeV2",
    "ExecutionPreviewResponseV2",
    "ExecutionStatusResponseV2",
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

    operation: Literal["run", "continue", "metadata"]
    title: str = Field(max_length=128)
    details: list[Annotated[str, Field(max_length=1024)]] = Field(max_length=16)
    requires_confirmation: Literal[True] = True
    options: ExecutionOptions = Field(default_factory=ExecutionOptions)
    preview_id: str = Field(min_length=32, max_length=128)
    inspection_id: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


class ExecutionStatusResponseV2(ExecutionStatus):
    model_config = ConfigDict(extra="forbid", strict=True)

    inspection_id: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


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
        "description": "24-character lowercase hexadecimal catalog repository identifier.",
        "schema": {"type": "string", "pattern": "^[0-9a-f]{24}$"},
    }


def _prd_id_param() -> dict[str, Any]:
    return {
        "name": "prd_id",
        "in": "path",
        "required": True,
        "description": (
            "PRD identifier (`default` or project PRD slug). Colons (`:`), `..`, and slashes "
            "are rejected before and after percent-decoding."
        ),
        "schema": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"},
    }


def _task_id_param() -> dict[str, Any]:
    return {
        "name": "task_id",
        "in": "path",
        "required": True,
        "description": (
            "Task identifier local to the selected PRD (without `<prd_id>:` prefix). Colons "
            "(`:`), `..`, and slashes are rejected before and after percent-decoding."
        ),
        "schema": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"},
    }


def _bundle_id_param() -> dict[str, Any]:
    return {
        "name": "bundle_id",
        "in": "path",
        "required": True,
        "description": (
            "Execution bundle identifier. Colons (`:`) are permitted and percent-encoded path "
            "segments (such as `%3A`) are decoded server-side; `..` and slashes are rejected."
        ),
        "schema": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"},
    }


def _job_id_param() -> dict[str, Any]:
    return {
        "name": "job_id",
        "in": "path",
        "required": True,
        "description": "32-character lowercase hexadecimal background scoring job identifier.",
        "schema": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
    }


def _common_error_responses(
    *, include_write: bool = False, include_not_found: bool = True
) -> dict[str, Any]:
    html_content = {"text/html": {"schema": {"type": "string"}}}
    responses: dict[str, Any] = {
        "400": {
            "description": (
                "Invalid request, query, or identifier (JSON ApiV2ErrorEnvelope from API "
                "handlers; pre-dispatch malformed HTTP headers or truncated bodies return "
                "text/html)."
            ),
            "content": {**_json_content("ApiV2ErrorEnvelope"), **html_content},
        },
        "403": {
            "description": (
                "Origin, CSRF, or read-only repository guard refused request (JSON "
                "ApiV2ErrorEnvelope from dispatchers; pre-dispatch Origin or CSRF refusals "
                "return text/html)."
            ),
            "content": {**_json_content("ApiV2ErrorEnvelope"), **html_content},
        },
        "502": _error_response("Repository snapshot or projection failed."),
        "503": {
            "description": (
                "Concurrency limit or stream capacity exceeded (JSON ApiV2ErrorEnvelope from "
                "SSE/dispatchers; HTTP request-slot exhaustion returns an empty 503 response)."
            ),
            "content": _json_content("ApiV2ErrorEnvelope"),
        },
    }
    if include_not_found:
        responses["404"] = _error_response("Repository, PRD, task, decision, or bundle not found.")
    if include_write:
        responses["405"] = {
            "description": "Writes disabled on read-only server (pre-dispatch HTTP error page).",
            "content": html_content,
        }
        responses["409"] = _error_response("CAS conflict, preview expired, or outcome unknown.")
        responses["413"] = {
            "description": "Request body exceeds configured limit (pre-dispatch HTTP error page).",
            "content": html_content,
        }
    return responses


def _schema_pairs() -> list[tuple[type[BaseModel], JsonSchemaMode]]:
    request_models: list[type[BaseModel]] = [
        ActionConfirmation,
        BundleCheckpointConfirmRequestV2,
        BundleCheckpointPreviewRequestV2,
        BundleClaimConfirmRequestV2,
        BundleClaimPreviewRequestV2,
        BundleCreateConfirmRequestV2,
        BundleCreatePreviewRequestV2,
        ClaimRenewConfirmRequestV2,
        ClaimRenewPreviewRequestV2,
        ExecutionConfirmation,
        ExecutionOptions,
        ExecutionPreviewRequest,
        MetadataPreviewRequest,
        PlanConfirmRequestV2,
        PlanPreviewRequestV2,
        PrdActionConfirmRequestV2,
        PrdActionPreviewRequestV2,
        PrdCreateConfirmRequestV2,
        PrdCreatePreviewRequestV2,
        PrdReviseRequestV2,
        RepositoryOpenRequestV2,
        ReviewTasksConfirmRequestV2,
        ReviewTasksPreviewRequestV2,
        ScoreConfirmRequestV2,
        ScorePreviewRequestV2,
        SettingsConfirmRequestV2,
        SettingsUpdatePreviewRequestV2,
        TaskActionPreviewRequestV2,
        TaskReviseRequestV2,
    ]
    response_models: list[type[BaseModel]] = [
        ActionOutcomeV2,
        ActiveClaimSummaryV2,
        ApiV2ErrorDetail,
        ApiV2ErrorEnvelope,
        BundleCheckpointOutcomeV2,
        BundleClaimOutcomeV2,
        BundleCreateOutcomeV2,
        BundlesResponseV2,
        CatalogResponseV2,
        CatalogWorkflowV2,
        ClaimRenewOutcomeV2,
        ClaimTelemetryV2,
        ConflictGroupItemV2,
        ConflictsResponseV2,
        ExecutionPreviewResponseV2,
        ExecutionStatusResponseV2,
        FilesystemBrowseResponseV2,
        FilesystemEntryV2,
        FilesystemRootV2,
        FrontierEventV2,
        FrontierRepoStateV2,
        GitDiffFileStatV2,
        GitDiffSummaryV2,
        GlobalSettingsResponseV2,
        HarnessCapabilityV2,
        HarnessesResponseV2,
        HostDiagnosticsResponseV2,
        HostDirectoryResponseV2,
        HostLogEntryV2,
        HostWritePolicyV2,
        InboxDecisionItemV2,
        InboxRepoErrorV2,
        InboxResponseV2,
        InboxSummaryV2,
        InboxTaskItemV2,
        MachineIdentityV2,
        MergeCheckResponseV2,
        MergeCheckSharedSurfaceHitV2,
        MergeCheckSiblingConflictV2,
        MergeCheckSiblingHolderV2,
        MergeCheckSiblingSkippedV2,
        MergeCheckSiblingSurfaceV2,
        MergeCheckSiblingsV2,
        MergeCheckSurfaceSkippedV2,
        PlanOutcomeV2,
        PrdDecisionItemV2,
        PrdDocumentResponseV2,
        PreviewResolutionV2,
        PreviewResponseV2,
        RemoteHostSummaryV2,
        RepositoryCloseResponseV2,
        RepositoryOpenResponseV2,
        RepositorySnapshotResponseV2,
        RepositorySummaryV2,
        ReviewTaskBlockedItemV2,
        ReviewTasksOutcomeV2,
        ScoreExpansionCandidateV2,
        ScoreJobListResponseV2,
        ScoreJobStatusV2,
        SettingsPreviewResponseV2,
        SettingsUpdateOutcomeV2,
        TaskEditabilityV2,
        TaskInspectionResponseV2,
        TaskLockOutcomeV2,
    ]
    return [
        *[(model, "validation") for model in request_models],
        *[(model, "serialization") for model in response_models],
    ]


def _assert_no_nested_defs(node: Any, *, path: str) -> Any:
    if isinstance(node, dict):
        if "$defs" in node:
            raise RuntimeError(f"Unexpected nested '$defs' in component schema at {path}")
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            raise RuntimeError(f"Un-hoisted '$defs' $ref {ref!r} at {path}")
        for key, value in node.items():
            _assert_no_nested_defs(value, path=f"{path}.{key}")
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _assert_no_nested_defs(item, path=f"{path}[{index}]")
    return node


def build_openapi_v2() -> dict[str, Any]:
    """Build the canonical OpenAPI 3.1.0 specification for Anvil API v2."""
    _, top_level = models_json_schema(
        _schema_pairs(),
        ref_template="#/components/schemas/{model}",
    )
    raw_defs = top_level.get("$defs", {})
    schemas = {
        name: _assert_no_nested_defs(schema, path=name)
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
                    **_common_error_responses(include_not_found=False),
                },
            }
        },
        "/api/v2/hosts": {
            "get": {
                "operationId": "listHosts",
                "summary": (
                    "List local controller identity and gateway-proxied remote hosts."
                ),
                "responses": {
                    "200": {
                        "description": "Local identity and remote host proxy paths.",
                        "content": _json_content("HostDirectoryResponseV2"),
                    },
                    **_common_error_responses(include_not_found=False),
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
                    **_common_error_responses(include_not_found=False),
                },
            }
        },
        "/api/v2/settings": {
            "get": {
                "operationId": "getSettings",
                "summary": "Read non-secret global Anvil settings and current config digest.",
                "responses": {
                    "200": {
                        "description": "Current global configuration snapshot.",
                        "content": _json_content("GlobalSettingsResponseV2"),
                    },
                    **_common_error_responses(include_not_found=False),
                },
            }
        },
        "/api/v2/settings/preview": {
            "post": post_op(
                operation_id="previewSettingsUpdate",
                summary="Create a single-use CAS preview for non-secret global settings updates.",
                request_schema="SettingsUpdatePreviewRequestV2",
                ok_status="200",
                ok_schema="SettingsPreviewResponseV2",
                ok_description="Single-use preview token and summary of changed setting keys.",
            )
        },
        "/api/v2/settings/confirm": {
            "post": post_op(
                operation_id="confirmSettingsUpdate",
                summary="Consume a single-use preview and atomically update global settings.",
                request_schema="SettingsConfirmRequestV2",
                ok_status="200",
                ok_schema="SettingsUpdateOutcomeV2",
                ok_description="Updated global settings after atomic save.",
            )
        },
        "/api/v2/harnesses": {
            "get": {
                "operationId": "listHarnesses",
                "summary": (
                    "Probe subscription CLI harnesses and opt-in API-token provider readiness."
                ),
                "responses": {
                    "200": {
                        "description": "Subscription and API-token harness capability status.",
                        "content": _json_content("HarnessesResponseV2"),
                    },
                    **_common_error_responses(include_not_found=False),
                },
            }
        },
        "/api/v2/host": {
            "get": {
                "operationId": "getHostDiagnostics",
                "summary": (
                    "Read local host identity, Anvil/schema versions, active write policy, "
                    "and redacted controller/frontier logs."
                ),
                "responses": {
                    "200": {
                        "description": "Local host diagnostics and bounded redacted activity logs.",
                        "content": _json_content("HostDiagnosticsResponseV2"),
                    },
                    **_common_error_responses(include_not_found=False),
                },
            }
        },
        "/api/v2/filesystem/browse": {
            "get": {
                "operationId": "browseFilesystem",
                "summary": (
                    "List subdirectories and detected Anvil workspace state for "
                    "Web Open Repository browsing."
                ),
                "parameters": [
                    {
                        "name": "path",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string", "maxLength": 2048},
                    }
                ],
                "responses": {
                    "200": {
                        "description": "Directory entries and detected Anvil state metadata.",
                        "content": _json_content("FilesystemBrowseResponseV2"),
                    },
                    **_common_error_responses(include_write=True),
                },
            }
        },
        "/api/v2/repositories/open": {
            "post": {
                "operationId": "openRepository",
                "summary": (
                    "Open and persist an initialized Anvil repository/workspace into "
                    "web-managed workspaces.json."
                ),
                "security": [{"AnvilCsrfHeader": []}],
                "requestBody": {
                    "required": True,
                    "content": _json_content("RepositoryOpenRequestV2"),
                },
                "responses": {
                    "200": {
                        "description": "Workspace opened or already open.",
                        "content": _json_content("RepositoryOpenResponseV2"),
                    },
                    **_common_error_responses(include_write=True),
                },
            }
        },
        "/api/v2/repositories/{repository_id}/close": {
            "post": {
                "operationId": "closeRepository",
                "summary": (
                    "Remove a web-opened or auto-enrolled repository from workspaces.json "
                    "without touching disk state."
                ),
                "security": [{"AnvilCsrfHeader": []}],
                "parameters": [_repo_id_param()],
                "responses": {
                    "200": {
                        "description": "Workspace removed from web-opened workspaces.",
                        "content": _json_content("RepositoryCloseResponseV2"),
                    },
                    **_common_error_responses(include_write=True),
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
        "/api/v2/repositories/{repository_id}/tasks/{prd_id}/{task_id}/merge-check": {
            "get": {
                "operationId": "getTaskMergeCheck",
                "summary": (
                    "Read non-mutating branch freshness, base conflicts, and sibling "
                    "claim conflict/surface probes for a task."
                ),
                "parameters": [_repo_id_param(), _prd_id_param(), _task_id_param()],
                "responses": {
                    "200": {
                        "description": "Task merge-check readiness and sibling probe report.",
                        "content": _json_content("MergeCheckResponseV2"),
                    },
                    **_common_error_responses(),
                },
            }
        },
        "/api/v2/repositories/{repository_id}/conflicts": {
            "get": {
                "operationId": "listConflicts",
                "summary": (
                    "List persisted conflict groups and active task claim leases "
                    "for a repository."
                ),
                "parameters": [
                    _repo_id_param(),
                    {
                        "name": "prd_id",
                        "in": "query",
                        "required": False,
                        "schema": {
                            "type": "string",
                            "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
                            "maxLength": 128,
                        },
                    },
                ],
                "responses": {
                    "200": {
                        "description": "Persisted conflict groups and active claim summaries.",
                        "content": _json_content("ConflictsResponseV2"),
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
                        "schema": {
                            "type": "string",
                            "pattern": "^[A-Za-z0-9][A-Za-z0-9_.-]*$",
                            "maxLength": 128,
                        },
                    },
                    {
                        "name": "after_bundle_id",
                        "in": "query",
                        "required": False,
                        "schema": {
                            "type": "string",
                            "pattern": "^[A-Za-z0-9][A-Za-z0-9_.:-]*$",
                            "maxLength": 128,
                        },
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
        "/api/v2/repositories/{repository_id}/tasks/{prd_id}/{task_id}/claim/renew/preview": {
            "post": post_op(
                operation_id="previewClaimRenew",
                summary="Create a single-use preview token to renew a task's active claim lease.",
                parameters=[_repo_id_param(), _prd_id_param(), _task_id_param()],
                request_schema="ClaimRenewPreviewRequestV2",
                ok_status="200",
                ok_schema="PreviewResponseV2",
                ok_description="Single-use claim renewal preview payload.",
            )
        },
        "/api/v2/repositories/{repository_id}/tasks/{prd_id}/{task_id}/claim/renew/confirm": {
            "post": post_op(
                operation_id="confirmClaimRenew",
                summary="Consume a single-use preview token to extend an active claim lease.",
                parameters=[_repo_id_param(), _prd_id_param(), _task_id_param()],
                request_schema="ClaimRenewConfirmRequestV2",
                ok_status="200",
                ok_schema="ClaimRenewOutcomeV2",
                ok_description="Updated claim lease and renewal counter outcome.",
            )
        },
        "/api/v2/repositories/{repository_id}/prds/create/preview": {
            "post": post_op(
                operation_id="previewPrdCreate",
                summary="Create a single-use preview token to create and parse a new PRD.",
                parameters=[_repo_id_param()],
                request_schema="PrdCreatePreviewRequestV2",
                ok_status="200",
                ok_schema="PreviewResponseV2",
                ok_description="Single-use PRD creation preview payload.",
            )
        },
        "/api/v2/repositories/{repository_id}/prds/create/confirm": {
            "post": post_op(
                operation_id="confirmPrdCreate",
                summary="Consume a single-use preview token to write and parse a new PRD.",
                parameters=[_repo_id_param()],
                request_schema="PrdCreateConfirmRequestV2",
                ok_status="200",
                ok_schema="PrdDocumentResponseV2",
                ok_description="Created PRD document and decision list.",
            )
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
        "/api/v2/repositories/{repository_id}/score/jobs": {
            "get": {
                "operationId": "listScoreJobs",
                "summary": "List recent and active background scoring jobs for a repository.",
                "parameters": [_repo_id_param()],
                "responses": {
                    "200": {
                        "description": "Bounded list of repository background scoring jobs.",
                        "content": _json_content("ScoreJobListResponseV2"),
                    },
                    **_common_error_responses(),
                },
            }
        },
        "/api/v2/repositories/{repository_id}/score/jobs/{job_id}": {
            "get": {
                "operationId": "getScoreJobStatus",
                "summary": "Poll status and results of a background scoring job.",
                "parameters": [_repo_id_param(), _job_id_param()],
                "responses": {
                    "200": {
                        "description": "Background scoring job status and outcome.",
                        "content": _json_content("ScoreJobStatusV2"),
                    },
                    **_common_error_responses(),
                },
            }
        },
        "/api/v2/repositories/{repository_id}/score/preview": {
            "post": post_op(
                operation_id="previewScoreTasks",
                summary=(
                    "Create a single-use preview token to score tasks in deterministic "
                    "or LLM mode."
                ),
                parameters=[_repo_id_param()],
                request_schema="ScorePreviewRequestV2",
                ok_status="200",
                ok_schema="PreviewResponseV2",
                ok_description="Single-use scoring preview payload.",
            )
        },
        "/api/v2/repositories/{repository_id}/score/confirm": {
            "post": post_op(
                operation_id="confirmScoreTasks",
                summary="Consume a preview token and dispatch bounded background task scoring.",
                parameters=[_repo_id_param()],
                request_schema="ScoreConfirmRequestV2",
                ok_status="202",
                ok_schema="ScoreJobStatusV2",
                ok_description="Queued background scoring job handle.",
            )
        },
        "/api/v2/repositories/{repository_id}/plan/preview": {
            "post": post_op(
                operation_id="previewPlanPrd",
                summary="Create a single-use preview token to plan a PRD and infer dependencies.",
                parameters=[_repo_id_param()],
                request_schema="PlanPreviewRequestV2",
                ok_status="200",
                ok_schema="PreviewResponseV2",
                ok_description="Single-use planning preview payload.",
            )
        },
        "/api/v2/repositories/{repository_id}/plan/confirm": {
            "post": post_op(
                operation_id="confirmPlanPrd",
                summary="Consume a preview token and persist the planned feature/task graph.",
                parameters=[_repo_id_param()],
                request_schema="PlanConfirmRequestV2",
                ok_status="200",
                ok_schema="PlanOutcomeV2",
                ok_description="Applied PRD planning summary.",
            )
        },
        "/api/v2/repositories/{repository_id}/review-tasks/preview": {
            "post": post_op(
                operation_id="previewReviewTasks",
                summary="Create a single-use preview token to promote drafted tasks to ready.",
                parameters=[_repo_id_param()],
                request_schema="ReviewTasksPreviewRequestV2",
                ok_status="200",
                ok_schema="PreviewResponseV2",
                ok_description="Single-use review-tasks preview payload.",
            )
        },
        "/api/v2/repositories/{repository_id}/review-tasks/confirm": {
            "post": post_op(
                operation_id="confirmReviewTasks",
                summary=(
                    "Consume a preview token and promote eligible drafted/reviewed "
                    "tasks to ready."
                ),
                parameters=[_repo_id_param()],
                request_schema="ReviewTasksConfirmRequestV2",
                ok_status="200",
                ok_schema="ReviewTasksOutcomeV2",
                ok_description="Promoted and gate-blocked task summary.",
            )
        },
        "/api/v2/repositories/{repository_id}/bundles/create/preview": {
            "post": post_op(
                operation_id="previewBundleCreate",
                summary="Create a single-use preview token to create a planned execution bundle.",
                parameters=[_repo_id_param()],
                request_schema="BundleCreatePreviewRequestV2",
                ok_status="200",
                ok_schema="PreviewResponseV2",
                ok_description="Single-use bundle creation preview payload.",
            )
        },
        "/api/v2/repositories/{repository_id}/bundles/create/confirm": {
            "post": post_op(
                operation_id="confirmBundleCreate",
                summary="Consume a preview token and create an execution bundle.",
                parameters=[_repo_id_param()],
                request_schema="BundleCreateConfirmRequestV2",
                ok_status="200",
                ok_schema="BundleCreateOutcomeV2",
                ok_description="Created execution bundle and schedule plan.",
            )
        },
        "/api/v2/repositories/{repository_id}/bundles/{bundle_id}/checkpoint/preview": {
            "post": post_op(
                operation_id="previewBundleCheckpoint",
                summary="Create a single-use preview token to record a bundle delivery checkpoint.",
                parameters=[_repo_id_param(), _bundle_id_param()],
                request_schema="BundleCheckpointPreviewRequestV2",
                ok_status="200",
                ok_schema="PreviewResponseV2",
                ok_description="Single-use bundle checkpoint preview payload.",
            )
        },
        "/api/v2/repositories/{repository_id}/bundles/{bundle_id}/checkpoint/confirm": {
            "post": post_op(
                operation_id="confirmBundleCheckpoint",
                summary="Consume a preview token and record a delivery checkpoint on a bundle.",
                parameters=[_repo_id_param(), _bundle_id_param()],
                request_schema="BundleCheckpointConfirmRequestV2",
                ok_status="200",
                ok_schema="BundleCheckpointOutcomeV2",
                ok_description="Recorded bundle delivery checkpoint outcome.",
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
                ok_schema="ExecutionStatusResponseV2",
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
                ok_schema="ExecutionStatusResponseV2",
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
                "url": f"http://127.0.0.1:{WebConfig().port}",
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
    if path.is_symlink() or path.is_dir():
        raise OSError(f"Refusing to overwrite non-regular target: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        try:
            stream = os.fdopen(fd, "w", encoding="utf-8", newline="\n", closefd=True)
        except BaseException:
            os.close(fd)
            raise
        with stream:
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
            print(f"OpenAPI check failed: file not found at {target}", file=sys.stderr)
            return 1
        try:
            current_bytes = target.read_bytes()
        except OSError as exc:
            print(f"OpenAPI check failed reading {target}: {exc}", file=sys.stderr)
            return 1
        if current_bytes != rendered.encode("utf-8"):
            print(f"OpenAPI check failed: {target} differs from generated spec.", file=sys.stderr)
            return 1
        return 0
    if args.output is not None:
        try:
            _atomic_write_text(args.output, rendered)
        except OSError as exc:
            print(f"OpenAPI export failed writing {args.output}: {exc}", file=sys.stderr)
            return 1
        return 0
    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
