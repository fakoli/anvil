"""Pydantic schemas and typed error model for Anvil API v2."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

API_V2_VERSION = "2.0"

__all__ = [
    "API_V2_VERSION",
    "ActiveClaimSummaryV2",
    "ApiV2Error",
    "BundlesResponseV2",
    "CatalogResponseV2",
    "CatalogWorkflowV2",
    "ClaimRenewOutcomeV2",
    "ClaimTelemetryV2",
    "ConflictGroupItemV2",
    "ConflictsResponseV2",
    "FilesystemBrowseResponseV2",
    "FilesystemEntryV2",
    "FilesystemRootV2",
    "FrontierEventV2",
    "FrontierRepoStateV2",
    "GitDiffFileStatV2",
    "GitDiffSummaryV2",
    "GlobalSettingsResponseV2",
    "HarnessCapabilityV2",
    "HarnessesResponseV2",
    "HostDiagnosticsResponseV2",
    "HostDirectoryResponseV2",
    "HostLogEntryV2",
    "HostWritePolicyV2",
    "InboxDecisionItemV2",
    "InboxRepoErrorV2",
    "InboxResponseV2",
    "InboxSummaryV2",
    "InboxTaskItemV2",
    "MachineIdentityV2",
    "MergeCheckResponseV2",
    "MergeCheckSharedSurfaceHitV2",
    "MergeCheckSiblingConflictV2",
    "MergeCheckSiblingHolderV2",
    "MergeCheckSiblingSkippedV2",
    "MergeCheckSiblingSurfaceV2",
    "MergeCheckSiblingsV2",
    "MergeCheckSurfaceSkippedV2",
    "PrdDecisionItemV2",
    "PrdDocumentResponseV2",
    "RemoteHostSummaryV2",
    "RepositoryCloseResponseV2",
    "RepositoryOpenRequestV2",
    "RepositoryOpenResponseV2",
    "RepositorySnapshotResponseV2",
    "RepositorySummaryV2",
    "SettingsPreviewResponseV2",
    "SettingsUpdateOutcomeV2",
    "TaskEditabilityV2",
    "TaskInspectionResponseV2",
]


class ApiV2Error(RuntimeError):
    """Sanitized, HTTP-status-mapped failure raised by API v2 read/write handlers."""

    def __init__(self, code: str, message: str, *, status_code: int = 502) -> None:
        self.code = code
        self.status_code = status_code
        super().__init__(message)


class MachineIdentityV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(min_length=1, max_length=256)
    label: str = Field(min_length=1, max_length=256)
    kind: Literal["local"] = "local"


class RepositorySummaryV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(pattern=r"^[0-9a-f]{24}$")
    label: str = Field(min_length=1, max_length=256)
    project_id: str = Field(min_length=1, max_length=256)
    expected_schema_version: int = Field(ge=1)
    writable: bool
    native_writer: bool
    source: Literal["config", "web_ui", "auto_prd"] = "config"
    removable: bool = False


class CatalogWorkflowV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool
    actor: str | None = None
    reason: str | None = None


class RemoteHostSummaryV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(pattern=r"^[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?$")
    label: str = Field(min_length=1, max_length=128)
    proxy_path: str = Field(pattern=r"^/hosts/[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?$")


class HostDirectoryResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    schema_id: Literal["anvil.api.v2.hosts"] = "anvil.api.v2.hosts"
    local: MachineIdentityV2
    remote_hosts: list[RemoteHostSummaryV2] = Field(default_factory=list)


class CatalogResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    machine: MachineIdentityV2
    repositories: list[RepositorySummaryV2]
    workflow: CatalogWorkflowV2
    csrf_token: str | None = None


class InboxTaskItemV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    repository_id: str = Field(pattern=r"^[0-9a-f]{24}$")
    repository_label: str = Field(min_length=1, max_length=256)
    project_id: str = Field(min_length=1, max_length=256)
    prd_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=128)
    stored_task_id: str = Field(min_length=1, max_length=256)
    title: str
    priority: str
    updated_at: str
    revision: int = Field(ge=1)
    has_evidence: bool
    actions: list[dict[str, Any]]


class InboxDecisionItemV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    repository_id: str = Field(pattern=r"^[0-9a-f]{24}$")
    repository_label: str = Field(min_length=1, max_length=256)
    project_id: str = Field(min_length=1, max_length=256)
    prd_id: str = Field(min_length=1, max_length=128)
    decision_id: str = Field(min_length=1, max_length=128)
    kind: str
    location: str
    text: str
    suggested_resolution_field: str
    prd_ref: str = ""


class InboxRepoErrorV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    repository_id: str = Field(pattern=r"^[0-9a-f]{24}$")
    repository_label: str = Field(min_length=1, max_length=256)
    code: str = Field(min_length=1, max_length=128)
    message: str


class InboxSummaryV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    repositories_total: int = Field(ge=0)
    repositories_ok: int = Field(ge=0)
    repositories_failed: int = Field(ge=0)
    needs_review_count: int = Field(ge=0)
    decision_count: int = Field(ge=0)


class InboxResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    observed_at: str
    tasks: list[InboxTaskItemV2]
    decisions: list[InboxDecisionItemV2]
    repository_errors: list[InboxRepoErrorV2]
    summary: InboxSummaryV2


class ClaimTelemetryV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    claim_id: str = Field(min_length=1, max_length=128)
    claimed_by: str = Field(min_length=1, max_length=256)
    session_id: str | None = None
    created_at: str
    lease_expires_at: str
    last_heartbeat_at: str
    renewal_count: int = Field(ge=0)
    last_renewed_at: str | None = None
    latest_progress_phase: str | None = None


class TaskEditabilityV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    editable: bool
    reason: str | None = None


class RepositorySnapshotResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    observed_at: str
    machine: MachineIdentityV2
    repository: RepositorySummaryV2
    snapshot: dict[str, Any]
    task_revisions: dict[str, int]
    task_editability: dict[str, TaskEditabilityV2]
    claim_telemetry: dict[str, ClaimTelemetryV2] = Field(default_factory=dict)
    workflow: dict[str, Any]


class GitDiffFileStatV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str
    additions: int | None = Field(default=None, ge=0)
    deletions: int | None = Field(default=None, ge=0)
    binary: bool = False


class GitDiffSummaryV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    available: bool
    base_ref: str | None = None
    head_ref: str | None = None
    files_changed_count: int = Field(default=0, ge=0)
    files: list[GitDiffFileStatV2] = Field(default_factory=list)
    patch: str = ""
    truncated: bool = False
    reason: str | None = None


class TaskInspectionResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    repository_id: str = Field(pattern=r"^[0-9a-f]{24}$")
    prd_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=128)
    stored_task_id: str = Field(min_length=1, max_length=256)
    revision: int = Field(ge=1)
    editable: bool
    editability_reason: str | None = None
    task: dict[str, Any]
    actions: list[dict[str, Any]]
    execution: dict[str, Any]
    evidence: dict[str, Any] | None = None
    attempt_view: dict[str, Any]
    evidence_preflight: dict[str, Any]
    reviews: list[dict[str, Any]]
    git_diff: GitDiffSummaryV2
    claim_telemetry: ClaimTelemetryV2 | None = None


class PrdDecisionItemV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(min_length=1, max_length=128)
    kind: str
    location: str
    text: str
    context_paragraph: str
    suggested_resolution_field: str
    prd_ref: str = ""


class PrdDocumentResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    repository_id: str = Field(pattern=r"^[0-9a-f]{24}$")
    prd_id: str = Field(min_length=1, max_length=128)
    title: str
    status: str
    revision: int = Field(ge=1)
    is_default: bool
    content_available: bool
    source_digest: str | None = None
    content_digest: str | None = None
    source_size_bytes: int | None = None
    markdown: str | None = None
    decisions: list[PrdDecisionItemV2]
    counts_by_kind: dict[str, int]
    parse_warnings: list[str] = Field(default_factory=list)


class BundlesResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    repository_id: str = Field(pattern=r"^[0-9a-f]{24}$")
    project_id: str = Field(min_length=1, max_length=256)
    prd_id: str | None = None
    plans: list[dict[str, Any]]
    truncated: bool
    pagination: dict[str, Any]


class FrontierRepoStateV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    repository_id: str = Field(pattern=r"^[0-9a-f]{24}$")
    available: bool
    event_count: int | None = Field(default=None, ge=0)
    frontier_sha256: str | None = None
    size_bytes: int | None = Field(default=None, ge=0)
    state_revision_tag: str | None = None


class FrontierEventV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    observed_at: str
    repositories: list[FrontierRepoStateV2]


LlmProviderNameV2 = Literal[
    "agent-sdk",
    "codex",
    "agy",
    "harness",
    "openai",
    "anthropic",
    "bedrock",
    "custom",
]
LlmTierNameV2 = Literal["opus", "sonnet", "haiku"]
LlmReasoningEffortV2 = Literal["low", "medium", "high", "xhigh", "max"]


class GlobalSettingsResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    exists: bool
    writable: bool
    llm_provider: LlmProviderNameV2 | None = None
    llm_allow_api: bool = False
    llm_model: str | None = None
    llm_tier: LlmTierNameV2 | None = None
    llm_reasoning_effort: LlmReasoningEffortV2 = "medium"
    auto_expand: bool = True
    auto_expand_threshold: int = Field(default=4, ge=1, le=5)
    score_ceiling: int | None = Field(default=None, ge=1, le=5)
    default_actor: str | None = None
    bedrock_region: str | None = None
    bedrock_profile: str | None = None
    custom_base_url: str | None = None
    custom_api_key_env: str | None = None
    config_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class SettingsPreviewResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    preview_id: str
    expires_at: str
    actor: str
    requires_confirmation: Literal[True] = True
    summary: str
    diff_keys: list[str]
    expected_config_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class SettingsUpdateOutcomeV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    updated_keys: list[str]
    settings: GlobalSettingsResponseV2


class HarnessCapabilityV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: Literal[
        "agent-sdk",
        "codex",
        "agy",
        "anthropic",
        "openai",
        "bedrock",
        "custom",
    ]
    label: str
    billing_mode: Literal["subscription", "api_token"]
    recommended: bool
    available: bool
    configured: bool
    status_detail: str
    supports_reasoning_effort: bool
    supports_tiers: bool


class HarnessesResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    active_provider: str
    llm_allow_api: bool
    harnesses: list[HarnessCapabilityV2]


class ConflictGroupItemV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(min_length=1, max_length=256)
    name: str
    task_ids: list[str]
    reason: str
    active_task_ids: list[str] = Field(default_factory=list)


class ActiveClaimSummaryV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    claim_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=256)
    prd_id: str = Field(min_length=1, max_length=128)
    local_task_id: str = Field(min_length=1, max_length=128)
    claimed_by: str = Field(min_length=1, max_length=256)
    session_id: str | None = None
    branch: str | None = None
    created_at: str
    lease_expires_at: str
    last_heartbeat_at: str
    renewal_count: int = Field(ge=0)
    last_renewed_at: str | None = None
    latest_progress_phase: str | None = None


class ConflictsResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    repository_id: str = Field(pattern=r"^[0-9a-f]{24}$")
    project_id: str = Field(min_length=1, max_length=256)
    prd_id: str | None = None
    conflict_groups: list[ConflictGroupItemV2]
    count: int = Field(ge=0)
    active_claims: list[ActiveClaimSummaryV2] = Field(default_factory=list)


class MergeCheckSiblingHolderV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: str
    claim_id: str
    claimed_by: str


class MergeCheckSiblingConflictV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    branch: str
    tasks: list[MergeCheckSiblingHolderV2]
    files: list[str]


class MergeCheckSharedSurfaceHitV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    surface: str
    files: list[str]
    sibling_files: list[str]


class MergeCheckSiblingSurfaceV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    branch: str
    tasks: list[MergeCheckSiblingHolderV2]
    surfaces: list[MergeCheckSharedSurfaceHitV2]


class MergeCheckSiblingSkippedV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    branch: str | None = None
    tasks: list[MergeCheckSiblingHolderV2]
    reason: str


class MergeCheckSurfaceSkippedV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    branch: str
    reason: str


class MergeCheckSiblingsV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    probed: int = Field(default=0, ge=0)
    truncated: bool = False
    conflicts: list[MergeCheckSiblingConflictV2] = Field(default_factory=list)
    skipped: list[MergeCheckSiblingSkippedV2] = Field(default_factory=list)
    shared_surfaces: list[MergeCheckSiblingSurfaceV2] = Field(default_factory=list)
    surface_skipped: list[MergeCheckSurfaceSkippedV2] = Field(default_factory=list)


class MergeCheckResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    repository_id: str = Field(pattern=r"^[0-9a-f]{24}$")
    prd_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=128)
    stored_task_id: str = Field(min_length=1, max_length=256)
    available: bool
    ok: bool
    branch: str | None = None
    base_ref: str | None = None
    remote_checked: bool = False
    base_reason: str | None = None
    behind_count: int | None = Field(default=None, ge=0)
    has_conflicts: bool | None = None
    conflict_probe: str | None = None
    reason: str | None = None
    siblings: MergeCheckSiblingsV2 = Field(default_factory=MergeCheckSiblingsV2)


class ClaimRenewOutcomeV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    ok: Literal[True] = True
    claim_id: str = Field(min_length=1, max_length=128)
    renewed: bool
    progress_source: str
    lease_expires_at: str
    last_heartbeat_at: str
    renewal_count: int = Field(ge=0)
    last_renewed_at: str | None = None


class ScoreExpansionCandidateV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: str
    title: str
    complexity: int = Field(ge=1, le=5)
    suggested_subtasks: int = Field(ge=1)
    depth: int = Field(ge=0)


class ScoreJobStatusV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    job_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    repository_id: str = Field(pattern=r"^[0-9a-f]{24}$")
    state: Literal["queued", "running", "succeeded", "failed"]
    prd_id: str | None = None
    all_prds: bool = False
    task_id: str | None = None
    rescore: bool = False
    use_llm: bool = False
    provider: LlmProviderNameV2 | None = None
    model: str | None = None
    reasoning_effort: LlmReasoningEffortV2 | None = None
    queued_at: str
    started_at: str | None = None
    finished_at: str | None = None
    scored_count: int = Field(default=0, ge=0)
    scored_task_ids: list[str] = Field(default_factory=list)
    provider_used: str | None = None
    expansion_queue: list[ScoreExpansionCandidateV2] = Field(default_factory=list)
    error_code: str | None = None
    error_message: str | None = None


class ScoreJobListResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    repository_id: str = Field(pattern=r"^[0-9a-f]{24}$")
    jobs: list[ScoreJobStatusV2] = Field(default_factory=list)


class PlanOutcomeV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    ok: Literal[True] = True
    prd_id: str = Field(min_length=1, max_length=128)
    features: int = Field(ge=0)
    tasks: int = Field(ge=0)
    promoted_to_drafted: list[str] = Field(default_factory=list)
    conflict_groups: int = Field(ge=0)
    pruned_task_ids: list[str] = Field(default_factory=list)
    pruned_feature_ids: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    warning_count: int = Field(default=0, ge=0)
    llm_generated: int = Field(default=0, ge=0)
    llm_provider_used: str | None = None
    bundle_plan: dict[str, Any] | None = None


class ReviewTaskBlockedItemV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: str
    reason: str


class ReviewTasksOutcomeV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    ok: Literal[True] = True
    prd_id: str | None = None
    all_prds: bool = False
    promoted_to_reviewed: list[str] = Field(default_factory=list)
    promoted_to_ready: list[str] = Field(default_factory=list)
    blocked: list[ReviewTaskBlockedItemV2] = Field(default_factory=list)
    prd_status_hint: str | None = None


class BundleCreateOutcomeV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    ok: Literal[True] = True
    bundle: dict[str, Any]
    execution_plan: dict[str, Any]


class BundleCheckpointOutcomeV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    ok: Literal[True] = True
    bundle_id: str = Field(min_length=1, max_length=128)
    commit_sha: str | None = None
    pr_url: str | None = None
    recorded_at: str
    recorded_by: str
    status: str


class HostWritePolicyV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    allow_writes: bool
    actor: str | None = None
    mode: Literal["read_only", "read_write"]
    writable_repositories: int = Field(ge=0)
    read_only_repositories: int = Field(ge=0)
    allowed_origins_count: int = Field(ge=0)


class HostLogEntryV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    timestamp: str
    source: Literal["controller", "frontier", "score_job"]
    level: Literal["info", "warn", "error"] = "info"
    action: str = Field(min_length=1, max_length=128)
    repository_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{24}$")
    repository_label: str | None = None
    actor: str | None = None
    target: str | None = None
    message: str = Field(min_length=1, max_length=1024)


class HostDiagnosticsResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    observed_at: str
    machine: MachineIdentityV2
    host_label: str = Field(min_length=1, max_length=256)
    anvil_version: str = Field(min_length=1, max_length=128)
    schema_version: int = Field(ge=1)
    enrolled_repositories: int = Field(ge=0)
    write_policy: HostWritePolicyV2
    logs: list[HostLogEntryV2] = Field(default_factory=list)
    logs_truncated: bool = False


class FilesystemRootV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    label: str = Field(min_length=1, max_length=256)
    path: str = Field(min_length=1, max_length=4096)


class FilesystemEntryV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str = Field(min_length=1, max_length=512)
    path: str = Field(min_length=1, max_length=4096)
    has_anvil_state: bool = False
    is_git_repo: bool = False
    project_id: str | None = Field(default=None, max_length=256)
    project_name: str | None = Field(default=None, max_length=256)
    already_open: bool = False


class FilesystemBrowseResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    current_path: str = Field(min_length=1, max_length=4096)
    parent_path: str | None = Field(default=None, max_length=4096)
    roots: list[FilesystemRootV2] = Field(default_factory=list)
    entries: list[FilesystemEntryV2] = Field(default_factory=list)
    entries_truncated: bool = False
    current_has_anvil_state: bool = False
    current_project_id: str | None = Field(default=None, max_length=256)
    current_project_name: str | None = Field(default=None, max_length=256)
    current_already_open: bool = False


class RepositoryOpenRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    root: str = Field(min_length=1, max_length=4096)
    label: str | None = Field(default=None, max_length=256)


class RepositoryOpenResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    action: Literal["opened", "already_open"]
    repository: RepositorySummaryV2


class RepositoryCloseResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    api_version: Literal["2.0"] = "2.0"
    action: Literal["closed"] = "closed"
    repository_id: str = Field(pattern=r"^[0-9a-f]{24}$")
