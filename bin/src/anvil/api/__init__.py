"""Anvil API v2 read projections, SSE frontier streams, and HTTP routing."""

from __future__ import annotations

from .models import (
    API_V2_VERSION,
    ApiV2Error,
    BundlesResponseV2,
    CatalogResponseV2,
    FrontierEventV2,
    FrontierRepoStateV2,
    GitDiffSummaryV2,
    InboxDecisionItemV2,
    InboxRepoErrorV2,
    InboxResponseV2,
    InboxSummaryV2,
    InboxTaskItemV2,
    PrdDocumentResponseV2,
    RepositorySnapshotResponseV2,
    TaskInspectionResponseV2,
)
from .reads import (
    build_bundles,
    build_catalog,
    build_inbox,
    build_prd_document,
    build_repository_snapshot,
    build_task_inspection,
)
from .schema_export import build_openapi_v2, render_openapi_v2_json
from .server import dispatch_api_v2_get
from .sse import FrontierTracker, format_sse_event, stream_sse_events
from .writes import dispatch_api_v2_post

__all__ = [
    "API_V2_VERSION",
    "ApiV2Error",
    "BundlesResponseV2",
    "CatalogResponseV2",
    "FrontierEventV2",
    "FrontierRepoStateV2",
    "FrontierTracker",
    "GitDiffSummaryV2",
    "InboxDecisionItemV2",
    "InboxRepoErrorV2",
    "InboxResponseV2",
    "InboxSummaryV2",
    "InboxTaskItemV2",
    "PrdDocumentResponseV2",
    "RepositorySnapshotResponseV2",
    "TaskInspectionResponseV2",
    "build_bundles",
    "build_catalog",
    "build_inbox",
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
