//! Typed request and response models matching `contracts/api-v2.openapi.json`.

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::collections::BTreeMap;

/// Frozen API v2 version constant.
pub const API_V2_VERSION: &str = "2.0";

fn default_api_version() -> String {
    API_V2_VERSION.to_string()
}

fn default_machine_kind() -> String {
    "local".to_string()
}

fn default_true() -> bool {
    true
}

fn default_continuation_state() -> ContinuationState {
    ContinuationState::Unavailable
}

fn default_dispatch_state() -> DispatchState {
    DispatchState::Unknown
}

fn default_acceptance() -> String {
    "not_granted".to_string()
}

fn default_repo_source() -> String {
    "config".to_string()
}

fn default_close_action() -> String {
    "closed".to_string()
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ApiV2ErrorDetail {
    pub code: String,
    pub message: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ApiV2ErrorEnvelope {
    #[serde(default)]
    pub ok: bool,
    pub error: ApiV2ErrorDetail,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MachineIdentityV2 {
    pub id: String,
    pub label: String,
    #[serde(default = "default_machine_kind")]
    pub kind: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RepositorySummaryV2 {
    pub id: String,
    pub label: String,
    pub project_id: String,
    pub expected_schema_version: u64,
    pub writable: bool,
    pub native_writer: bool,
    #[serde(default = "default_repo_source")]
    pub source: String,
    #[serde(default)]
    pub removable: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FilesystemRootV2 {
    pub label: String,
    pub path: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FilesystemEntryV2 {
    pub name: String,
    pub path: String,
    #[serde(default)]
    pub is_git_repo: bool,
    #[serde(default)]
    pub has_anvil_state: bool,
    #[serde(default)]
    pub project_id: Option<String>,
    #[serde(default)]
    pub project_name: Option<String>,
    #[serde(default)]
    pub already_open: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FilesystemBrowseResponseV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub current_path: String,
    #[serde(default)]
    pub parent_path: Option<String>,
    #[serde(default)]
    pub current_has_anvil_state: bool,
    #[serde(default)]
    pub current_project_id: Option<String>,
    #[serde(default)]
    pub current_project_name: Option<String>,
    #[serde(default)]
    pub current_already_open: bool,
    #[serde(default)]
    pub roots: Vec<FilesystemRootV2>,
    #[serde(default)]
    pub entries: Vec<FilesystemEntryV2>,
    #[serde(default)]
    pub entries_truncated: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RepositoryOpenRequestV2 {
    pub root: String,
    #[serde(default)]
    pub label: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RepositoryOpenResponseV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub action: String,
    pub repository: RepositorySummaryV2,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RepositoryCloseResponseV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    #[serde(default = "default_close_action")]
    pub action: String,
    pub repository_id: String,
}

fn default_hosts_schema_id() -> String {
    "anvil.api.v2.hosts".to_string()
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RemoteHostSummaryV2 {
    pub id: String,
    pub label: String,
    pub proxy_path: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HostDirectoryResponseV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    #[serde(default = "default_hosts_schema_id")]
    pub schema_id: String,
    pub local: MachineIdentityV2,
    #[serde(default)]
    pub remote_hosts: Vec<RemoteHostSummaryV2>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CatalogWorkflowV2 {
    pub enabled: bool,
    pub actor: Option<String>,
    pub reason: Option<String>,
}

#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CatalogResponseV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub machine: MachineIdentityV2,
    pub repositories: Vec<RepositorySummaryV2>,
    pub workflow: CatalogWorkflowV2,
    pub csrf_token: Option<String>,
}

impl std::fmt::Debug for CatalogResponseV2 {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("CatalogResponseV2")
            .field("api_version", &self.api_version)
            .field("machine", &self.machine)
            .field("repositories", &self.repositories)
            .field("workflow", &self.workflow)
            .field(
                "csrf_token",
                &self.csrf_token.as_ref().map(|_| "[REDACTED]"),
            )
            .finish()
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InboxTaskItemV2 {
    pub repository_id: String,
    pub repository_label: String,
    pub project_id: String,
    pub prd_id: String,
    pub task_id: String,
    pub stored_task_id: String,
    pub title: String,
    pub priority: String,
    pub updated_at: String,
    pub revision: u64,
    pub has_evidence: bool,
    pub actions: Vec<Map<String, Value>>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InboxDecisionItemV2 {
    pub repository_id: String,
    pub repository_label: String,
    pub project_id: String,
    pub prd_id: String,
    pub decision_id: String,
    pub kind: String,
    pub location: String,
    pub text: String,
    pub suggested_resolution_field: String,
    #[serde(default)]
    pub prd_ref: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InboxRepoErrorV2 {
    pub repository_id: String,
    pub repository_label: String,
    pub code: String,
    pub message: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InboxSummaryV2 {
    pub repositories_total: u64,
    pub repositories_ok: u64,
    pub repositories_failed: u64,
    pub needs_review_count: u64,
    pub decision_count: u64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InboxResponseV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub observed_at: String,
    pub tasks: Vec<InboxTaskItemV2>,
    pub decisions: Vec<InboxDecisionItemV2>,
    pub repository_errors: Vec<InboxRepoErrorV2>,
    pub summary: InboxSummaryV2,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ClaimTelemetryV2 {
    pub claim_id: String,
    pub claimed_by: String,
    #[serde(default)]
    pub session_id: Option<String>,
    pub created_at: String,
    pub lease_expires_at: String,
    pub last_heartbeat_at: String,
    pub renewal_count: u64,
    #[serde(default)]
    pub last_renewed_at: Option<String>,
    #[serde(default)]
    pub latest_progress_phase: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TaskEditabilityV2 {
    pub editable: bool,
    pub reason: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RepositorySnapshotResponseV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub observed_at: String,
    pub machine: MachineIdentityV2,
    pub repository: RepositorySummaryV2,
    pub snapshot: Map<String, Value>,
    pub task_revisions: BTreeMap<String, u64>,
    pub task_editability: BTreeMap<String, TaskEditabilityV2>,
    #[serde(default)]
    pub claim_telemetry: BTreeMap<String, ClaimTelemetryV2>,
    pub workflow: Map<String, Value>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct GitDiffFileStatV2 {
    pub path: String,
    pub additions: Option<u64>,
    pub deletions: Option<u64>,
    #[serde(default)]
    pub binary: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct GitDiffSummaryV2 {
    pub available: bool,
    pub base_ref: Option<String>,
    pub head_ref: Option<String>,
    #[serde(default)]
    pub files_changed_count: u64,
    #[serde(default)]
    pub files: Vec<GitDiffFileStatV2>,
    #[serde(default)]
    pub patch: String,
    #[serde(default)]
    pub truncated: bool,
    pub reason: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TaskInspectionResponseV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub repository_id: String,
    pub prd_id: String,
    pub task_id: String,
    pub stored_task_id: String,
    pub revision: u64,
    pub editable: bool,
    pub editability_reason: Option<String>,
    pub task: Map<String, Value>,
    pub actions: Vec<Map<String, Value>>,
    pub execution: Map<String, Value>,
    pub evidence: Option<Map<String, Value>>,
    pub attempt_view: Map<String, Value>,
    pub evidence_preflight: Map<String, Value>,
    pub reviews: Vec<Map<String, Value>>,
    pub git_diff: GitDiffSummaryV2,
    #[serde(default)]
    pub claim_telemetry: Option<ClaimTelemetryV2>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PrdDecisionItemV2 {
    pub id: String,
    pub kind: String,
    pub location: String,
    pub text: String,
    pub context_paragraph: String,
    pub suggested_resolution_field: String,
    #[serde(default)]
    pub prd_ref: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PrdDocumentResponseV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub repository_id: String,
    pub prd_id: String,
    pub title: String,
    pub status: String,
    pub revision: u64,
    pub is_default: bool,
    pub content_available: bool,
    pub source_digest: Option<String>,
    pub content_digest: Option<String>,
    pub source_size_bytes: Option<u64>,
    pub markdown: Option<String>,
    pub decisions: Vec<PrdDecisionItemV2>,
    pub counts_by_kind: BTreeMap<String, u64>,
    #[serde(default)]
    pub parse_warnings: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BundlesResponseV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub repository_id: String,
    pub project_id: String,
    pub prd_id: Option<String>,
    pub plans: Vec<Map<String, Value>>,
    pub truncated: bool,
    pub pagination: Map<String, Value>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FrontierRepoStateV2 {
    pub repository_id: String,
    pub available: bool,
    pub event_count: Option<u64>,
    pub frontier_sha256: Option<String>,
    pub size_bytes: Option<u64>,
    #[serde(default)]
    pub state_revision_tag: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FrontierEventV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub observed_at: String,
    pub repositories: Vec<FrontierRepoStateV2>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TaskPriority {
    Critical,
    High,
    Medium,
    Low,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TaskReviseRequestV2 {
    pub expected_revision: u64,
    pub expected_status: String,
    pub expected_updated_at: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub priority: Option<TaskPriority>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub acceptance_criteria: Option<Vec<String>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub verification_commands: Option<Vec<String>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub likely_files: Option<Vec<String>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub note: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PrdReviseRequestV2 {
    pub expected_revision: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub expected_source_digest: Option<String>,
    pub markdown: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TaskActionKind {
    Ready,
    Backlog,
    Start,
    Block,
    Resume,
    Approve,
    Reject,
    Close,
    Claim,
    Release,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TaskActionPreviewRequestV2 {
    pub action: TaskActionKind,
    pub task_version: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub snapshot_digest: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PreviewResolutionV2 {
    pub id: String,
    pub label: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PreviewResponseV2 {
    pub preview_id: String,
    pub title: String,
    pub details: Vec<String>,
    #[serde(default = "default_true")]
    pub requires_confirmation: bool,
    #[serde(default)]
    pub requires_reason: bool,
    #[serde(default)]
    pub resolutions: Option<Vec<PreviewResolutionV2>>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CloseResolution {
    Duplicate,
    Cancelled,
    WontDo,
    Obsolete,
    CannotReproduce,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ActionConfirmation {
    pub preview_id: String,
    pub confirmed: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub resolution: Option<CloseResolution>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub duplicate_of: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ActionOutcomeV2 {
    #[serde(default = "default_true")]
    pub ok: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TaskLockActionKind {
    Claim,
    Release,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TaskLockOutcomeV2 {
    #[serde(default = "default_true")]
    pub ok: bool,
    pub action: TaskLockActionKind,
    pub claim_id: String,
}

/// Union outcome returned by `POST /api/v2/repositories/{id}/tasks/{prd}/{task}/confirm`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(untagged)]
pub enum ConfirmTaskActionOutcomeV2 {
    Lock(TaskLockOutcomeV2),
    Action(ActionOutcomeV2),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PrdActionKind {
    Review,
    Approve,
    ResolveDecision,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PrdStatusFilter {
    Draft,
    Reviewed,
    Approved,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PrdActionPreviewRequestV2 {
    pub action: PrdActionKind,
    pub expected_revision: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub expected_status: Option<PrdStatusFilter>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub decision_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub resolution: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub notes: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PrdActionConfirmRequestV2 {
    pub preview_id: String,
    pub confirmed: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub notes: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub resolution: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BundleClaimPreviewRequestV2 {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bundle_id: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BundleClaimConfirmRequestV2 {
    pub preview_id: String,
    pub confirmed: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BundleClaimOutcomeV2 {
    #[serde(default = "default_true")]
    pub ok: bool,
    pub bundle_id: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExecutionOptions {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub provider: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub thinking: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ExecutionPreviewOperation {
    Run,
    Continue,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExecutionPreviewRequest {
    pub operation: ExecutionPreviewOperation,
    pub prd_id: String,
    pub task_id: String,
    pub task_version: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub prior_inspection_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub options: Option<ExecutionOptions>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub wall_seconds: Option<u64>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ExecutionOperation {
    Run,
    Continue,
    Metadata,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExecutionPreviewResponseV2 {
    pub preview_id: String,
    pub inspection_id: String,
    pub operation: ExecutionOperation,
    pub title: String,
    pub details: Vec<String>,
    #[serde(default)]
    pub options: Option<ExecutionOptions>,
    #[serde(default = "default_true")]
    pub requires_confirmation: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExecutionConfirmation {
    pub preview_id: String,
    pub confirmed: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ContinuationState {
    Unavailable,
    RequiresPreview,
    Unknown,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExecutionContinuation {
    #[serde(default = "default_continuation_state")]
    pub state: ContinuationState,
    pub reason: String,
    pub prior_run_id: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DispatchState {
    Unconsumed,
    Consumed,
    Unknown,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ExecutionRunState {
    Unconsumed,
    Unknown,
    Dispatched,
    RunningOrInterrupted,
    ReconciliationRequired,
    NeedsReview,
    FailedStopped,
    CapabilitiesReady,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExecutionStatusResponseV2 {
    pub inspection_id: String,
    pub operation: ExecutionOperation,
    pub state: ExecutionRunState,
    #[serde(default = "default_dispatch_state")]
    pub dispatch_state: DispatchState,
    pub run_id: Option<String>,
    pub task_id: Option<String>,
    #[serde(default)]
    pub local_children_stopped: Option<bool>,
    #[serde(default = "default_acceptance")]
    pub acceptance: String,
    pub continuation: ExecutionContinuation,
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MetadataPreviewRequest {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub provider: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum LlmProviderNameV2 {
    AgentSdk,
    Codex,
    Agy,
    Harness,
    Openai,
    Anthropic,
    Bedrock,
    Custom,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum LlmTierNameV2 {
    Opus,
    Sonnet,
    Haiku,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum LlmReasoningEffortV2 {
    Low,
    Medium,
    High,
    Xhigh,
    Max,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ClearableSettingFieldV2 {
    LlmProvider,
    LlmModel,
    LlmTier,
    ScoreCeiling,
    DefaultActor,
    BedrockRegion,
    BedrockProfile,
    CustomBaseUrl,
    CustomApiKeyEnv,
}

fn default_true_bool() -> bool {
    true
}

fn default_expand_threshold() -> u64 {
    4
}

fn default_reasoning_effort() -> LlmReasoningEffortV2 {
    LlmReasoningEffortV2::Medium
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct GlobalSettingsResponseV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub exists: bool,
    pub writable: bool,
    #[serde(default)]
    pub llm_provider: Option<LlmProviderNameV2>,
    #[serde(default)]
    pub llm_allow_api: bool,
    #[serde(default)]
    pub llm_model: Option<String>,
    #[serde(default)]
    pub llm_tier: Option<LlmTierNameV2>,
    #[serde(default = "default_reasoning_effort")]
    pub llm_reasoning_effort: LlmReasoningEffortV2,
    #[serde(default = "default_true_bool")]
    pub auto_expand: bool,
    #[serde(default = "default_expand_threshold")]
    pub auto_expand_threshold: u64,
    #[serde(default)]
    pub score_ceiling: Option<u64>,
    #[serde(default)]
    pub default_actor: Option<String>,
    #[serde(default)]
    pub bedrock_region: Option<String>,
    #[serde(default)]
    pub bedrock_profile: Option<String>,
    #[serde(default)]
    pub custom_base_url: Option<String>,
    #[serde(default)]
    pub custom_api_key_env: Option<String>,
    pub config_digest: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SettingsUpdatePreviewRequestV2 {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub llm_provider: Option<LlmProviderNameV2>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub llm_allow_api: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub llm_model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub llm_tier: Option<LlmTierNameV2>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub llm_reasoning_effort: Option<LlmReasoningEffortV2>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub auto_expand: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub auto_expand_threshold: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub score_ceiling: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub default_actor: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bedrock_region: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bedrock_profile: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub custom_base_url: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub custom_api_key_env: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub clear_fields: Vec<ClearableSettingFieldV2>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub expected_config_digest: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SettingsPreviewResponseV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub preview_id: String,
    pub expires_at: String,
    pub actor: String,
    #[serde(default = "default_true_bool")]
    pub requires_confirmation: bool,
    pub summary: String,
    pub diff_keys: Vec<String>,
    pub expected_config_digest: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SettingsConfirmRequestV2 {
    pub preview_id: String,
    pub confirmed: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SettingsUpdateOutcomeV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub updated_keys: Vec<String>,
    pub settings: GlobalSettingsResponseV2,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum HarnessBillingModeV2 {
    Subscription,
    ApiToken,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum HarnessIdV2 {
    AgentSdk,
    Codex,
    Agy,
    Anthropic,
    Openai,
    Bedrock,
    Custom,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HarnessCapabilityV2 {
    pub id: HarnessIdV2,
    pub label: String,
    pub billing_mode: HarnessBillingModeV2,
    pub recommended: bool,
    pub available: bool,
    pub configured: bool,
    pub status_detail: String,
    pub supports_reasoning_effort: bool,
    pub supports_tiers: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HarnessesResponseV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub active_provider: String,
    pub llm_allow_api: bool,
    pub harnesses: Vec<HarnessCapabilityV2>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ConflictGroupItemV2 {
    pub id: String,
    pub name: String,
    pub task_ids: Vec<String>,
    pub reason: String,
    #[serde(default)]
    pub active_task_ids: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ActiveClaimSummaryV2 {
    pub claim_id: String,
    pub task_id: String,
    pub prd_id: String,
    pub local_task_id: String,
    pub claimed_by: String,
    #[serde(default)]
    pub session_id: Option<String>,
    #[serde(default)]
    pub branch: Option<String>,
    pub created_at: String,
    pub lease_expires_at: String,
    pub last_heartbeat_at: String,
    pub renewal_count: u64,
    #[serde(default)]
    pub last_renewed_at: Option<String>,
    #[serde(default)]
    pub latest_progress_phase: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ConflictsResponseV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub repository_id: String,
    pub project_id: String,
    #[serde(default)]
    pub prd_id: Option<String>,
    pub conflict_groups: Vec<ConflictGroupItemV2>,
    pub count: u64,
    #[serde(default)]
    pub active_claims: Vec<ActiveClaimSummaryV2>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MergeCheckSiblingHolderV2 {
    pub task_id: String,
    pub claim_id: String,
    pub claimed_by: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MergeCheckSiblingConflictV2 {
    pub branch: String,
    pub tasks: Vec<MergeCheckSiblingHolderV2>,
    pub files: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MergeCheckSharedSurfaceHitV2 {
    pub surface: String,
    pub files: Vec<String>,
    pub sibling_files: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MergeCheckSiblingSurfaceV2 {
    pub branch: String,
    pub tasks: Vec<MergeCheckSiblingHolderV2>,
    pub surfaces: Vec<MergeCheckSharedSurfaceHitV2>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MergeCheckSiblingSkippedV2 {
    #[serde(default)]
    pub branch: Option<String>,
    pub tasks: Vec<MergeCheckSiblingHolderV2>,
    pub reason: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MergeCheckSurfaceSkippedV2 {
    pub branch: String,
    pub reason: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MergeCheckSiblingsV2 {
    #[serde(default)]
    pub probed: u64,
    #[serde(default)]
    pub truncated: bool,
    #[serde(default)]
    pub conflicts: Vec<MergeCheckSiblingConflictV2>,
    #[serde(default)]
    pub skipped: Vec<MergeCheckSiblingSkippedV2>,
    #[serde(default)]
    pub shared_surfaces: Vec<MergeCheckSiblingSurfaceV2>,
    #[serde(default)]
    pub surface_skipped: Vec<MergeCheckSurfaceSkippedV2>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MergeCheckResponseV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub repository_id: String,
    pub prd_id: String,
    pub task_id: String,
    pub stored_task_id: String,
    pub available: bool,
    pub ok: bool,
    #[serde(default)]
    pub branch: Option<String>,
    #[serde(default)]
    pub base_ref: Option<String>,
    #[serde(default)]
    pub remote_checked: bool,
    #[serde(default)]
    pub base_reason: Option<String>,
    #[serde(default)]
    pub behind_count: Option<u64>,
    #[serde(default)]
    pub has_conflicts: Option<bool>,
    #[serde(default)]
    pub conflict_probe: Option<String>,
    #[serde(default)]
    pub reason: Option<String>,
    #[serde(default)]
    pub siblings: MergeCheckSiblingsV2,
}

#[derive(Debug, Clone, PartialEq, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ClaimRenewPreviewRequestV2 {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub claim_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub lease_minutes: Option<f64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ClaimRenewConfirmRequestV2 {
    pub preview_id: String,
    pub confirmed: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ClaimRenewOutcomeV2 {
    #[serde(default = "default_true")]
    pub ok: bool,
    pub claim_id: String,
    pub renewed: bool,
    pub progress_source: String,
    pub lease_expires_at: String,
    pub last_heartbeat_at: String,
    pub renewal_count: u64,
    #[serde(default)]
    pub last_renewed_at: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PrdCreatePreviewRequestV2 {
    pub prd_id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub summary: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub markdown: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PrdCreateConfirmRequestV2 {
    pub preview_id: String,
    pub confirmed: bool,
}

fn default_prd_id() -> String {
    "default".to_string()
}

fn default_max_tasks() -> u64 {
    12
}

fn default_max_serial_stages() -> u64 {
    6
}

fn default_max_reviews() -> u64 {
    3
}

fn default_max_rereviews() -> u64 {
    1
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ScorePreviewRequestV2 {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub prd_id: Option<String>,
    #[serde(default)]
    pub all_prds: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub task_id: Option<String>,
    #[serde(default)]
    pub rescore: bool,
    #[serde(default)]
    pub use_llm: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub provider: Option<LlmProviderNameV2>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reasoning_effort: Option<LlmReasoningEffortV2>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ScoreConfirmRequestV2 {
    pub preview_id: String,
    pub confirmed: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ScoreExpansionCandidateV2 {
    pub task_id: String,
    pub title: String,
    pub complexity: u64,
    pub suggested_subtasks: u64,
    pub depth: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ScoreJobStateV2 {
    Queued,
    Running,
    Succeeded,
    Failed,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ScoreJobStatusV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub job_id: String,
    pub repository_id: String,
    pub state: ScoreJobStateV2,
    #[serde(default)]
    pub prd_id: Option<String>,
    #[serde(default)]
    pub all_prds: bool,
    #[serde(default)]
    pub task_id: Option<String>,
    #[serde(default)]
    pub rescore: bool,
    #[serde(default)]
    pub use_llm: bool,
    #[serde(default)]
    pub provider: Option<LlmProviderNameV2>,
    #[serde(default)]
    pub model: Option<String>,
    #[serde(default)]
    pub reasoning_effort: Option<LlmReasoningEffortV2>,
    pub queued_at: String,
    #[serde(default)]
    pub started_at: Option<String>,
    #[serde(default)]
    pub finished_at: Option<String>,
    #[serde(default)]
    pub scored_count: u64,
    #[serde(default)]
    pub scored_task_ids: Vec<String>,
    #[serde(default)]
    pub provider_used: Option<String>,
    #[serde(default)]
    pub expansion_queue: Vec<ScoreExpansionCandidateV2>,
    #[serde(default)]
    pub error_code: Option<String>,
    #[serde(default)]
    pub error_message: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ScoreJobListResponseV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub repository_id: String,
    #[serde(default)]
    pub jobs: Vec<ScoreJobStatusV2>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlanPreviewRequestV2 {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub prd_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub expected_prd_revision: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub expected_source_digest: Option<String>,
    #[serde(default)]
    pub use_llm: bool,
    #[serde(default = "default_true")]
    pub no_llm: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub provider: Option<LlmProviderNameV2>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reasoning_effort: Option<LlmReasoningEffortV2>,
    #[serde(default)]
    pub prune_force: bool,
    #[serde(default)]
    pub propose_bundles: bool,
    #[serde(default)]
    pub acknowledge_bundle_limits: bool,
}

impl Default for PlanPreviewRequestV2 {
    fn default() -> Self {
        Self {
            prd_id: None,
            expected_prd_revision: None,
            expected_source_digest: None,
            use_llm: false,
            no_llm: true,
            provider: None,
            model: None,
            reasoning_effort: None,
            prune_force: false,
            propose_bundles: false,
            acknowledge_bundle_limits: false,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlanConfirmRequestV2 {
    pub preview_id: String,
    pub confirmed: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlanOutcomeV2 {
    #[serde(default = "default_true")]
    pub ok: bool,
    pub prd_id: String,
    pub features: u64,
    pub tasks: u64,
    #[serde(default)]
    pub promoted_to_drafted: Vec<String>,
    pub conflict_groups: u64,
    #[serde(default)]
    pub pruned_task_ids: Vec<String>,
    #[serde(default)]
    pub pruned_feature_ids: Vec<String>,
    #[serde(default)]
    pub warnings: Vec<String>,
    #[serde(default)]
    pub warning_count: u64,
    #[serde(default)]
    pub llm_generated: u64,
    #[serde(default)]
    pub llm_provider_used: Option<String>,
    #[serde(default)]
    pub bundle_plan: Option<Map<String, Value>>,
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReviewTasksPreviewRequestV2 {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub prd_id: Option<String>,
    #[serde(default)]
    pub all_prds: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub task_ids: Option<Vec<String>>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReviewTasksConfirmRequestV2 {
    pub preview_id: String,
    pub confirmed: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReviewTaskBlockedItemV2 {
    pub task_id: String,
    pub reason: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReviewTasksOutcomeV2 {
    #[serde(default = "default_true")]
    pub ok: bool,
    #[serde(default)]
    pub prd_id: Option<String>,
    #[serde(default)]
    pub all_prds: bool,
    #[serde(default)]
    pub promoted_to_reviewed: Vec<String>,
    #[serde(default)]
    pub promoted_to_ready: Vec<String>,
    #[serde(default)]
    pub blocked: Vec<ReviewTaskBlockedItemV2>,
    #[serde(default)]
    pub prd_status_hint: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BundleCreatePreviewRequestV2 {
    pub bundle_id: String,
    #[serde(default = "default_prd_id")]
    pub prd_id: String,
    pub task_ids: Vec<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub coordinator: Option<String>,
    #[serde(default = "default_max_tasks")]
    pub max_tasks: u64,
    #[serde(default = "default_max_serial_stages")]
    pub max_serial_stages: u64,
    #[serde(default = "default_max_reviews")]
    pub max_reviews: u64,
    #[serde(default = "default_max_rereviews")]
    pub max_rereviews: u64,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub required_angles: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BundleCreateConfirmRequestV2 {
    pub preview_id: String,
    pub confirmed: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BundleCreateOutcomeV2 {
    #[serde(default = "default_true")]
    pub ok: bool,
    pub bundle: Map<String, Value>,
    pub execution_plan: Map<String, Value>,
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BundleCheckpointPreviewRequestV2 {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bundle_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub commit_sha: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pr_url: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BundleCheckpointConfirmRequestV2 {
    pub preview_id: String,
    pub confirmed: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BundleCheckpointOutcomeV2 {
    #[serde(default = "default_true")]
    pub ok: bool,
    pub bundle_id: String,
    #[serde(default)]
    pub commit_sha: Option<String>,
    #[serde(default)]
    pub pr_url: Option<String>,
    pub recorded_at: String,
    pub recorded_by: String,
    pub status: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum HostWriteModeV2 {
    ReadOnly,
    ReadWrite,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HostWritePolicyV2 {
    pub allow_writes: bool,
    #[serde(default)]
    pub actor: Option<String>,
    pub mode: HostWriteModeV2,
    pub writable_repositories: u64,
    pub read_only_repositories: u64,
    pub allowed_origins_count: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum HostLogSourceV2 {
    Controller,
    Frontier,
    ScoreJob,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum HostLogLevelV2 {
    #[default]
    Info,
    Warn,
    Error,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HostLogEntryV2 {
    pub timestamp: String,
    pub source: HostLogSourceV2,
    #[serde(default)]
    pub level: HostLogLevelV2,
    pub action: String,
    #[serde(default)]
    pub repository_id: Option<String>,
    #[serde(default)]
    pub repository_label: Option<String>,
    #[serde(default)]
    pub actor: Option<String>,
    #[serde(default)]
    pub target: Option<String>,
    pub message: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HostDiagnosticsResponseV2 {
    #[serde(default = "default_api_version")]
    pub api_version: String,
    pub observed_at: String,
    pub machine: MachineIdentityV2,
    pub host_label: String,
    pub anvil_version: String,
    pub schema_version: u64,
    pub enrolled_repositories: u64,
    pub write_policy: HostWritePolicyV2,
    #[serde(default)]
    pub logs: Vec<HostLogEntryV2>,
    #[serde(default)]
    pub logs_truncated: bool,
}
