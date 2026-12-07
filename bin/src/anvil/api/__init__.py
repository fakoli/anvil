"""Anvil API v2 read projections, SSE frontier streams, and HTTP routing."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .schema_export import build_openapi_v2, render_openapi_v2_json

from .models import (
    API_V2_VERSION,
    ActiveClaimSummaryV2,
    ApiV2Error,
    BundleCheckpointOutcomeV2,
    BundleCreateOutcomeV2,
    BundlesResponseV2,
    CatalogResponseV2,
    ClaimRenewOutcomeV2,
    ClaimTelemetryV2,
    ConflictGroupItemV2,
    ConflictsResponseV2,
    FrontierEventV2,
    FrontierRepoStateV2,
    GitDiffSummaryV2,
    HostDiagnosticsResponseV2,
    HostLogEntryV2,
    HostWritePolicyV2,
    InboxDecisionItemV2,
    InboxRepoErrorV2,
    InboxResponseV2,
    InboxSummaryV2,
    InboxTaskItemV2,
    MergeCheckResponseV2,
    PlanOutcomeV2,
    PrdDocumentResponseV2,
    RepositorySnapshotResponseV2,
    ReviewTaskBlockedItemV2,
    ReviewTasksOutcomeV2,
    ScoreExpansionCandidateV2,
    ScoreJobListResponseV2,
    ScoreJobStatusV2,
    TaskInspectionResponseV2,
)
from .reads import (
    build_bundles,
    build_catalog,
    build_conflicts,
    build_host_diagnostics,
    build_inbox,
    build_merge_check,
    build_prd_document,
    build_repository_snapshot,
    build_task_inspection,
)
from .score_jobs import ScoreJobManager
from .server import dispatch_api_v2_get
from .sse import FrontierTracker, format_sse_event, stream_sse_events
from .writes import dispatch_api_v2_post

__all__ = [
    "API_V2_VERSION",
    "ActiveClaimSummaryV2",
    "ApiV2Error",
    "BundleCheckpointOutcomeV2",
    "BundleCreateOutcomeV2",
    "BundlesResponseV2",
    "CatalogResponseV2",
    "ClaimRenewOutcomeV2",
    "ClaimTelemetryV2",
    "ConflictGroupItemV2",
    "ConflictsResponseV2",
    "FrontierEventV2",
    "FrontierRepoStateV2",
    "FrontierTracker",
    "GitDiffSummaryV2",
    "HostDiagnosticsResponseV2",
    "HostLogEntryV2",
    "HostWritePolicyV2",
    "InboxDecisionItemV2",
    "InboxRepoErrorV2",
    "InboxResponseV2",
    "InboxSummaryV2",
    "InboxTaskItemV2",
    "MergeCheckResponseV2",
    "PlanOutcomeV2",
    "PrdDocumentResponseV2",
    "RepositorySnapshotResponseV2",
    "ReviewTaskBlockedItemV2",
    "ReviewTasksOutcomeV2",
    "ScoreExpansionCandidateV2",
    "ScoreJobListResponseV2",
    "ScoreJobManager",
    "ScoreJobStatusV2",
    "TaskInspectionResponseV2",
    "build_bundles",
    "build_catalog",
    "build_conflicts",
    "build_host_diagnostics",
    "build_inbox",
    "build_merge_check",
    "build_openapi_v2",
    "build_prd_document",
    "build_repository_snapshot",
    "build_task_inspection",
    "dispatch_api_v2_get",
    "dispatch_api_v2_post",
    "format_sse_event",
    "render_openapi_v2_json",
    "stream_sse_events",
]


def __getattr__(name: str) -> Any:
    if name in {"build_openapi_v2", "render_openapi_v2_json"}:
        from . import schema_export

        return getattr(schema_export, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
