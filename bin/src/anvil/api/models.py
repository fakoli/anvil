"""Pydantic schemas and typed error model for Anvil API v2."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

API_V2_VERSION = "2.0"

__all__ = [
    "API_V2_VERSION",
    "ApiV2Error",
    "BundlesResponseV2",
    "CatalogResponseV2",
    "CatalogWorkflowV2",
    "FrontierEventV2",
    "FrontierRepoStateV2",
    "GitDiffFileStatV2",
    "GitDiffSummaryV2",
    "GlobalSettingsResponseV2",
    "HarnessCapabilityV2",
    "HarnessesResponseV2",
    "InboxDecisionItemV2",
    "InboxRepoErrorV2",
    "InboxResponseV2",
    "InboxSummaryV2",
    "InboxTaskItemV2",
    "MachineIdentityV2",
    "PrdDecisionItemV2",
    "PrdDocumentResponseV2",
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


class CatalogWorkflowV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool
    actor: str | None = None
    reason: str | None = None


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
