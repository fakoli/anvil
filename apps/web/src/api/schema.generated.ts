/* Generated from contracts/api-v2.openapi.json — do not edit manually. */

export const API_V2_DEFAULT_BASE_URL = "http://127.0.0.1:8780" as const;
export const API_V2_VERSION = "2.0" as const;

export interface ActionConfirmation {
  confirmed: true;
  duplicate_of?: string | null;
  preview_id: string;
  reason?: string | null;
  resolution?: "duplicate" | "cancelled" | "wont_do" | "obsolete" | "cannot_reproduce" | null;
}

export interface ActionOutcomeV2 {
  ok?: true;
}

export interface ActiveClaimSummaryV2 {
  branch?: string | null;
  claim_id: string;
  claimed_by: string;
  created_at: string;
  last_heartbeat_at: string;
  last_renewed_at?: string | null;
  latest_progress_phase?: string | null;
  lease_expires_at: string;
  local_task_id: string;
  prd_id: string;
  renewal_count: number;
  session_id?: string | null;
  task_id: string;
}

export interface ApiV2ErrorDetail {
  code: string;
  message: string;
}

export interface ApiV2ErrorEnvelope {
  error: ApiV2ErrorDetail;
  ok?: false;
}

export interface BundleCheckpointConfirmRequestV2 {
  confirmed: true;
  preview_id: string;
}

export interface BundleCheckpointOutcomeV2 {
  bundle_id: string;
  commit_sha?: string | null;
  ok?: true;
  pr_url?: string | null;
  recorded_at: string;
  recorded_by: string;
  status: string;
}

export interface BundleCheckpointPreviewRequestV2 {
  bundle_id?: string | null;
  commit_sha?: string | null;
  pr_url?: string | null;
}

export interface BundleClaimConfirmRequestV2 {
  confirmed: true;
  preview_id: string;
}

export interface BundleClaimOutcomeV2 {
  bundle_id: string;
  ok?: true;
}

export interface BundleClaimPreviewRequestV2 {
  bundle_id?: string | null;
}

export interface BundleCreateConfirmRequestV2 {
  confirmed: true;
  preview_id: string;
}

export interface BundleCreateOutcomeV2 {
  bundle: Record<string, unknown>;
  execution_plan: Record<string, unknown>;
  ok?: true;
}

export interface BundleCreatePreviewRequestV2 {
  bundle_id: string;
  coordinator?: string | null;
  max_rereviews?: number;
  max_reviews?: number;
  max_serial_stages?: number;
  max_tasks?: number;
  prd_id?: string;
  required_angles?: string[];
  task_ids: string[];
}

export interface BundlesResponseV2 {
  api_version?: "2.0";
  pagination: Record<string, unknown>;
  plans: Record<string, unknown>[];
  prd_id?: string | null;
  project_id: string;
  repository_id: string;
  truncated: boolean;
}

export interface CatalogResponseV2 {
  api_version?: "2.0";
  csrf_token?: string | null;
  machine: MachineIdentityV2;
  repositories: RepositorySummaryV2[];
  workflow: CatalogWorkflowV2;
}

export interface CatalogWorkflowV2 {
  actor?: string | null;
  enabled: boolean;
  reason?: string | null;
}

export interface ClaimRenewConfirmRequestV2 {
  confirmed: true;
  preview_id: string;
}

export interface ClaimRenewOutcomeV2 {
  claim_id: string;
  last_heartbeat_at: string;
  last_renewed_at?: string | null;
  lease_expires_at: string;
  ok?: true;
  progress_source: string;
  renewal_count: number;
  renewed: boolean;
}

export interface ClaimRenewPreviewRequestV2 {
  claim_id?: string | null;
  lease_minutes?: number | null;
}

export interface ClaimTelemetryV2 {
  claim_id: string;
  claimed_by: string;
  created_at: string;
  last_heartbeat_at: string;
  last_renewed_at?: string | null;
  latest_progress_phase?: string | null;
  lease_expires_at: string;
  renewal_count: number;
  session_id?: string | null;
}

export interface ConflictGroupItemV2 {
  active_task_ids?: string[];
  id: string;
  name: string;
  reason: string;
  task_ids: string[];
}

export interface ConflictsResponseV2 {
  active_claims?: ActiveClaimSummaryV2[];
  api_version?: "2.0";
  conflict_groups: ConflictGroupItemV2[];
  count: number;
  prd_id?: string | null;
  project_id: string;
  repository_id: string;
}

export interface ExecutionConfirmation {
  confirmed: true;
  preview_id: string;
}

export interface ExecutionContinuation {
  prior_run_id?: string | null;
  reason: string;
  state?: "unavailable" | "requires_preview" | "unknown";
}

export interface ExecutionOptions {
  model?: string | null;
  provider?: string | null;
  thinking?: string | null;
}

export interface ExecutionPreviewRequest {
  operation: "run" | "continue";
  options?: ExecutionOptions;
  prd_id: string;
  prior_inspection_id?: string | null;
  task_id: string;
  task_version: string;
  wall_seconds?: number;
}

export interface ExecutionPreviewResponseV2 {
  details: string[];
  inspection_id: string;
  operation: "run" | "continue" | "metadata";
  options?: ExecutionOptions;
  preview_id: string;
  requires_confirmation?: true;
  title: string;
}

export interface ExecutionStatusResponseV2 {
  acceptance?: "not_granted";
  continuation: ExecutionContinuation;
  dispatch_state?: "unconsumed" | "consumed" | "unknown";
  inspection_id: string;
  local_children_stopped?: boolean | null;
  operation: "run" | "continue" | "metadata";
  run_id?: string | null;
  state: "unconsumed" | "unknown" | "dispatched" | "running_or_interrupted" | "reconciliation_required" | "needs_review" | "failed_stopped" | "capabilities_ready";
  task_id?: string | null;
}

export interface FilesystemBrowseResponseV2 {
  api_version?: "2.0";
  current_already_open?: boolean;
  current_has_anvil_state?: boolean;
  current_path: string;
  current_project_id?: string | null;
  current_project_name?: string | null;
  entries?: FilesystemEntryV2[];
  entries_truncated?: boolean;
  parent_path?: string | null;
  roots?: FilesystemRootV2[];
}

export interface FilesystemEntryV2 {
  already_open?: boolean;
  has_anvil_state?: boolean;
  is_git_repo?: boolean;
  name: string;
  path: string;
  project_id?: string | null;
  project_name?: string | null;
}

export interface FilesystemRootV2 {
  label: string;
  path: string;
}

export interface FrontierEventV2 {
  api_version?: "2.0";
  observed_at: string;
  repositories: FrontierRepoStateV2[];
}

export interface FrontierRepoStateV2 {
  available: boolean;
  event_count?: number | null;
  frontier_sha256?: string | null;
  repository_id: string;
  size_bytes?: number | null;
  state_revision_tag?: string | null;
}

export interface GitDiffFileStatV2 {
  additions?: number | null;
  binary?: boolean;
  deletions?: number | null;
  path: string;
}

export interface GitDiffSummaryV2 {
  available: boolean;
  base_ref?: string | null;
  files?: GitDiffFileStatV2[];
  files_changed_count?: number;
  head_ref?: string | null;
  patch?: string;
  reason?: string | null;
  truncated?: boolean;
}

export interface GlobalSettingsResponseV2 {
  api_version?: "2.0";
  auto_expand?: boolean;
  auto_expand_threshold?: number;
  bedrock_profile?: string | null;
  bedrock_region?: string | null;
  config_digest: string;
  custom_api_key_env?: string | null;
  custom_base_url?: string | null;
  default_actor?: string | null;
  exists: boolean;
  llm_allow_api?: boolean;
  llm_model?: string | null;
  llm_provider?: "agent-sdk" | "codex" | "agy" | "harness" | "openai" | "anthropic" | "bedrock" | "custom" | null;
  llm_reasoning_effort?: "low" | "medium" | "high" | "xhigh" | "max";
  llm_tier?: "opus" | "sonnet" | "haiku" | null;
  score_ceiling?: number | null;
  writable: boolean;
}

export interface HarnessCapabilityV2 {
  available: boolean;
  billing_mode: "subscription" | "api_token";
  configured: boolean;
  id: "agent-sdk" | "codex" | "agy" | "anthropic" | "openai" | "bedrock" | "custom";
  label: string;
  recommended: boolean;
  status_detail: string;
  supports_reasoning_effort: boolean;
  supports_tiers: boolean;
}

export interface HarnessesResponseV2 {
  active_provider: string;
  api_version?: "2.0";
  harnesses: HarnessCapabilityV2[];
  llm_allow_api: boolean;
}

export interface HostDiagnosticsResponseV2 {
  anvil_version: string;
  api_version?: "2.0";
  enrolled_repositories: number;
  host_label: string;
  logs?: HostLogEntryV2[];
  logs_truncated?: boolean;
  machine: MachineIdentityV2;
  observed_at: string;
  schema_version: number;
  write_policy: HostWritePolicyV2;
}

export interface HostDirectoryResponseV2 {
  api_version?: "2.0";
  local: MachineIdentityV2;
  remote_hosts?: RemoteHostSummaryV2[];
  schema_id?: "anvil.api.v2.hosts";
}

export interface HostLogEntryV2 {
  action: string;
  actor?: string | null;
  level?: "info" | "warn" | "error";
  message: string;
  repository_id?: string | null;
  repository_label?: string | null;
  source: "controller" | "frontier" | "score_job";
  target?: string | null;
  timestamp: string;
}

export interface HostWritePolicyV2 {
  actor?: string | null;
  allow_writes: boolean;
  allowed_origins_count: number;
  mode: "read_only" | "read_write";
  read_only_repositories: number;
  writable_repositories: number;
}

export interface InboxDecisionItemV2 {
  decision_id: string;
  kind: string;
  location: string;
  prd_id: string;
  prd_ref?: string;
  project_id: string;
  repository_id: string;
  repository_label: string;
  suggested_resolution_field: string;
  text: string;
}

export interface InboxRepoErrorV2 {
  code: string;
  message: string;
  repository_id: string;
  repository_label: string;
}

export interface InboxResponseV2 {
  api_version?: "2.0";
  decisions: InboxDecisionItemV2[];
  observed_at: string;
  repository_errors: InboxRepoErrorV2[];
  summary: InboxSummaryV2;
  tasks: InboxTaskItemV2[];
}

export interface InboxSummaryV2 {
  decision_count: number;
  needs_review_count: number;
  repositories_failed: number;
  repositories_ok: number;
  repositories_total: number;
}

export interface InboxTaskItemV2 {
  actions: Record<string, unknown>[];
  has_evidence: boolean;
  prd_id: string;
  priority: string;
  project_id: string;
  repository_id: string;
  repository_label: string;
  revision: number;
  stored_task_id: string;
  task_id: string;
  title: string;
  updated_at: string;
}

export interface MachineIdentityV2 {
  id: string;
  kind?: "local";
  label: string;
}

export interface MergeCheckResponseV2 {
  api_version?: "2.0";
  available: boolean;
  base_reason?: string | null;
  base_ref?: string | null;
  behind_count?: number | null;
  branch?: string | null;
  conflict_probe?: string | null;
  has_conflicts?: boolean | null;
  ok: boolean;
  prd_id: string;
  reason?: string | null;
  remote_checked?: boolean;
  repository_id: string;
  siblings?: MergeCheckSiblingsV2;
  stored_task_id: string;
  task_id: string;
}

export interface MergeCheckSharedSurfaceHitV2 {
  files: string[];
  sibling_files: string[];
  surface: string;
}

export interface MergeCheckSiblingConflictV2 {
  branch: string;
  files: string[];
  tasks: MergeCheckSiblingHolderV2[];
}

export interface MergeCheckSiblingHolderV2 {
  claim_id: string;
  claimed_by: string;
  task_id: string;
}

export interface MergeCheckSiblingSkippedV2 {
  branch?: string | null;
  reason: string;
  tasks: MergeCheckSiblingHolderV2[];
}

export interface MergeCheckSiblingSurfaceV2 {
  branch: string;
  surfaces: MergeCheckSharedSurfaceHitV2[];
  tasks: MergeCheckSiblingHolderV2[];
}

export interface MergeCheckSiblingsV2 {
  conflicts?: MergeCheckSiblingConflictV2[];
  probed?: number;
  shared_surfaces?: MergeCheckSiblingSurfaceV2[];
  skipped?: MergeCheckSiblingSkippedV2[];
  surface_skipped?: MergeCheckSurfaceSkippedV2[];
  truncated?: boolean;
}

export interface MergeCheckSurfaceSkippedV2 {
  branch: string;
  reason: string;
}

export interface MetadataPreviewRequest {
  model?: string | null;
  provider?: string | null;
}

export interface PlanConfirmRequestV2 {
  confirmed: true;
  preview_id: string;
}

export interface PlanOutcomeV2 {
  bundle_plan?: Record<string, unknown> | null;
  conflict_groups: number;
  features: number;
  llm_generated?: number;
  llm_provider_used?: string | null;
  ok?: true;
  prd_id: string;
  promoted_to_drafted?: string[];
  pruned_feature_ids?: string[];
  pruned_task_ids?: string[];
  tasks: number;
  warning_count?: number;
  warnings?: string[];
}

export interface PlanPreviewRequestV2 {
  acknowledge_bundle_limits?: boolean;
  expected_prd_revision?: number | null;
  expected_source_digest?: string | null;
  model?: string | null;
  no_llm?: boolean;
  prd_id?: string | null;
  propose_bundles?: boolean;
  provider?: "agent-sdk" | "codex" | "agy" | "harness" | "openai" | "anthropic" | "bedrock" | "custom" | null;
  prune_force?: boolean;
  reasoning_effort?: "low" | "medium" | "high" | "xhigh" | "max" | null;
  use_llm?: boolean;
}

export interface PrdActionConfirmRequestV2 {
  confirmed: true;
  notes?: string | null;
  preview_id: string;
  resolution?: string | null;
}

export interface PrdActionPreviewRequestV2 {
  action: "review" | "approve" | "resolve_decision";
  decision_id?: string | null;
  expected_revision: number;
  expected_status?: "draft" | "reviewed" | "approved" | null;
  notes?: string | null;
  resolution?: string | null;
}

export interface PrdCreateConfirmRequestV2 {
  confirmed: true;
  preview_id: string;
}

export interface PrdCreatePreviewRequestV2 {
  markdown?: string | null;
  prd_id: string;
  summary?: string | null;
  title?: string | null;
}

export interface PrdDecisionItemV2 {
  context_paragraph: string;
  id: string;
  kind: string;
  location: string;
  prd_ref?: string;
  suggested_resolution_field: string;
  text: string;
}

export interface PrdDocumentResponseV2 {
  api_version?: "2.0";
  content_available: boolean;
  content_digest?: string | null;
  counts_by_kind: Record<string, number>;
  decisions: PrdDecisionItemV2[];
  is_default: boolean;
  markdown?: string | null;
  parse_warnings?: string[];
  prd_id: string;
  repository_id: string;
  revision: number;
  source_digest?: string | null;
  source_size_bytes?: number | null;
  status: string;
  title: string;
}

export interface PrdReviseRequestV2 {
  expected_revision: number;
  expected_source_digest?: string | null;
  markdown: string;
}

export interface PreviewResolutionV2 {
  id: string;
  label: string;
}

export interface PreviewResponseV2 {
  details: string[];
  preview_id: string;
  requires_confirmation?: true;
  requires_reason?: boolean;
  resolutions?: PreviewResolutionV2[];
  title: string;
}

export interface RemoteHostSummaryV2 {
  id: string;
  label: string;
  proxy_path: string;
}

export interface RepositoryCloseResponseV2 {
  action?: "closed";
  api_version?: "2.0";
  repository_id: string;
}

export interface RepositoryOpenRequestV2 {
  label?: string | null;
  root: string;
}

export interface RepositoryOpenResponseV2 {
  action: "opened" | "already_open";
  api_version?: "2.0";
  repository: RepositorySummaryV2;
}

export interface RepositorySnapshotResponseV2 {
  api_version?: "2.0";
  claim_telemetry?: Record<string, ClaimTelemetryV2>;
  machine: MachineIdentityV2;
  observed_at: string;
  repository: RepositorySummaryV2;
  snapshot: Record<string, unknown>;
  task_editability: Record<string, TaskEditabilityV2>;
  task_revisions: Record<string, number>;
  workflow: Record<string, unknown>;
}

export interface RepositorySummaryV2 {
  expected_schema_version: number;
  id: string;
  label: string;
  native_writer: boolean;
  project_id: string;
  removable?: boolean;
  source?: "config" | "web_ui" | "auto_prd";
  writable: boolean;
}

export interface ReviewTaskBlockedItemV2 {
  reason: string;
  task_id: string;
}

export interface ReviewTasksConfirmRequestV2 {
  confirmed: true;
  preview_id: string;
}

export interface ReviewTasksOutcomeV2 {
  all_prds?: boolean;
  blocked?: ReviewTaskBlockedItemV2[];
  ok?: true;
  prd_id?: string | null;
  prd_status_hint?: string | null;
  promoted_to_ready?: string[];
  promoted_to_reviewed?: string[];
}

export interface ReviewTasksPreviewRequestV2 {
  all_prds?: boolean;
  prd_id?: string | null;
  task_ids?: string[] | null;
}

export interface ScoreConfirmRequestV2 {
  confirmed: true;
  preview_id: string;
}

export interface ScoreExpansionCandidateV2 {
  complexity: number;
  depth: number;
  suggested_subtasks: number;
  task_id: string;
  title: string;
}

export interface ScoreJobListResponseV2 {
  api_version?: "2.0";
  jobs?: ScoreJobStatusV2[];
  repository_id: string;
}

export interface ScoreJobStatusV2 {
  all_prds?: boolean;
  api_version?: "2.0";
  error_code?: string | null;
  error_message?: string | null;
  expansion_queue?: ScoreExpansionCandidateV2[];
  finished_at?: string | null;
  job_id: string;
  model?: string | null;
  prd_id?: string | null;
  provider?: "agent-sdk" | "codex" | "agy" | "harness" | "openai" | "anthropic" | "bedrock" | "custom" | null;
  provider_used?: string | null;
  queued_at: string;
  reasoning_effort?: "low" | "medium" | "high" | "xhigh" | "max" | null;
  repository_id: string;
  rescore?: boolean;
  scored_count?: number;
  scored_task_ids?: string[];
  started_at?: string | null;
  state: "queued" | "running" | "succeeded" | "failed";
  task_id?: string | null;
  use_llm?: boolean;
}

export interface ScorePreviewRequestV2 {
  all_prds?: boolean;
  model?: string | null;
  prd_id?: string | null;
  provider?: "agent-sdk" | "codex" | "agy" | "harness" | "openai" | "anthropic" | "bedrock" | "custom" | null;
  reasoning_effort?: "low" | "medium" | "high" | "xhigh" | "max" | null;
  rescore?: boolean;
  task_id?: string | null;
  use_llm?: boolean;
}

export interface SettingsConfirmRequestV2 {
  confirmed: true;
  preview_id: string;
}

export interface SettingsPreviewResponseV2 {
  actor: string;
  api_version?: "2.0";
  diff_keys: string[];
  expected_config_digest: string;
  expires_at: string;
  preview_id: string;
  requires_confirmation?: true;
  summary: string;
}

export interface SettingsUpdateOutcomeV2 {
  api_version?: "2.0";
  settings: GlobalSettingsResponseV2;
  updated_keys: string[];
}

export interface SettingsUpdatePreviewRequestV2 {
  auto_expand?: boolean | null;
  auto_expand_threshold?: number | null;
  bedrock_profile?: string | null;
  bedrock_region?: string | null;
  clear_fields?: ("llm_provider" | "llm_model" | "llm_tier" | "score_ceiling" | "default_actor" | "bedrock_region" | "bedrock_profile" | "custom_base_url" | "custom_api_key_env")[];
  custom_api_key_env?: string | null;
  custom_base_url?: string | null;
  default_actor?: string | null;
  expected_config_digest?: string | null;
  llm_allow_api?: boolean | null;
  llm_model?: string | null;
  llm_provider?: "agent-sdk" | "codex" | "agy" | "harness" | "openai" | "anthropic" | "bedrock" | "custom" | null;
  llm_reasoning_effort?: "low" | "medium" | "high" | "xhigh" | "max" | null;
  llm_tier?: "opus" | "sonnet" | "haiku" | null;
  score_ceiling?: number | null;
}

export interface TaskActionPreviewRequestV2 {
  action: "ready" | "backlog" | "start" | "block" | "resume" | "approve" | "reject" | "close" | "claim" | "release";
  snapshot_digest?: string | null;
  task_version: string;
}

export interface TaskEditabilityV2 {
  editable: boolean;
  reason?: string | null;
}

export interface TaskInspectionResponseV2 {
  actions: Record<string, unknown>[];
  api_version?: "2.0";
  attempt_view: Record<string, unknown>;
  claim_telemetry?: ClaimTelemetryV2 | null;
  editability_reason?: string | null;
  editable: boolean;
  evidence?: Record<string, unknown> | null;
  evidence_preflight: Record<string, unknown>;
  execution: Record<string, unknown>;
  git_diff: GitDiffSummaryV2;
  prd_id: string;
  repository_id: string;
  reviews: Record<string, unknown>[];
  revision: number;
  stored_task_id: string;
  task: Record<string, unknown>;
  task_id: string;
}

export interface TaskLockOutcomeV2 {
  action: "claim" | "release";
  claim_id: string;
  ok?: true;
}

export interface TaskReviseRequestV2 {
  acceptance_criteria?: string[] | null;
  description?: string | null;
  expected_revision: number;
  expected_status: string;
  expected_updated_at: string;
  likely_files?: string[] | null;
  note?: string | null;
  priority?: "critical" | "high" | "medium" | "low" | null;
  title?: string | null;
  verification_commands?: string[] | null;
}

export type ConfirmTaskActionOutcomeV2 = ActionOutcomeV2 | TaskLockOutcomeV2;
