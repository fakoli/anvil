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
        "ApiV2ErrorDetail",
        "ApiV2ErrorEnvelope",
        "BundleClaimConfirmRequestV2",
        "BundleClaimOutcomeV2",
        "BundleClaimPreviewRequestV2",
        "BundlesResponseV2",
        "CatalogResponseV2",
        "CatalogWorkflowV2",
        "ExecutionConfirmation",
        "ExecutionContinuation",
        "ExecutionOptions",
        "ExecutionPreviewRequest",
        "ExecutionPreviewResponseV2",
        "ExecutionStatusResponseV2",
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
        "MetadataPreviewRequest",
        "PrdActionConfirmRequestV2",
        "PrdActionPreviewRequestV2",
        "PrdDecisionItemV2",
        "PrdDocumentResponseV2",
        "PrdReviseRequestV2",
        "PreviewResolutionV2",
        "PreviewResponseV2",
        "RepositorySnapshotResponseV2",
        "RepositorySummaryV2",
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
}
