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
fn openapi_contract_contains_all_41_typed_schemas() {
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
}
