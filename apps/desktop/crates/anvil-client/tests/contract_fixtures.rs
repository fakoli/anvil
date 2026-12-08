use anvil_client::types::*;
use serde_json::{json, Value};
use std::path::PathBuf;

fn load_openapi_doc() -> Value {
    let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let contract_path = manifest_dir
        .ancestors()
        .nth(4)
        .expect("repo root")
        .join("contracts/api-v2.openapi.json");
    let raw = std::fs::read_to_string(&contract_path).expect("read OpenAPI contract");
    serde_json::from_str(&raw).expect("parse OpenAPI JSON")
}

#[test]
fn openapi_contract_contains_all_typed_schemas() {
    let doc = load_openapi_doc();
    let schemas = doc["components"]["schemas"]
        .as_object()
        .expect("schemas object");

    let expected_schemas = [
        "ActionConfirmation",
        "ActionOutcomeV2",
        "ActiveClaimSummaryV2",
        "ApiV2ErrorDetail",
        "ApiV2ErrorEnvelope",
        "BundleCheckpointConfirmRequestV2",
        "BundleCheckpointOutcomeV2",
        "BundleCheckpointPreviewRequestV2",
        "BundleClaimConfirmRequestV2",
        "BundleClaimOutcomeV2",
        "BundleClaimPreviewRequestV2",
        "BundleCreateConfirmRequestV2",
        "BundleCreateOutcomeV2",
        "BundleCreatePreviewRequestV2",
        "BundlesResponseV2",
        "CatalogResponseV2",
        "CatalogWorkflowV2",
        "ClaimRenewConfirmRequestV2",
        "ClaimRenewOutcomeV2",
        "ClaimRenewPreviewRequestV2",
        "ClaimTelemetryV2",
        "ConflictGroupItemV2",
        "ConflictsResponseV2",
        "ExecutionConfirmation",
        "ExecutionContinuation",
        "ExecutionOptions",
        "ExecutionPreviewRequest",
        "ExecutionPreviewResponseV2",
        "ExecutionStatusResponseV2",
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
        "MetadataPreviewRequest",
        "PlanConfirmRequestV2",
        "PlanOutcomeV2",
        "PlanPreviewRequestV2",
        "PrdActionConfirmRequestV2",
        "PrdActionPreviewRequestV2",
        "PrdCreateConfirmRequestV2",
        "PrdCreatePreviewRequestV2",
        "PrdDecisionItemV2",
        "PrdDocumentResponseV2",
        "PrdReviseRequestV2",
        "PreviewResolutionV2",
        "PreviewResponseV2",
        "RemoteHostSummaryV2",
        "RepositoryCloseResponseV2",
        "RepositoryOpenRequestV2",
        "RepositoryOpenResponseV2",
        "RepositorySnapshotResponseV2",
        "RepositorySummaryV2",
        "ReviewTaskBlockedItemV2",
        "ReviewTasksConfirmRequestV2",
        "ReviewTasksOutcomeV2",
        "ReviewTasksPreviewRequestV2",
        "ScoreConfirmRequestV2",
        "ScoreExpansionCandidateV2",
        "ScoreJobListResponseV2",
        "ScoreJobStatusV2",
        "ScorePreviewRequestV2",
        "SettingsConfirmRequestV2",
        "SettingsPreviewResponseV2",
        "SettingsUpdateOutcomeV2",
        "SettingsUpdatePreviewRequestV2",
        "TaskActionPreviewRequestV2",
        "TaskEditabilityV2",
        "TaskInspectionResponseV2",
        "TaskLockOutcomeV2",
        "TaskReviseRequestV2",
    ];

    assert_eq!(schemas.len(), expected_schemas.len());
    for name in expected_schemas {
        assert!(schemas.contains_key(name), "missing schema {name}");
    }
}

#[test]
fn deserializes_canonical_contract_fixtures_and_rejects_unknown_fields() {
    let repo_id = "0123456789abcdef01234567";

    let catalog_json = json!({
        "api_version": "2.0",
        "machine": { "id": "local-box", "label": "dev-box" },
        "repositories": [{
            "id": repo_id,
            "label": "anvil",
            "project_id": "anvil-ui-v2",
            "expected_schema_version": 28,
            "writable": true,
            "native_writer": true
        }],
        "workflow": { "enabled": true, "actor": "operator", "reason": null },
        "csrf_token": "tok-123"
    });
    let catalog: CatalogResponseV2 =
        serde_json::from_value(catalog_json.clone()).expect("catalog fixture");
    assert_eq!(catalog.machine.kind, "local");
    assert_eq!(catalog.csrf_token.as_deref(), Some("tok-123"));
    let catalog_debug = format!("{catalog:?}");
    assert!(!catalog_debug.contains("tok-123"));
    assert!(catalog_debug.contains("[REDACTED]"));

    let mut bad_catalog = catalog_json;
    bad_catalog["unexpected"] = json!(true);
    assert!(serde_json::from_value::<CatalogResponseV2>(bad_catalog).is_err());

    let frontier_json = json!({
        "observed_at": "2026-12-07T15:00:00Z",
        "repositories": [{
            "repository_id": repo_id,
            "available": true,
            "event_count": 42,
            "frontier_sha256": "a".repeat(64),
            "size_bytes": 4096
        }]
    });
    let frontier: FrontierEventV2 =
        serde_json::from_value(frontier_json.clone()).expect("frontier fixture");
    assert_eq!(frontier.api_version, "2.0");
    let mut bad_frontier = frontier_json;
    bad_frontier["extra_top"] = json!(1);
    assert!(serde_json::from_value::<FrontierEventV2>(bad_frontier).is_err());

    let lock_json = json!({
        "ok": true,
        "action": "claim",
        "claim_id": "C12345"
    });
    let lock_outcome: ConfirmTaskActionOutcomeV2 =
        serde_json::from_value(lock_json).expect("lock outcome");
    assert_eq!(
        lock_outcome,
        ConfirmTaskActionOutcomeV2::Lock(TaskLockOutcomeV2 {
            ok: true,
            action: TaskLockActionKind::Claim,
            claim_id: "C12345".to_string(),
        })
    );

    let action_json = json!({ "ok": true });
    let action_outcome: ConfirmTaskActionOutcomeV2 =
        serde_json::from_value(action_json).expect("action outcome");
    assert_eq!(
        action_outcome,
        ConfirmTaskActionOutcomeV2::Action(ActionOutcomeV2 { ok: true })
    );

    let exec_status_json = json!({
        "inspection_id": "i".repeat(43),
        "operation": "run",
        "state": "needs_review",
        "run_id": "a".repeat(32),
        "task_id": "T008",
        "local_children_stopped": true,
        "continuation": {
            "state": "requires_preview",
            "prior_run_id": "a".repeat(32),
            "reason": "Ready"
        }
    });
    let exec_status: ExecutionStatusResponseV2 =
        serde_json::from_value(exec_status_json).expect("execution status");
    assert_eq!(exec_status.acceptance, "not_granted");
    assert_eq!(exec_status.state, ExecutionRunState::NeedsReview);

    // Server excludes None fields on execution_status (model_dump(exclude_none=True))
    let minimal_exec_json = json!({
        "inspection_id": "j".repeat(43),
        "operation": "metadata",
        "state": "capabilities_ready",
        "continuation": {
            "reason": "No saved run."
        }
    });
    let minimal_exec: ExecutionStatusResponseV2 =
        serde_json::from_value(minimal_exec_json).expect("minimal execution status");
    assert_eq!(minimal_exec.continuation.state, ContinuationState::Unavailable);
    assert!(minimal_exec.run_id.is_none());

    let err_env: ApiV2ErrorEnvelope = serde_json::from_value(json!({
        "ok": false,
        "error": { "code": "outcome_unknown", "message": "Refresh before retry." }
    }))
    .expect("error envelope");
    assert_eq!(err_env.error.code, "outcome_unknown");

    // InboxResponseV2 + InboxTaskItemV2 + InboxDecisionItemV2 + InboxRepoErrorV2 + InboxSummaryV2
    let inbox_json = json!({
        "observed_at": "2026-12-07T15:00:00Z",
        "tasks": [{
            "repository_id": repo_id,
            "repository_label": "anvil",
            "project_id": "anvil-ui-v2",
            "prd_id": "default",
            "task_id": "T008",
            "stored_task_id": "T008",
            "title": "Build anvil-client",
            "priority": "high",
            "updated_at": "2026-12-07T15:00:00Z",
            "revision": 3,
            "has_evidence": true,
            "actions": [{ "kind": "approve" }]
        }],
        "decisions": [{
            "repository_id": repo_id,
            "repository_label": "anvil",
            "project_id": "anvil-ui-v2",
            "prd_id": "default",
            "decision_id": "D001",
            "kind": "needs_decision",
            "location": "## Open Questions",
            "text": "Pick transport",
            "suggested_resolution_field": "resolution",
            "prd_ref": "default"
        }],
        "repository_errors": [{
            "repository_id": "fedcba9876543210fedcba98",
            "repository_label": "broken-repo",
            "code": "sqlite_locked",
            "message": "Database is locked"
        }],
        "summary": {
            "repositories_total": 2,
            "repositories_ok": 1,
            "repositories_failed": 1,
            "needs_review_count": 1,
            "decision_count": 1
        }
    });
    let inbox: InboxResponseV2 =
        serde_json::from_value(inbox_json.clone()).expect("inbox fixture");
    assert_eq!(inbox.tasks.len(), 1);
    assert_eq!(inbox.decisions.len(), 1);
    assert_eq!(inbox.repository_errors.len(), 1);
    assert_eq!(inbox.summary.repositories_failed, 1);
    let mut bad_inbox_item = inbox_json.clone();
    bad_inbox_item["decisions"][0]["extra"] = json!(1);
    assert!(serde_json::from_value::<InboxResponseV2>(bad_inbox_item).is_err());

    // GitDiffSummaryV2 + GitDiffFileStatV2
    let diff_json = json!({
        "available": true,
        "base_ref": "main",
        "head_ref": "HEAD",
        "files_changed_count": 1,
        "files": [{
            "path": "apps/desktop/crates/anvil-client/src/lib.rs",
            "additions": 10,
            "deletions": 2,
            "binary": false
        }],
        "patch": "@@ -1 +1 @@",
        "truncated": false,
        "reason": null
    });
    let diff: GitDiffSummaryV2 = serde_json::from_value(diff_json.clone()).expect("git diff fixture");
    assert_eq!(diff.files.len(), 1);
    assert_eq!(diff.files[0].additions, Some(10));
    let mut bad_diff = diff_json;
    bad_diff["files"][0]["unexpected"] = json!(true);
    assert!(serde_json::from_value::<GitDiffSummaryV2>(bad_diff).is_err());

    // PrdDocumentResponseV2 + PrdDecisionItemV2
    let prd_json = json!({
        "repository_id": repo_id,
        "prd_id": "default",
        "title": "UI v2 PRD",
        "status": "reviewed",
        "revision": 4,
        "is_default": true,
        "content_available": true,
        "source_digest": "b".repeat(64),
        "content_digest": "c".repeat(64),
        "source_size_bytes": 256,
        "markdown": "# PRD",
        "decisions": [{
            "id": "D001",
            "kind": "open_question",
            "location": "## Open Questions",
            "text": "Pick color palette?",
            "context_paragraph": "Choose dark or light default.",
            "suggested_resolution_field": "resolution",
            "prd_ref": "default"
        }],
        "counts_by_kind": { "open_question": 1 },
        "parse_warnings": []
    });
    let prd: PrdDocumentResponseV2 =
        serde_json::from_value(prd_json.clone()).expect("prd document fixture");
    assert_eq!(prd.decisions.len(), 1);
    let mut bad_prd = prd_json;
    bad_prd["decisions"][0]["unexpected"] = json!("nope");
    assert!(serde_json::from_value::<PrdDocumentResponseV2>(bad_prd).is_err());

    // PreviewResponseV2 + PreviewResolutionV2
    let preview_json = json!({
        "preview_id": "p".repeat(43),
        "title": "Close task",
        "details": ["Marks task closed"],
        "requires_confirmation": true,
        "requires_reason": true,
        "resolutions": [{
            "id": "duplicate",
            "label": "Duplicate of another task"
        }]
    });
    let preview: PreviewResponseV2 =
        serde_json::from_value(preview_json.clone()).expect("preview fixture");
    assert_eq!(preview.resolutions.as_ref().map(Vec::len), Some(1));
    let mut bad_preview = preview_json;
    bad_preview["resolutions"][0]["unknown"] = json!(1);
    assert!(serde_json::from_value::<PreviewResponseV2>(bad_preview).is_err());

    // Populated ExecutionOptions + ExecutionPreviewRequest serialization/deserialization
    let opts_json = json!({
        "provider": "openai",
        "model": "gpt-5",
        "thinking": "high"
    });
    let opts: ExecutionOptions =
        serde_json::from_value(opts_json.clone()).expect("execution options fixture");
    assert_eq!(opts.provider.as_deref(), Some("openai"));
    let mut bad_opts = opts_json;
    bad_opts["temperature"] = json!(0.1);
    assert!(serde_json::from_value::<ExecutionOptions>(bad_opts).is_err());
    let exec_req = ExecutionPreviewRequest {
        operation: ExecutionPreviewOperation::Run,
        prd_id: "default".into(),
        task_id: "T008".into(),
        task_version: "d".repeat(64),
        prior_inspection_id: Some("i".repeat(43)),
        options: Some(opts),
        wall_seconds: Some(120),
    };
    let roundtrip: ExecutionPreviewRequest =
        serde_json::from_value(serde_json::to_value(&exec_req).unwrap()).expect("roundtrip exec req");
    assert_eq!(roundtrip, exec_req);

    // GlobalSettingsResponseV2, SettingsUpdateOutcomeV2, SettingsPreviewResponseV2, HarnessesResponseV2
    let settings_json = json!({
        "api_version": "2.0",
        "exists": true,
        "writable": true,
        "llm_provider": "agy",
        "llm_allow_api": false,
        "llm_model": "gemini-3-pro",
        "llm_tier": null,
        "llm_reasoning_effort": "high",
        "auto_expand": true,
        "auto_expand_threshold": 4,
        "score_ceiling": null,
        "default_actor": "fakoli",
        "bedrock_region": null,
        "bedrock_profile": null,
        "custom_base_url": null,
        "custom_api_key_env": null,
        "config_digest": "e".repeat(64)
    });
    let settings: GlobalSettingsResponseV2 =
        serde_json::from_value(settings_json.clone()).expect("settings fixture");
    assert_eq!(settings.llm_provider, Some(LlmProviderNameV2::Agy));
    let mut bad_settings = settings_json.clone();
    bad_settings["secret_key"] = json!("nope");
    assert!(serde_json::from_value::<GlobalSettingsResponseV2>(bad_settings).is_err());

    let settings_prev_json = json!({
        "api_version": "2.0",
        "preview_id": "s".repeat(43),
        "expires_at": "2026-12-07T22:00:00Z",
        "actor": "fakoli",
        "requires_confirmation": true,
        "summary": "Update 1 global setting(s): llm_provider",
        "diff_keys": ["llm_provider"],
        "expected_config_digest": "e".repeat(64)
    });
    let sp: SettingsPreviewResponseV2 =
        serde_json::from_value(settings_prev_json.clone()).expect("settings preview fixture");
    assert_eq!(sp.diff_keys, vec!["llm_provider"]);

    let outcome_json = json!({
        "api_version": "2.0",
        "updated_keys": ["llm_provider"],
        "settings": settings_json
    });
    let outcome: SettingsUpdateOutcomeV2 =
        serde_json::from_value(outcome_json).expect("settings outcome fixture");
    assert_eq!(outcome.updated_keys, vec!["llm_provider"]);

    let harnesses_json = json!({
        "api_version": "2.0",
        "active_provider": "agy",
        "llm_allow_api": false,
        "harnesses": [{
            "id": "agy",
            "label": "Antigravity CLI (Subscription)",
            "billing_mode": "subscription",
            "recommended": true,
            "available": true,
            "configured": true,
            "status_detail": "agy CLI found on PATH (subscription)",
            "supports_reasoning_effort": true,
            "supports_tiers": false
        }]
    });
    let harnesses: HarnessesResponseV2 =
        serde_json::from_value(harnesses_json.clone()).expect("harnesses fixture");
    assert_eq!(harnesses.harnesses[0].id, HarnessIdV2::Agy);
    let mut bad_harnesses = harnesses_json;
    bad_harnesses["harnesses"][0]["api_key"] = json!("secret");
    assert!(serde_json::from_value::<HarnessesResponseV2>(bad_harnesses).is_err());

    let prev_req = SettingsUpdatePreviewRequestV2 {
        llm_provider: Some(LlmProviderNameV2::Agy),
        llm_model: Some("gemini-3-pro".to_string()),
        clear_fields: vec![ClearableSettingFieldV2::ScoreCeiling],
        expected_config_digest: Some("e".repeat(64)),
        ..Default::default()
    };
    let prev_req_val = serde_json::to_value(&prev_req).expect("serialize settings preview req");
    assert_eq!(prev_req_val["llm_provider"], "agy");
    assert_eq!(prev_req_val["clear_fields"], json!(["score_ceiling"]));

    let conf_req = SettingsConfirmRequestV2 {
        preview_id: "s".repeat(43),
        confirmed: true,
    };
    let conf_req_val = serde_json::to_value(&conf_req).expect("serialize settings confirm req");
    assert_eq!(conf_req_val["confirmed"], true);

    // ClaimTelemetryV2, ConflictsResponseV2, MergeCheckResponseV2, ClaimRenewOutcomeV2, PrdCreate*
    let tel_json = json!({
        "claim_id": "C73C215E6",
        "claimed_by": "fakoli",
        "session_id": "sess-1",
        "created_at": "2026-12-07T20:00:00Z",
        "lease_expires_at": "2026-12-08T00:00:00Z",
        "last_heartbeat_at": "2026-12-07T21:00:00Z",
        "renewal_count": 2,
        "last_renewed_at": "2026-12-07T21:00:00Z",
        "latest_progress_phase": "testing"
    });
    let tel: ClaimTelemetryV2 =
        serde_json::from_value(tel_json.clone()).expect("claim telemetry fixture");
    assert_eq!(tel.renewal_count, 2);
    let mut bad_tel = tel_json;
    bad_tel["extra"] = json!(1);
    assert!(serde_json::from_value::<ClaimTelemetryV2>(bad_tel).is_err());

    let conflicts_json = json!({
        "api_version": "2.0",
        "repository_id": repo_id,
        "project_id": "anvil-ui-v2",
        "prd_id": "default",
        "conflict_groups": [{
            "id": "CG-1",
            "name": "API files",
            "task_ids": ["T001", "T002"],
            "reason": "Shared bin/src/anvil/api/reads.py",
            "active_task_ids": ["T001"]
        }],
        "count": 1,
        "active_claims": [{
            "claim_id": "C73C215E6",
            "task_id": "T001",
            "prd_id": "default",
            "local_task_id": "T001",
            "claimed_by": "fakoli",
            "session_id": null,
            "branch": "agent/t001",
            "created_at": "2026-12-07T20:00:00Z",
            "lease_expires_at": "2026-12-08T00:00:00Z",
            "last_heartbeat_at": "2026-12-07T21:00:00Z",
            "renewal_count": 1,
            "last_renewed_at": "2026-12-07T21:00:00Z",
            "latest_progress_phase": "implementing"
        }]
    });
    let conflicts: ConflictsResponseV2 =
        serde_json::from_value(conflicts_json.clone()).expect("conflicts fixture");
    assert_eq!(conflicts.count, 1);
    assert_eq!(conflicts.active_claims.len(), 1);
    let mut bad_conflicts = conflicts_json;
    bad_conflicts["conflict_groups"][0]["unknown"] = json!(true);
    assert!(serde_json::from_value::<ConflictsResponseV2>(bad_conflicts).is_err());

    let mc_json = json!({
        "api_version": "2.0",
        "repository_id": repo_id,
        "prd_id": "default",
        "task_id": "T001",
        "stored_task_id": "T001",
        "available": true,
        "ok": true,
        "branch": "agent/t001",
        "base_ref": "main",
        "remote_checked": false,
        "base_reason": "no remote named 'origin'",
        "behind_count": 0,
        "has_conflicts": false,
        "conflict_probe": "merge-tree",
        "reason": null,
        "siblings": {
            "probed": 1,
            "truncated": false,
            "conflicts": [],
            "skipped": [],
            "shared_surfaces": [{
                "branch": "agent/t002",
                "tasks": [{"task_id": "T002", "claim_id": "C2", "claimed_by": "other"}],
                "surfaces": [{"surface": "Cargo.toml", "files": ["Cargo.toml"], "sibling_files": ["Cargo.toml"]}]
            }],
            "surface_skipped": []
        }
    });
    let mc: MergeCheckResponseV2 =
        serde_json::from_value(mc_json.clone()).expect("merge-check fixture");
    assert!(mc.ok);
    assert_eq!(mc.siblings.shared_surfaces.len(), 1);
    let mut bad_mc = mc_json;
    bad_mc["siblings"]["extra"] = json!(1);
    assert!(serde_json::from_value::<MergeCheckResponseV2>(bad_mc).is_err());

    let renew_out: ClaimRenewOutcomeV2 = serde_json::from_value(json!({
        "ok": true,
        "claim_id": "C73C215E6",
        "renewed": true,
        "progress_source": "file_changed",
        "lease_expires_at": "2026-12-08T02:00:00Z",
        "last_heartbeat_at": "2026-12-07T22:00:00Z",
        "renewal_count": 1,
        "last_renewed_at": "2026-12-07T22:00:00Z"
    }))
    .expect("claim renew outcome fixture");
    assert!(renew_out.renewed);

    let renew_prev = ClaimRenewPreviewRequestV2 {
        claim_id: Some("C73C215E6".into()),
        lease_minutes: Some(120.0),
    };
    assert_eq!(serde_json::to_value(&renew_prev).unwrap()["lease_minutes"], 120.0);

    let create_prev = PrdCreatePreviewRequestV2 {
        prd_id: "overseer-v3".into(),
        title: Some("Overseer v3".into()),
        summary: Some("Next phase".into()),
        markdown: None,
    };
    assert_eq!(serde_json::to_value(&create_prev).unwrap()["prd_id"], "overseer-v3");

    let score_prev = ScorePreviewRequestV2 {
        prd_id: Some("default".into()),
        use_llm: true,
        provider: Some(LlmProviderNameV2::Agy),
        model: Some("gemini-3-pro".into()),
        reasoning_effort: Some(LlmReasoningEffortV2::High),
        ..Default::default()
    };
    assert_eq!(serde_json::to_value(&score_prev).unwrap()["provider"], "agy");

    let job_json = json!({
        "api_version": "2.0",
        "job_id": "a".repeat(32),
        "repository_id": repo_id,
        "state": "succeeded",
        "prd_id": "default",
        "all_prds": false,
        "task_id": null,
        "rescore": false,
        "use_llm": true,
        "provider": "agy",
        "model": "gemini-3-pro",
        "reasoning_effort": "high",
        "queued_at": "2026-12-07T22:00:00Z",
        "started_at": "2026-12-07T22:00:01Z",
        "finished_at": "2026-12-07T22:00:05Z",
        "scored_count": 1,
        "scored_task_ids": ["T001"],
        "provider_used": "agy",
        "expansion_queue": [{
            "task_id": "T001",
            "title": "Big task",
            "complexity": 4,
            "suggested_subtasks": 3,
            "depth": 0
        }],
        "error_code": null,
        "error_message": null
    });
    let job: ScoreJobStatusV2 =
        serde_json::from_value(job_json.clone()).expect("score job fixture");
    assert_eq!(job.state, ScoreJobStateV2::Succeeded);
    assert_eq!(job.expansion_queue.len(), 1);
    let mut bad_job = job_json.clone();
    bad_job["extra"] = json!(1);
    assert!(serde_json::from_value::<ScoreJobStatusV2>(bad_job).is_err());

    let jobs_list: ScoreJobListResponseV2 = serde_json::from_value(json!({
        "api_version": "2.0",
        "repository_id": repo_id,
        "jobs": [job_json]
    }))
    .expect("score job list fixture");
    assert_eq!(jobs_list.jobs.len(), 1);

    let plan_out: PlanOutcomeV2 = serde_json::from_value(json!({
        "ok": true,
        "prd_id": "default",
        "features": 1,
        "tasks": 2,
        "promoted_to_drafted": ["T001", "T002"],
        "conflict_groups": 0,
        "pruned_task_ids": [],
        "pruned_feature_ids": [],
        "warnings": [],
        "warning_count": 0,
        "llm_generated": 0,
        "llm_provider_used": null,
        "bundle_plan": null
    }))
    .expect("plan outcome fixture");
    assert_eq!(plan_out.promoted_to_drafted.len(), 2);

    let rt_out: ReviewTasksOutcomeV2 = serde_json::from_value(json!({
        "ok": true,
        "prd_id": "default",
        "all_prds": false,
        "promoted_to_reviewed": ["T001"],
        "promoted_to_ready": ["T001"],
        "blocked": [{"task_id": "T002", "reason": "Missing verification commands"}],
        "prd_status_hint": "draft"
    }))
    .expect("review-tasks outcome fixture");
    assert_eq!(rt_out.blocked.len(), 1);

    let bc_out: BundleCreateOutcomeV2 = serde_json::from_value(json!({
        "ok": true,
        "bundle": {"id": "B001", "status": "planned"},
        "execution_plan": {"bundle_id": "B001", "stages": []}
    }))
    .expect("bundle create outcome fixture");
    assert_eq!(bc_out.bundle["id"], "B001");

    let cp_out: BundleCheckpointOutcomeV2 = serde_json::from_value(json!({
        "ok": true,
        "bundle_id": "B001",
        "commit_sha": "abcdef1",
        "pr_url": "https://example.test/pr/1",
        "recorded_at": "2026-12-07T22:00:00Z",
        "recorded_by": "fakoli",
        "status": "planned"
    }))
    .expect("bundle checkpoint outcome fixture");
    assert_eq!(cp_out.bundle_id, "B001");

    let host_json = json!({
        "api_version": "2.0",
        "observed_at": "2026-12-07T23:00:00Z",
        "machine": {
            "id": "host-a",
            "label": "host-a",
            "kind": "local"
        },
        "host_label": "host-a",
        "anvil_version": "0.6.31",
        "schema_version": 28,
        "enrolled_repositories": 2,
        "write_policy": {
            "allow_writes": true,
            "actor": "fakoli",
            "mode": "read_write",
            "writable_repositories": 1,
            "read_only_repositories": 1,
            "allowed_origins_count": 0
        },
        "logs": [
            {
                "timestamp": "2026-12-07T23:00:00Z",
                "source": "controller",
                "level": "info",
                "action": "controller.started",
                "repository_id": null,
                "repository_label": null,
                "actor": "fakoli",
                "target": null,
                "message": "Anvil Web v2 controller ready"
            },
            {
                "timestamp": "2026-12-07T22:59:59Z",
                "source": "frontier",
                "level": "info",
                "action": "task.scored",
                "repository_id": repo_id,
                "repository_label": "Alpha",
                "actor": "anvil-cli",
                "target": "task:T001",
                "message": "task.scored (task:T001)"
            }
        ],
        "logs_truncated": false
    });
    let host_diag: HostDiagnosticsResponseV2 =
        serde_json::from_value(host_json.clone()).expect("host diagnostics fixture");
    assert_eq!(host_diag.host_label, "host-a");
    assert_eq!(host_diag.schema_version, 28);
    assert_eq!(host_diag.write_policy.mode, HostWriteModeV2::ReadWrite);
    assert_eq!(host_diag.logs.len(), 2);
    assert_eq!(host_diag.logs[0].source, HostLogSourceV2::Controller);
    assert_eq!(host_diag.logs[1].level, HostLogLevelV2::Info);
    let mut bad_host = host_json;
    bad_host["extra"] = json!(true);
    assert!(serde_json::from_value::<HostDiagnosticsResponseV2>(bad_host).is_err());

    let hosts_dir_json = json!({
        "api_version": "2.0",
        "schema_id": "anvil.api.v2.hosts",
        "local": { "id": "local-box", "label": "Primary Node" },
        "remote_hosts": [
            { "id": "companion-node", "label": "Companion Node", "proxy_path": "/hosts/companion-node" }
        ]
    });
    let hosts_dir: HostDirectoryResponseV2 =
        serde_json::from_value(hosts_dir_json.clone()).expect("host directory fixture");
    assert_eq!(hosts_dir.local.label, "Primary Node");
    assert_eq!(hosts_dir.remote_hosts.len(), 1);
    assert_eq!(hosts_dir.remote_hosts[0].proxy_path, "/hosts/companion-node");
    let mut bad_hosts_dir = hosts_dir_json;
    bad_hosts_dir["unexpected"] = json!(1);
    assert!(serde_json::from_value::<HostDirectoryResponseV2>(bad_hosts_dir).is_err());

    let browse_json = json!({
        "api_version": "2.0",
        "current_path": "/data/workspaces",
        "parent_path": "/data",
        "current_has_anvil_state": false,
        "current_already_open": false,
        "roots": [{ "label": "Workspaces", "path": "/data/workspaces" }],
        "entries": [{
            "name": "anvil",
            "path": "/data/workspaces/anvil",
            "is_git_repo": true,
            "has_anvil_state": true,
            "project_id": "anvil",
            "project_name": "Anvil",
            "already_open": true
        }],
        "entries_truncated": false
    });
    let browse: FilesystemBrowseResponseV2 =
        serde_json::from_value(browse_json.clone()).expect("filesystem browse fixture");
    assert_eq!(browse.current_path, "/data/workspaces");
    assert_eq!(browse.entries.len(), 1);
    assert!(browse.entries[0].has_anvil_state);
    let mut bad_browse = browse_json;
    bad_browse["extra"] = json!(true);
    assert!(serde_json::from_value::<FilesystemBrowseResponseV2>(bad_browse).is_err());

    let open_req_json = json!({ "root": "/data/workspaces/repo-graph", "label": "Repo Graph" });
    let open_req: RepositoryOpenRequestV2 =
        serde_json::from_value(open_req_json.clone()).expect("open request fixture");
    assert_eq!(open_req.root, "/data/workspaces/repo-graph");
    assert_eq!(open_req.label.as_deref(), Some("Repo Graph"));

    let open_resp_json = json!({
        "api_version": "2.0",
        "action": "opened",
        "repository": {
            "id": repo_id,
            "label": "Repo Graph",
            "project_id": "repo-graph",
            "expected_schema_version": 28,
            "writable": true,
            "native_writer": true,
            "source": "web_ui",
            "removable": true
        }
    });
    let open_resp: RepositoryOpenResponseV2 =
        serde_json::from_value(open_resp_json.clone()).expect("open response fixture");
    assert_eq!(open_resp.action, "opened");
    assert_eq!(open_resp.repository.source, "web_ui");
    assert!(open_resp.repository.removable);
    let mut bad_open_resp = open_resp_json;
    bad_open_resp["unexpected"] = json!(true);
    assert!(serde_json::from_value::<RepositoryOpenResponseV2>(bad_open_resp).is_err());

    let close_resp_json = json!({
        "api_version": "2.0",
        "action": "closed",
        "repository_id": repo_id
    });
    let close_resp: RepositoryCloseResponseV2 =
        serde_json::from_value(close_resp_json.clone()).expect("close response fixture");
    assert_eq!(close_resp.action, "closed");
    assert_eq!(close_resp.repository_id, repo_id);
    let mut bad_close_resp = close_resp_json;
    bad_close_resp["unexpected"] = json!(true);
    assert!(serde_json::from_value::<RepositoryCloseResponseV2>(bad_close_resp).is_err());
}
