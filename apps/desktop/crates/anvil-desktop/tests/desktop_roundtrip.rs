use anvil_client::{
    AnvilClientConfig, ClearableSettingFieldV2, CloseResolution, ExecutionPreviewOperation,
    HarnessBillingModeV2, HarnessIdV2, HostLogSourceV2, InboxResponseV2, LlmProviderNameV2,
    LlmReasoningEffortV2, LlmTierNameV2, PrdActionKind, ScoreJobStateV2, TaskActionKind,
    TaskInspectionResponseV2, TaskPriority,
};
use anvil_desktop::agentic_strip::DraftProposal;
use anvil_desktop::cas_modal::{CasModalFocusField, CasModalState, CasPreviewTarget, CasReadyModal};
use anvil_desktop::editor::{
    DraftKey, DraftStore, EditorFocusField, MAX_DRAFT_BYTES, PrdDraft, RightPaneTab, TaskDraft,
};
use anvil_desktop::hosts::{
    HostModalField, HostProfile, HostProfileStore, MAX_HOSTS_FILE_BYTES, WorkbenchHostsFile,
};
use anvil_desktop::overseer::{
    BundleCheckpointModalState, BundleCreateModalState, PrdCreateModalState, ScoreModalState,
    ScoreScope,
};
use anvil_desktop::macos::{
    NotificationDispatcher, NotificationPayload, PendingReviewMenuModel,
    RecordingNotificationBackend, build_osascript_args, sanitize_notification_text,
};
use anvil_desktop::review_cockpit::{
    DiffLineKind, active_task_reviews, format_reviews_summary, is_passing_verdict,
    parse_unified_diff, version_activity_rows,
};
use anvil_desktop::runtime::{AnvilRuntimeBridge, RuntimeCommand, RuntimeEvent};
use anvil_desktop::settings::{SettingsDraft, SettingsModalState, SettingsTextField};
use anvil_desktop::state::{
    ActiveLens, AppState, ConnectionStatus, LeaseHealth, LeftViewMode, PaletteAction,
    format_lease_ttl, format_relative_age, parse_rfc3339_unix_secs,
};
use anvil_desktop::theme::DesignSystem;
use anvil_desktop::{
    ConfirmCas, ExitEditor, NextTask, OpenInbox, PaletteConfirm, SaveDraft, TogglePalette,
    ViewColumns, WorkbenchShell, legal_task_actions, register_keybindings,
};
use gpui::{TestAppContext, VisualContext};
use serde_json::{Value, json};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::TcpListener;

const REPO_ID: &str = "0123456789abcdef01234567";

struct TempDirGuard(PathBuf);

impl TempDirGuard {
    fn new(tag: &str) -> Self {
        let dir = std::env::temp_dir().join(format!(
            "anvil-desktop-t010-{tag}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0)
        ));
        std::fs::create_dir_all(&dir).expect("create temp dir");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700));
        }
        Self(dir)
    }

    fn path(&self) -> &std::path::Path {
        &self.0
    }
}

impl Drop for TempDirGuard {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn sample_inspection(revision: u64, title: &str, editable: bool) -> TaskInspectionResponseV2 {
    serde_json::from_value(json!({
        "api_version": "2.0",
        "repository_id": REPO_ID,
        "prd_id": "default",
        "task_id": "T010",
        "stored_task_id": "T010",
        "revision": revision,
        "editable": editable,
        "editability_reason": if editable { Value::Null } else { json!("task is claimed or done") },
        "task": {
            "id": "T010",
            "title": title,
            "description": "Build GPUI right pane editor",
            "status": "needs_review",
            "priority": "high",
            "updated_at": format!("2026-12-07T16:0{revision}:00Z"),
            "acceptance_criteria": ["Cargo tests pass"],
            "verification": { "commands": ["cargo test --workspace"] },
            "likely_files": ["apps/desktop/crates/anvil-desktop/src/editor.rs"],
            "note": "Initial note"
        },
        "actions": [
            { "action": "approve", "label": "Approve", "enabled": true, "destructive": false },
            { "action": "reject", "label": "Reject", "enabled": true, "destructive": true },
            { "action": "close", "label": "Close", "enabled": true, "destructive": true }
        ],
        "execution": { "state": "idle", "can_run": true, "can_continue": true },
        "evidence": {
            "commit_sha": "abcdef1234567890abcdef1234567890abcdef12",
            "commands_run": ["cargo test --workspace"],
            "files_changed": ["src/editor.rs"],
            "submitted_at": "2026-12-07T16:00:00Z"
        },
        "attempt_view": {
            "current": {
                "claim": { "id": "C170D19D0", "claimed_by": "operator" },
                "reviews": [
                    { "event_id": "EV-OLD", "reviewed_by": "critic-old", "decision": "accepted", "notes": "Stale" },
                    { "kind": "acceptance_invalidation", "invalidation": { "accepted_event_id": "EV-OLD" } },
                    { "event_id": "EV-1", "reviewed_by": "critic", "decision": "accepted", "notes": "Correctness" },
                    { "event_id": "EV-2", "reviewed_by": "research", "decision": "accepted", "notes": "Security" },
                    { "event_id": "EV-3", "reviewed_by": "sentinel", "decision": "accepted", "notes": "Evidence" }
                ]
            },
            "history": { "counts": { "claims": 1, "evidence": 1, "reviews": 4 } },
            "acceptance": { "task_status": "needs_review", "accepted": false },
            "events": [{ "action": "task.submitted" }]
        },
        "evidence_preflight": { "ok": true, "missing": [] },
        "reviews": [
            { "event_id": "EV-1", "reviewed_by": "critic", "decision": "accepted", "notes": "Correctness" },
            { "event_id": "EV-2", "reviewed_by": "research", "decision": "accepted", "notes": "Security" },
            { "event_id": "EV-3", "reviewed_by": "sentinel", "decision": "accepted", "notes": "Evidence" }
        ],
        "git_diff": {
            "available": true,
            "base_ref": "main",
            "head_ref": "HEAD",
            "files_changed_count": 1,
            "files": [{ "path": "src/editor.rs", "additions": 2, "deletions": 1, "binary": false }],
            "patch": "diff --git a/src/editor.rs b/src/editor.rs\n--- a/src/editor.rs\n+++ b/src/editor.rs\n@@ -1,3 +1,4 @@\n-old line\n+new line\n context line\n",
            "truncated": false,
            "reason": null
        }
    }))
    .expect("valid sample inspection")
}

fn sample_inbox(revision: u64) -> InboxResponseV2 {
    serde_json::from_value(json!({
        "api_version": "2.0",
        "observed_at": "2026-12-07T16:05:00Z",
        "tasks": [{
            "repository_id": REPO_ID,
            "repository_label": "anvil",
            "project_id": "anvil-ui-v2",
            "prd_id": "default",
            "task_id": "T010",
            "stored_task_id": "T010",
            "title": "Desktop Right Pane",
            "priority": "high",
            "updated_at": "2026-12-07T16:05:00Z",
            "revision": revision,
            "has_evidence": true,
            "actions": [{ "action": "approve", "enabled": true }]
        }],
        "decisions": [{
            "repository_id": REPO_ID,
            "repository_label": "anvil",
            "project_id": "anvil-ui-v2",
            "prd_id": "default",
            "decision_id": "DEC-1",
            "kind": "open_question",
            "location": "Section 4",
            "text": "Should DraftStore chmod 0600?",
            "suggested_resolution_field": "resolution",
            "prd_ref": "default"
        }],
        "repository_errors": [],
        "summary": {
            "repositories_total": 1,
            "repositories_ok": 1,
            "repositories_failed": 0,
            "needs_review_count": 1,
            "decision_count": 1
        }
    }))
    .expect("valid sample inbox")
}

fn sample_prd_doc(revision: u64, markdown: &str, with_decision: bool) -> anvil_client::PrdDocumentResponseV2 {
    serde_json::from_value(json!({
        "api_version": "2.0",
        "repository_id": REPO_ID,
        "prd_id": "default",
        "title": "Core PRD",
        "status": "approved",
        "revision": revision,
        "is_default": true,
        "content_available": true,
        "source_digest": format!("digest-v{revision}"),
        "content_digest": format!("digest-v{revision}"),
        "source_size_bytes": markdown.len(),
        "markdown": markdown,
        "decisions": if with_decision {
            json!([{
                "id": "DEC-1",
                "kind": "open_question",
                "location": "Section 4",
                "text": "Should DraftStore chmod 0600?",
                "context_paragraph": "Local draft persistence",
                "suggested_resolution_field": "resolution",
                "prd_ref": "default"
            }])
        } else {
            json!([])
        },
        "counts_by_kind": if with_decision { json!({ "open_question": 1 }) } else { json!({}) },
        "parse_warnings": []
    }))
    .expect("valid sample prd doc")
}

#[derive(Default)]
struct RoundtripMockState {
    revise_conflict: AtomicBool,
    confirm_outcome_unknown: AtomicBool,
    confirm_hits: AtomicUsize,
    task_revision: Mutex<u64>,
    prd_revision: Mutex<u64>,
    last_task_revise: Mutex<Option<Value>>,
    last_prd_revise: Mutex<Option<Value>>,
    last_exec_req: Mutex<Option<Value>>,
    last_task_confirm: Mutex<Option<Value>>,
    settings_state: Mutex<Value>,
    settings_pending_patch: Mutex<Option<Value>>,
    settings_conflict: AtomicBool,
    settings_rev: AtomicUsize,
    last_settings_preview: Mutex<Option<Value>>,
    last_settings_confirm: Mutex<Option<Value>>,
}

fn initial_mock_settings() -> Value {
    json!({
        "api_version": "2.0",
        "exists": true,
        "writable": true,
        "llm_provider": "agent-sdk",
        "llm_allow_api": false,
        "llm_model": "claude-sonnet-4-5",
        "llm_tier": "sonnet",
        "llm_reasoning_effort": "medium",
        "auto_expand": true,
        "auto_expand_threshold": 4,
        "score_ceiling": 3,
        "default_actor": "operator",
        "bedrock_region": null,
        "bedrock_profile": null,
        "custom_base_url": null,
        "custom_api_key_env": null,
        "config_digest": "e".repeat(64)
    })
}

async fn spawn_roundtrip_mock() -> (String, Arc<RoundtripMockState>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let mock = Arc::new(RoundtripMockState {
        task_revision: Mutex::new(1),
        prd_revision: Mutex::new(1),
        settings_state: Mutex::new(initial_mock_settings()),
        ..Default::default()
    });
    let state_ref = mock.clone();

    tokio::spawn(async move {
        loop {
            let Ok((mut socket, _)) = listener.accept().await else {
                break;
            };
            let st = state_ref.clone();
            tokio::spawn(async move {
                let mut reader = BufReader::new(&mut socket);
                let mut request_line = String::new();
                if reader.read_line(&mut request_line).await.unwrap_or(0) == 0 {
                    return;
                }
                let mut parts = request_line.split_whitespace();
                let method = parts.next().unwrap_or("");
                let target = parts.next().unwrap_or("/");
                let mut content_len = 0usize;
                loop {
                    let mut h = String::new();
                    if reader.read_line(&mut h).await.unwrap_or(0) == 0 || h == "\r\n" {
                        break;
                    }
                    let lower = h.to_ascii_lowercase();
                    if let Some(rest) = lower.strip_prefix("content-length:") {
                        content_len = rest.trim().parse().unwrap_or(0);
                    }
                }
                let mut req_body = vec![0u8; content_len];
                if content_len > 0 {
                    let _ = reader.read_exact(&mut req_body).await;
                }
                let req_json: Value = serde_json::from_slice(&req_body).unwrap_or(Value::Null);

                let (status, payload) = match (method, target) {
                    ("GET", "/api/v2/catalog") => (
                        "200 OK",
                        json!({
                            "api_version": "2.0",
                            "csrf_token": "mock-csrf-token",
                            "machine": { "id": "local", "label": "dev", "kind": "local" },
                            "workflow": { "enabled": true, "actor": "operator", "reason": null },
                            "repositories": [{
                                "id": REPO_ID,
                                "label": "anvil",
                                "project_id": "anvil-ui-v2",
                                "expected_schema_version": 28,
                                "writable": true,
                                "native_writer": true
                            }]
                        }),
                    ),
                    ("GET", "/api/v2/inbox") => (
                        "200 OK",
                        serde_json::to_value(sample_inbox(*st.task_revision.lock().unwrap()))
                            .unwrap(),
                    ),
                    ("GET", path) if path == format!("/api/v2/repositories/{REPO_ID}/snapshot") => (
                        "200 OK",
                        json!({
                            "api_version": "2.0",
                            "observed_at": "2026-12-07T16:00:00Z",
                            "machine": { "id": "local", "label": "dev", "kind": "local" },
                            "repository": {
                                "id": REPO_ID,
                                "label": "anvil",
                                "project_id": "anvil-ui-v2",
                                "expected_schema_version": 28,
                                "writable": true,
                                "native_writer": true
                            },
                            "snapshot": {
                                "payload": {
                                    "prds": [{ "ref": { "prd_id": "default" }, "title": "Core", "status": "approved" }],
                                    "tasks": [{
                                        "id": "T010",
                                        "local_id": "T010",
                                        "ref": { "prd_id": "default", "task_id": "T010" },
                                        "title": "Desktop Right Pane",
                                        "status": "needs_review",
                                        "priority": "high",
                                        "depends_on": []
                                    }]
                                }
                            },
                            "task_revisions": { "default:T010": *st.task_revision.lock().unwrap() },
                            "task_editability": { "default:T010": { "editable": true, "reason": null } },
                            "workflow": { "versions": { "default:T010": "deadbeef".repeat(8) } }
                        }),
                    ),
                    ("GET", path) if path == format!("/api/v2/repositories/{REPO_ID}/prds/default") => {
                        let rev = *st.prd_revision.lock().unwrap();
                        (
                            "200 OK",
                            serde_json::to_value(sample_prd_doc(rev, "# Core PRD\nInitial\n", true))
                                .unwrap(),
                        )
                    }
                    ("GET", path) if path.starts_with(&format!("/api/v2/repositories/{REPO_ID}/bundles")) => (
                        "200 OK",
                        json!({
                            "api_version": "2.0",
                            "repository_id": REPO_ID,
                            "project_id": "anvil-ui-v2",
                            "prd_id": "default",
                            "plans": [],
                            "truncated": false,
                            "pagination": {}
                        }),
                    ),
                    ("GET", path) if path == format!("/api/v2/repositories/{REPO_ID}/tasks/default/T010/inspection") => {
                        let rev = *st.task_revision.lock().unwrap();
                        (
                            "200 OK",
                            serde_json::to_value(sample_inspection(rev, "Desktop Right Pane", true))
                                .unwrap(),
                        )
                    }
                    ("POST", path) if path == format!("/api/v2/repositories/{REPO_ID}/tasks/default/T010/revise") => {
                        *st.last_task_revise.lock().unwrap() = Some(req_json.clone());
                        if st.revise_conflict.load(Ordering::SeqCst) {
                            (
                                "409 Conflict",
                                json!({
                                    "ok": false,
                                    "error": {
                                        "code": "stale_revision",
                                        "message": "revision mismatch: expected 1, current 2"
                                    }
                                }),
                            )
                        } else {
                            let mut rev = st.task_revision.lock().unwrap();
                            *rev += 1;
                            let title = req_json
                                .get("title")
                                .and_then(Value::as_str)
                                .unwrap_or("Revised Title");
                            (
                                "200 OK",
                                serde_json::to_value(sample_inspection(*rev, title, true))
                                    .unwrap(),
                            )
                        }
                    }
                    ("POST", path) if path == format!("/api/v2/repositories/{REPO_ID}/prds/default/revise") => {
                        *st.last_prd_revise.lock().unwrap() = Some(req_json.clone());
                        let mut rev = st.prd_revision.lock().unwrap();
                        let expected = req_json.get("expected_revision").and_then(Value::as_u64);
                        if expected != Some(*rev) {
                            (
                                "409 Conflict",
                                json!({
                                    "ok": false,
                                    "error": {
                                        "code": "stale_revision",
                                        "message": "prd revision mismatch"
                                    }
                                }),
                            )
                        } else {
                            *rev += 1;
                            let md = req_json
                                .get("markdown")
                                .and_then(Value::as_str)
                                .unwrap_or("# Updated");
                            (
                                "200 OK",
                                serde_json::to_value(sample_prd_doc(*rev, md, true)).unwrap(),
                            )
                        }
                    }
                    ("POST", path) if path == format!("/api/v2/repositories/{REPO_ID}/tasks/default/T010/preview") => (
                        "200 OK",
                        json!({
                            "preview_id": "prev-task-1",
                            "title": "Close Task T010",
                            "details": ["Closes T010 cleanly"],
                            "requires_confirmation": true,
                            "requires_reason": true,
                            "resolutions": [{ "id": "duplicate", "label": "Duplicate" }]
                        }),
                    ),
                    ("POST", path) if path == format!("/api/v2/repositories/{REPO_ID}/tasks/default/T010/confirm") => {
                        *st.last_task_confirm.lock().unwrap() = Some(req_json.clone());
                        st.confirm_hits.fetch_add(1, Ordering::SeqCst);
                        if req_json.get("resolution").and_then(Value::as_str) == Some("duplicate")
                            && req_json
                                .get("duplicate_of")
                                .and_then(Value::as_str)
                                .map(|s| s.trim().is_empty())
                                .unwrap_or(true)
                        {
                            (
                                "400 Bad Request",
                                json!({
                                    "ok": false,
                                    "error": {
                                        "code": "invalid_request",
                                        "message": "Name the task this one duplicates."
                                    }
                                }),
                            )
                        } else if st.confirm_outcome_unknown.load(Ordering::SeqCst) {
                            (
                                "409 Conflict",
                                json!({
                                    "ok": false,
                                    "error": {
                                        "code": "outcome_unknown",
                                        "message": "outcome_unknown: refresh canonical state before retrying"
                                    }
                                }),
                            )
                        } else {
                            ("200 OK", json!({ "ok": true }))
                        }
                    }
                    ("POST", path) if path == format!("/api/v2/repositories/{REPO_ID}/prds/default/actions/preview") => {
                        let is_resolve = req_json.get("action").and_then(Value::as_str) == Some("resolve_decision");
                        let missing_res = req_json
                            .get("resolution")
                            .and_then(Value::as_str)
                            .map(|s| s.trim().is_empty())
                            .unwrap_or(true);
                        if is_resolve && missing_res {
                            (
                                "400 Bad Request",
                                json!({
                                    "ok": false,
                                    "error": { "code": "invalid_request", "message": "Resolution text required." }
                                }),
                            )
                        } else {
                            (
                                "200 OK",
                                json!({
                                    "preview_id": "prev-prd-1",
                                    "title": "Resolve Decision DEC-1",
                                    "details": ["Writes resolution into PRD"],
                                    "requires_confirmation": true,
                                    "requires_reason": false,
                                    "resolutions": null
                                }),
                            )
                        }
                    }
                    ("POST", path) if path == format!("/api/v2/repositories/{REPO_ID}/prds/default/actions/confirm") => {
                        let mut rev = st.prd_revision.lock().unwrap();
                        *rev += 1;
                        (
                            "200 OK",
                            serde_json::to_value(sample_prd_doc(*rev, "# Core PRD\nResolved\n", false))
                                .unwrap(),
                        )
                    }
                    ("POST", path) if path == format!("/api/v2/repositories/{REPO_ID}/execution/preview") => {
                        *st.last_exec_req.lock().unwrap() = Some(req_json.clone());
                        let is_continue =
                            req_json.get("operation").and_then(Value::as_str) == Some("continue");
                        let has_prior = req_json
                            .get("prior_inspection_id")
                            .and_then(Value::as_str)
                            .map(|s| !s.trim().is_empty())
                            .unwrap_or(false);
                        if is_continue && !has_prior {
                            (
                                "400 Bad Request",
                                json!({
                                    "ok": false,
                                    "error": {
                                        "code": "invalid_request",
                                        "message": "Continue preview requires prior_inspection_id"
                                    }
                                }),
                            )
                        } else {
                            (
                                "200 OK",
                                json!({
                                    "preview_id": "prev-exec-1",
                                    "inspection_id": "insp-exec-1",
                                    "operation": req_json.get("operation").cloned().unwrap_or(json!("run")),
                                    "title": "Execute T010",
                                    "details": ["Runs bounded worker step"],
                                    "options": { "provider": "codex", "model": "gpt-5", "thinking": "medium" },
                                    "requires_confirmation": true
                                }),
                            )
                        }
                    }
                    ("POST", path) if path == format!("/api/v2/repositories/{REPO_ID}/execution/confirm") => (
                        "200 OK",
                        json!({
                            "inspection_id": "insp-exec-1",
                            "operation": "continue",
                            "state": "dispatched",
                            "dispatch_state": "consumed",
                            "run_id": "exec-1",
                            "task_id": "T010",
                            "local_children_stopped": false,
                            "acceptance": "pending",
                            "continuation": {
                                "state": "requires_preview",
                                "reason": "Running step",
                                "prior_run_id": null
                            }
                        }),
                    ),
                    ("POST", path) if path == format!("/api/v2/repositories/{REPO_ID}/execution/metadata/preview") => (
                        "200 OK",
                        json!({
                            "preview_id": "prev-meta-1",
                            "inspection_id": "insp-meta-1",
                            "operation": "metadata",
                            "title": "Refresh Execution Metadata",
                            "details": ["Reads provider metadata"],
                            "options": null,
                            "requires_confirmation": true
                        }),
                    ),
                    ("POST", path) if path == format!("/api/v2/repositories/{REPO_ID}/execution/metadata/confirm") => (
                        "200 OK",
                        json!({
                            "inspection_id": "insp-meta-1",
                            "operation": "metadata",
                            "state": "capabilities_ready",
                            "dispatch_state": "consumed",
                            "run_id": null,
                            "task_id": null,
                            "local_children_stopped": true,
                            "acceptance": "ready",
                            "continuation": {
                                "state": "unavailable",
                                "reason": "Metadata refreshed",
                                "prior_run_id": null
                            }
                        }),
                    ),
                    ("GET", "/api/v2/settings") => (
                        "200 OK",
                        st.settings_state.lock().unwrap().clone(),
                    ),
                    ("GET", "/api/v2/harnesses") => {
                        let s = st.settings_state.lock().unwrap().clone();
                        let active_provider = s
                            .get("llm_provider")
                            .and_then(Value::as_str)
                            .unwrap_or("agent-sdk")
                            .to_string();
                        let llm_allow_api = s
                            .get("llm_allow_api")
                            .and_then(Value::as_bool)
                            .unwrap_or(false);
                        (
                            "200 OK",
                            json!({
                                "api_version": "2.0",
                                "active_provider": active_provider,
                                "llm_allow_api": llm_allow_api,
                                "harnesses": [
                                    {
                                        "id": "agent-sdk",
                                        "label": "Claude Code (Subscription)",
                                        "billing_mode": "subscription",
                                        "recommended": true,
                                        "available": true,
                                        "configured": active_provider == "agent-sdk",
                                        "status_detail": "claude CLI available",
                                        "supports_reasoning_effort": true,
                                        "supports_tiers": true
                                    },
                                    {
                                        "id": "codex",
                                        "label": "Codex CLI (Subscription)",
                                        "billing_mode": "subscription",
                                        "recommended": true,
                                        "available": false,
                                        "configured": active_provider == "codex",
                                        "status_detail": "codex CLI not found on PATH",
                                        "supports_reasoning_effort": true,
                                        "supports_tiers": false
                                    },
                                    {
                                        "id": "agy",
                                        "label": "Antigravity (Subscription)",
                                        "billing_mode": "subscription",
                                        "recommended": true,
                                        "available": true,
                                        "configured": active_provider == "agy",
                                        "status_detail": "agy CLI available",
                                        "supports_reasoning_effort": true,
                                        "supports_tiers": false
                                    },
                                    {
                                        "id": "openai",
                                        "label": "OpenAI (API Token)",
                                        "billing_mode": "api_token",
                                        "recommended": false,
                                        "available": true,
                                        "configured": active_provider == "openai",
                                        "status_detail": "OPENAI_API_KEY set",
                                        "supports_reasoning_effort": true,
                                        "supports_tiers": false
                                    },
                                    {
                                        "id": "anthropic",
                                        "label": "Anthropic (API Token)",
                                        "billing_mode": "api_token",
                                        "recommended": false,
                                        "available": false,
                                        "configured": active_provider == "anthropic",
                                        "status_detail": "ANTHROPIC_API_KEY not set",
                                        "supports_reasoning_effort": true,
                                        "supports_tiers": true
                                    },
                                    {
                                        "id": "bedrock",
                                        "label": "AWS Bedrock (API Token)",
                                        "billing_mode": "api_token",
                                        "recommended": false,
                                        "available": false,
                                        "configured": active_provider == "bedrock",
                                        "status_detail": "AWS credentials missing",
                                        "supports_reasoning_effort": false,
                                        "supports_tiers": false
                                    },
                                    {
                                        "id": "custom",
                                        "label": "Custom OpenAI-Compatible",
                                        "billing_mode": "api_token",
                                        "recommended": false,
                                        "available": true,
                                        "configured": active_provider == "custom",
                                        "status_detail": "Custom base URL supported",
                                        "supports_reasoning_effort": false,
                                        "supports_tiers": false
                                    }
                                ]
                            }),
                        )
                    }
                    ("POST", "/api/v2/settings/preview") => {
                        *st.last_settings_preview.lock().unwrap() = Some(req_json.clone());
                        let cur = st.settings_state.lock().unwrap().clone();
                        let cur_digest = cur
                            .get("config_digest")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string();
                        let expected_digest = req_json
                            .get("expected_config_digest")
                            .and_then(Value::as_str);
                        if st.settings_conflict.load(Ordering::SeqCst)
                            || expected_digest.is_some_and(|d| d != cur_digest)
                        {
                            (
                                "409 Conflict",
                                json!({
                                    "ok": false,
                                    "error": {
                                        "code": "stale_digest",
                                        "message": "Global settings changed on disk; refresh before saving."
                                    }
                                }),
                            )
                        } else {
                            let mut diff_keys = Vec::new();
                            if let Some(obj) = req_json.as_object() {
                                for (k, v) in obj {
                                    if k == "expected_config_digest" {
                                        continue;
                                    }
                                    if k == "clear_fields" {
                                        if let Some(arr) = v.as_array() {
                                            for cf in arr {
                                                if let Some(s) = cf.as_str() {
                                                    diff_keys.push(s.to_string());
                                                }
                                            }
                                        }
                                    } else {
                                        diff_keys.push(k.clone());
                                    }
                                }
                            }
                            *st.settings_pending_patch.lock().unwrap() = Some(req_json.clone());
                            let rev_n = st.settings_rev.load(Ordering::SeqCst) + 1;
                            (
                                "200 OK",
                                json!({
                                    "api_version": "2.0",
                                    "preview_id": format!("prev-settings-{rev_n}"),
                                    "expires_at": "2026-12-07T23:00:00Z",
                                    "actor": "operator",
                                    "requires_confirmation": true,
                                    "summary": format!("Update {} global setting(s)", diff_keys.len()),
                                    "diff_keys": diff_keys,
                                    "expected_config_digest": cur_digest
                                }),
                            )
                        }
                    }
                    ("POST", "/api/v2/settings/confirm") => {
                        *st.last_settings_confirm.lock().unwrap() = Some(req_json.clone());
                        if st.settings_conflict.load(Ordering::SeqCst) {
                            (
                                "409 Conflict",
                                json!({
                                    "ok": false,
                                    "error": {
                                        "code": "stale_digest",
                                        "message": "Global settings changed on disk; refresh before saving."
                                    }
                                }),
                            )
                        } else {
                            let patch = st
                                .settings_pending_patch
                                .lock()
                                .unwrap()
                                .take()
                                .unwrap_or(json!({}));
                            let mut settings = st.settings_state.lock().unwrap();
                            let mut updated_keys = Vec::new();
                            if let (Some(obj), Some(patch_obj)) =
                                (settings.as_object_mut(), patch.as_object())
                            {
                                for (k, v) in patch_obj {
                                    if k == "expected_config_digest" {
                                        continue;
                                    }
                                    if k == "clear_fields" {
                                        if let Some(arr) = v.as_array() {
                                            for cf in arr {
                                                if let Some(field) = cf.as_str() {
                                                    obj.insert(field.to_string(), Value::Null);
                                                    updated_keys.push(field.to_string());
                                                }
                                            }
                                        }
                                    } else {
                                        obj.insert(k.clone(), v.clone());
                                        updated_keys.push(k.clone());
                                    }
                                }
                                let rev_n = st.settings_rev.fetch_add(1, Ordering::SeqCst) + 1;
                                let next_digest = format!("{:02x}", rev_n).repeat(32);
                                obj.insert("config_digest".to_string(), json!(next_digest));
                            }
                            (
                                "200 OK",
                                json!({
                                    "api_version": "2.0",
                                    "updated_keys": updated_keys,
                                    "settings": settings.clone()
                                }),
                            )
                        }
                    }
                    ("GET", path) if path.starts_with("/api/v2/events") => {
                        let frame = json!({
                            "api_version": "2.0",
                            "observed_at": "2026-12-07T16:00:01Z",
                            "repositories": [{
                                "repository_id": REPO_ID,
                                "available": true,
                                "event_count": 20,
                                "frontier_sha256": "fedcba98".repeat(8),
                                "size_bytes": 1024
                            }]
                        })
                        .to_string();
                        let resp = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\n\r\nevent: hello\ndata: {frame}\n\n"
                        );
                        let _ = socket.write_all(resp.as_bytes()).await;
                        tokio::time::sleep(Duration::from_secs(10)).await;
                        return;
                    }
                    _ => (
                        "404 Not Found",
                        json!({ "ok": false, "error": { "code": "not_found", "message": target } }),
                    ),
                };

                let body = payload.to_string();
                let resp = format!(
                    "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = socket.write_all(resp.as_bytes()).await;
            });
        }
    });

    (format!("http://{addr}"), mock)
}

#[test]
fn draft_store_atomic_permissions_symlink_hardlink_and_size_bounds() {
    let tmp = TempDirGuard::new("drafts");
    let nested_dir = tmp.path().join("private-drafts");
    let store = DraftStore::new(&nested_dir);

    let key = DraftKey::Task {
        repository_id: "../../etc".to_string(),
        prd_id: "../passwd".to_string(),
        task_id: "T/010".to_string(),
    };
    let mut draft = TaskDraft::from_inspection(&sample_inspection(1, "Original", true));
    draft.repository_id = "../../etc".to_string();
    draft.prd_id = "../passwd".to_string();
    draft.task_id = "T/010".to_string();
    draft.dirty = true;

    store.save_task_draft(&draft).expect("save task draft");
    let entries: Vec<_> = std::fs::read_dir(&nested_dir)
        .unwrap()
        .map(|e| e.unwrap().path())
        .collect();
    assert_eq!(entries.len(), 1);
    let fname = entries[0].file_name().unwrap().to_str().unwrap();
    assert!(fname.starts_with("task_") && fname.ends_with(".json"));

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let dir_mode = std::fs::symlink_metadata(&nested_dir)
            .unwrap()
            .permissions()
            .mode()
            & 0o777;
        assert_eq!(dir_mode, 0o700);
        let file_mode = std::fs::symlink_metadata(&entries[0])
            .unwrap()
            .permissions()
            .mode()
            & 0o777;
        assert_eq!(file_mode, 0o600);

        // Hardlinked draft file must be refused on read.
        let alias = nested_dir.join("hardlink_alias.json");
        std::fs::hard_link(&entries[0], &alias).expect("create hardlink");
        let hardlink_err = store.load_task_draft(&key).unwrap_err();
        assert!(hardlink_err.contains("hardlinked"));
        let _ = std::fs::remove_file(&alias);

        // Symlinked draft file must be refused on read without following target.
        let decoy = tmp.path().join("decoy.json");
        std::fs::write(&decoy, b"{}").unwrap();
        let sym_key = DraftKey::Task {
            repository_id: "repo".to_string(),
            prd_id: "default".to_string(),
            task_id: "T999".to_string(),
        };
        std::os::unix::fs::symlink(&decoy, store.path_for_key(&sym_key)).expect("symlink");
        let sym_err = store.load_task_draft(&sym_key).unwrap_err();
        assert!(sym_err.contains("symlinked"));
    }

    let loaded = store
        .load_task_draft(&key)
        .expect("load saved task draft")
        .expect("draft present");
    assert_eq!(loaded, draft);

    // Oversized draft write and oversized file read are rejected.
    let mut huge = draft.clone();
    huge.description = "x".repeat(MAX_DRAFT_BYTES + 128);
    let err = store.save_task_draft(&huge).unwrap_err();
    assert!(err.contains("exceeds maximum allowed size"));

    std::fs::write(store.path_for_key(&key), vec![b'a'; MAX_DRAFT_BYTES + 4]).unwrap();
    let read_err = store.load_task_draft(&key).unwrap_err();
    assert!(read_err.contains("exceeded byte limit"));

    store.delete(&key).expect("delete draft");
    assert!(store.load_task_draft(&key).unwrap().is_none());
    store.delete(&key).expect("idempotent delete");
}

#[test]
fn diff_parser_review_filter_revise_payload_and_cas_modal() {
    let lines = parse_unified_diff(
        "diff --git a/x.rs b/x.rs\n--- a/x.rs\n+++ b/x.rs\n@@ -1,2 +1,2 @@\n-old\n+new\n same",
    );
    assert_eq!(lines[0].kind, DiffLineKind::FileHeader);
    assert_eq!(lines[3].kind, DiffLineKind::HunkHeader);
    assert_eq!(lines[4].kind, DiffLineKind::Removed);
    assert_eq!(lines[5].kind, DiffLineKind::Added);
    assert_eq!(lines[6].kind, DiffLineKind::Context);

    // active_task_reviews excludes acceptance_invalidation + invalidated event_id rows.
    let insp = sample_inspection(1, "Canonical Title", true);
    let active = active_task_reviews(&insp);
    assert_eq!(active.len(), 3);
    assert!(active.iter().all(|r| r.get("event_id").and_then(Value::as_str) != Some("EV-OLD")));
    assert_eq!(format_reviews_summary(&insp), "3/3 PASS (3 recorded)");
    assert!(is_passing_verdict("accepted"));
    assert!(!is_passing_verdict("rejected"));
    let activity_rows = version_activity_rows(&insp);
    assert!(activity_rows.contains(&"History Totals: 1 claims · 1 evidence · 4 reviews".to_string()));
    assert!(activity_rows.contains(&"Current Claim: C170D19D0 (operator)".to_string()));
    assert!(activity_rows.contains(&"Acceptance: needs_review (accepted=false)".to_string()));

    // Empty attempt_view.current.reviews must NOT resurrect historical insp.reviews.
    let mut empty_current_insp = insp.clone();
    empty_current_insp.attempt_view = serde_json::from_value(json!({
        "current": { "claim": { "id": "C2", "claimed_by": "operator" }, "reviews": [] }
    }))
    .unwrap();
    assert!(active_task_reviews(&empty_current_insp).is_empty());

    // Empty backspace on empty fields preserves dirty == false.
    let mut empty_task_draft = TaskDraft::from_inspection(&insp);
    empty_task_draft.note.clear();
    empty_task_draft.dirty = false;
    empty_task_draft.backspace(EditorFocusField::TaskNote);
    assert!(!empty_task_draft.dirty);
    let mut empty_prd_draft = PrdDraft::from_document(&sample_prd_doc(1, "", true));
    empty_prd_draft.backspace();
    assert!(!empty_prd_draft.dirty);

    // Unchanged verification_commands is omitted; blank criteria items are stripped.
    let mut draft = TaskDraft::from_inspection(&insp);
    draft.title = "Updated Title".to_string();
    draft.acceptance_criteria.push("   ".to_string());
    let req = draft.build_revise_request(Some(&insp));
    assert!(req.verification_commands.is_none());
    assert_eq!(req.acceptance_criteria.as_ref().unwrap().len(), 1);

    // Changing verification_commands sends the normalized list.
    draft.verification_commands.push("cargo check".to_string());
    let req2 = draft.build_revise_request(Some(&insp));
    assert_eq!(req2.verification_commands.as_ref().unwrap().len(), 2);

    // Rebase preserves dirty title while updating base revision.
    let insp_v2 = sample_inspection(2, "Server Title v2", true);
    draft.rebase_onto_inspection(&insp_v2);
    assert_eq!(draft.base_revision, 2);
    assert_eq!(draft.title, "Updated Title");
    assert!(draft.dirty);

    // CAS modal validation enforces resolution -> duplicate_of -> reason -> outcome_unknown lockout.
    let mut modal = CasReadyModal {
        target: CasPreviewTarget::TaskAction {
            repository_id: REPO_ID.to_string(),
            prd_id: "default".to_string(),
            task_id: "T010".to_string(),
            action: TaskActionKind::Close,
            task_version: "0".repeat(64),
        },
        preview_id: "p-1".to_string(),
        title: "Close T010".to_string(),
        details: vec![],
        requires_confirmation: true,
        requires_reason: true,
        resolutions: vec![anvil_client::PreviewResolutionV2 {
            id: "duplicate".to_string(),
            label: "Duplicate".to_string(),
        }],
        reason: String::new(),
        selected_resolution: None,
        duplicate_of: String::new(),
        focus_field: CasModalFocusField::Reason,
        submitting: false,
        outcome_unknown_banner: None,
        error_banner: None,
    };
    assert!(!modal.can_confirm());
    assert!(modal.validation_error().unwrap().contains("resolution"));

    modal.resolutions = vec![
        anvil_client::PreviewResolutionV2 {
            id: "duplicate".to_string(),
            label: "Duplicate".to_string(),
        },
        anvil_client::PreviewResolutionV2 {
            id: "cancelled".to_string(),
            label: "Cancelled".to_string(),
        },
    ];
    modal.select_resolution_id("duplicate");
    assert_eq!(modal.selected_resolution, Some(CloseResolution::Duplicate));
    assert_eq!(modal.focus_field, CasModalFocusField::DuplicateOf);
    assert!(!modal.can_confirm());
    assert!(modal.validation_error().unwrap().contains("duplicates"));

    modal.duplicate_of = "T009".to_string();
    assert!(!modal.can_confirm());
    assert!(modal.validation_error().unwrap().contains("reason"));

    // Switching away from Duplicate clears stale duplicate_of text.
    modal.select_resolution_id("cancelled");
    assert!(modal.duplicate_of.is_empty());
    assert_eq!(modal.focus_field, CasModalFocusField::Reason);

    modal.select_resolution_id("duplicate");
    modal.duplicate_of = "T009".to_string();
    modal.reason = "Superseded by T009".to_string();
    assert!(modal.can_confirm());

    modal.outcome_unknown_banner = Some("outcome_unknown".to_string());
    assert!(!modal.can_confirm());

    // DraftProposal mutates only local TaskDraft.
    let mut local_draft = TaskDraft::from_inspection(&insp);
    let mut proposal = DraftProposal::build_for_draft(&local_draft);
    proposal.apply_to_draft(&mut local_draft);
    assert!(proposal.applied);
    assert!(local_draft.dirty);
    assert_eq!(insp.task.get("title").and_then(Value::as_str), Some("Canonical Title"));
}

#[test]
fn macos_menu_model_osascript_guard_and_notification_deduplication() {
    let inbox_v1 = sample_inbox(1);
    let model = PendingReviewMenuModel::from_inbox(&inbox_v1);
    assert_eq!(model.pending_count, 1);
    assert_eq!(model.decision_count, 1);
    assert_eq!(model.menu_bar_title(), "Anvil (2)");

    let backend = Arc::new(RecordingNotificationBackend::default());
    let mut dispatcher = NotificationDispatcher::with_backend(backend.clone());

    assert_eq!(dispatcher.notify_unseen(&inbox_v1).len(), 1);
    assert!(dispatcher.notify_unseen(&inbox_v1).is_empty());

    let inbox_v2 = sample_inbox(2);
    assert_eq!(dispatcher.notify_unseen(&inbox_v2).len(), 1);
    assert_eq!(backend.snapshot().len(), 2);

    // Argument injection guard: `--` always separates options from notification text.
    let injected = NotificationPayload {
        key: (REPO_ID.into(), "default".into(), "T010".into(), 1),
        title: "Anvil Review Required".into(),
        subtitle: "anvil · default/T010".into(),
        body: "-e badflag\nline2".into(),
    };
    let args = build_osascript_args(&injected);
    assert_eq!(args[0], "-e");
    assert_eq!(args[2], "--");
    assert_eq!(args[3], "-e badflagline2");
    assert_eq!(sanitize_notification_text("hi\nthere\x07!"), "hithere!");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn runtime_bridge_word_processor_cas_conflict_and_execution_roundtrip() {
    let tmp = TempDirGuard::new("runtime");
    let store = DraftStore::new(tmp.path());
    let (base_url, mock) = spawn_roundtrip_mock().await;

    let bridge = AnvilRuntimeBridge::start_with_drafts(AnvilClientConfig::local(&base_url), store.clone())
        .expect("start bridge");

    // 0. Wait for startup CatalogLoaded so csrf_token is initialized before writes.
    let mut saw_catalog = false;
    for _ in 0..40 {
        if let Ok(Ok(ev)) =
            tokio::time::timeout(Duration::from_millis(100), bridge.events_rx.recv()).await
            && let RuntimeEvent::CatalogLoaded(_) = ev
        {
            saw_catalog = true;
            break;
        }
    }
    assert!(saw_catalog, "received initial CatalogLoaded");

    // 1. Load task inspection
    bridge.send(RuntimeCommand::LoadTaskInspection {
        repository_id: REPO_ID.to_string(),
        prd_id: "default".to_string(),
        task_id: "T010".to_string(),
    });
    let mut loaded_insp = None;
    for _ in 0..40 {
        if let Ok(Ok(ev)) =
            tokio::time::timeout(Duration::from_millis(100), bridge.events_rx.recv()).await
            && let RuntimeEvent::TaskInspectionLoaded(insp) = ev
        {
            loaded_insp = Some(insp);
            break;
        }
    }
    let insp = loaded_insp.expect("received TaskInspectionLoaded");
    let mut draft = TaskDraft::from_inspection(&insp);
    draft.title = "Edited Title".to_string();
    draft.cycle_priority();
    assert_eq!(draft.priority, TaskPriority::Critical);

    // 2. Save local draft off-thread, then verify reload restores it cleanly.
    bridge.send(RuntimeCommand::SaveTaskDraft(draft.clone()));
    bridge.send(RuntimeCommand::LoadTaskInspection {
        repository_id: REPO_ID.to_string(),
        prd_id: "default".to_string(),
        task_id: "T010".to_string(),
    });
    let mut restored = None;
    for _ in 0..40 {
        if let Ok(Ok(ev)) =
            tokio::time::timeout(Duration::from_millis(100), bridge.events_rx.recv()).await
            && let RuntimeEvent::TaskDraftRestored(d) = ev
        {
            restored = Some(d);
            break;
        }
    }
    assert_eq!(restored.expect("restored draft").title, "Edited Title");

    // 3. CAS 409 conflict keeps dirty draft intact and refreshes latest inspection.
    mock.revise_conflict.store(true, Ordering::SeqCst);
    bridge.send(RuntimeCommand::ReviseTask {
        repository_id: REPO_ID.to_string(),
        prd_id: "default".to_string(),
        task_id: "T010".to_string(),
        request: draft.build_revise_request(Some(&insp)),
    });
    let mut conflict_msg = None;
    for _ in 0..40 {
        if let Ok(Ok(ev)) =
            tokio::time::timeout(Duration::from_millis(100), bridge.events_rx.recv()).await
            && let RuntimeEvent::TaskRevisionConflict { message, .. } = ev
        {
            conflict_msg = Some(message);
            break;
        }
    }
    assert!(conflict_msg.expect("conflict message").contains("409"));
    assert!(
        store
            .load_task_draft(&DraftKey::Task {
                repository_id: REPO_ID.to_string(),
                prd_id: "default".to_string(),
                task_id: "T010".to_string(),
            })
            .unwrap()
            .is_some()
    );

    // 4. Retry CAS save cleanly -> v1 -> v2 and verify unchanged verification_commands omitted.
    mock.revise_conflict.store(false, Ordering::SeqCst);
    bridge.send(RuntimeCommand::ReviseTask {
        repository_id: REPO_ID.to_string(),
        prd_id: "default".to_string(),
        task_id: "T010".to_string(),
        request: draft.build_revise_request(Some(&insp)),
    });
    let mut revised_insp = None;
    for _ in 0..40 {
        if let Ok(Ok(ev)) =
            tokio::time::timeout(Duration::from_millis(100), bridge.events_rx.recv()).await
            && let RuntimeEvent::TaskRevised(updated) = ev
        {
            revised_insp = Some(updated);
            break;
        }
    }
    assert_eq!(revised_insp.expect("task revised").revision, 2);
    let sent_revise = mock.last_task_revise.lock().unwrap().clone().unwrap();
    assert!(sent_revise.get("verification_commands").is_none());

    // 5. Execution Continue preview sends prior_inspection_id -> Confirm updates status.
    let exec_target = CasPreviewTarget::Execution {
        repository_id: REPO_ID.to_string(),
        prd_id: "default".to_string(),
        task_id: "T010".to_string(),
        operation: ExecutionPreviewOperation::Continue,
        task_version: "deadbeef".repeat(8),
        prior_inspection_id: Some("insp-prev-0".to_string()),
    };
    bridge.send(RuntimeCommand::RequestCasPreview(exec_target.clone()));
    let mut exec_prev_id = None;
    for _ in 0..40 {
        if let Ok(Ok(ev)) =
            tokio::time::timeout(Duration::from_millis(100), bridge.events_rx.recv()).await
            && let RuntimeEvent::CasExecutionPreviewLoaded { preview, .. } = ev
        {
            exec_prev_id = Some(preview.preview_id);
            break;
        }
    }
    bridge.send(RuntimeCommand::ConfirmCas {
        target: exec_target,
        preview_id: exec_prev_id.expect("exec preview_id"),
        reason: None,
        resolution: None,
        duplicate_of: None,
    });
    let mut saw_exec_status = false;
    for _ in 0..40 {
        if let Ok(Ok(ev)) =
            tokio::time::timeout(Duration::from_millis(100), bridge.events_rx.recv()).await
            && let RuntimeEvent::ExecutionStatusUpdated(status) = ev
        {
            assert_eq!(status.run_id.as_deref(), Some("exec-1"));
            saw_exec_status = true;
            break;
        }
    }
    assert!(saw_exec_status);

    // 6. Close Duplicate with duplicate_of -> 409 outcome_unknown hits confirm ONCE (no retry).
    mock.confirm_outcome_unknown.store(true, Ordering::SeqCst);
    bridge.send(RuntimeCommand::ConfirmCas {
        target: CasPreviewTarget::TaskAction {
            repository_id: REPO_ID.to_string(),
            prd_id: "default".to_string(),
            task_id: "T010".to_string(),
            action: TaskActionKind::Close,
            task_version: "deadbeef".repeat(8),
        },
        preview_id: "prev-task-1".to_string(),
        reason: Some("Close attempt".to_string()),
        resolution: Some(CloseResolution::Duplicate),
        duplicate_of: Some("T009".to_string()),
    });
    let mut saw_unknown = false;
    for _ in 0..40 {
        if let Ok(Ok(ev)) =
            tokio::time::timeout(Duration::from_millis(100), bridge.events_rx.recv()).await
            && let RuntimeEvent::CasOutcomeUnknown { message, .. } = ev
        {
            assert!(message.contains("outcome_unknown"));
            saw_unknown = true;
            break;
        }
    }
    assert!(saw_unknown);
    assert_eq!(mock.confirm_hits.load(Ordering::SeqCst), 1);

    // 7. Claim/Approve roundtrip + non-Duplicate Confirm trims reason and omits duplicate_of.
    bridge.send(RuntimeCommand::ConfirmCas {
        target: CasPreviewTarget::TaskAction {
            repository_id: REPO_ID.to_string(),
            prd_id: "default".to_string(),
            task_id: "T010".to_string(),
            action: TaskActionKind::Claim,
            task_version: "deadbeef".repeat(8),
        },
        preview_id: "prev-claim-1".to_string(),
        reason: None,
        resolution: None,
        duplicate_of: None,
    });
    mock.confirm_outcome_unknown.store(false, Ordering::SeqCst);
    bridge.send(RuntimeCommand::ConfirmCas {
        target: CasPreviewTarget::TaskAction {
            repository_id: REPO_ID.to_string(),
            prd_id: "default".to_string(),
            task_id: "T010".to_string(),
            action: TaskActionKind::Approve,
            task_version: "deadbeef".repeat(8),
        },
        preview_id: "prev-approve-1".to_string(),
        reason: Some("approved cleanly".to_string()),
        resolution: None,
        duplicate_of: None,
    });
    let mut claim_and_approve = 0usize;
    for _ in 0..40 {
        if let Ok(Ok(ev)) =
            tokio::time::timeout(Duration::from_millis(100), bridge.events_rx.recv()).await
            && let RuntimeEvent::CasActionConfirmed { .. } = ev
        {
            claim_and_approve += 1;
            if claim_and_approve == 2 {
                break;
            }
        }
    }
    assert_eq!(claim_and_approve, 2);
    let last_confirm = mock.last_task_confirm.lock().unwrap().clone().unwrap();
    assert!(last_confirm.get("duplicate_of").is_none());

    // 8. ResolveDecision preview -> confirm roundtrip succeeds cleanly and clears decision.
    let prd_target = CasPreviewTarget::PrdAction {
        repository_id: REPO_ID.to_string(),
        prd_id: "default".to_string(),
        action: PrdActionKind::ResolveDecision,
        expected_revision: 1,
        decision_id: Some("DEC-1".to_string()),
        resolution: Some("chmod 0600 files and 0700 dirs".to_string()),
    };
    bridge.send(RuntimeCommand::RequestCasPreview(prd_target.clone()));
    let mut prd_prev_id = None;
    for _ in 0..40 {
        if let Ok(Ok(ev)) =
            tokio::time::timeout(Duration::from_millis(100), bridge.events_rx.recv()).await
            && let RuntimeEvent::CasPreviewLoaded { preview, .. } = ev
        {
            prd_prev_id = Some(preview.preview_id);
            break;
        }
    }
    bridge.send(RuntimeCommand::ConfirmCas {
        target: prd_target,
        preview_id: prd_prev_id.expect("prd preview_id"),
        reason: None,
        resolution: None,
        duplicate_of: None,
    });
    let mut saw_prd_confirmed = false;
    for _ in 0..40 {
        if let Ok(Ok(ev)) =
            tokio::time::timeout(Duration::from_millis(100), bridge.events_rx.recv()).await
            && let RuntimeEvent::CasActionConfirmed { .. } = ev
        {
            saw_prd_confirmed = true;
            break;
        }
    }
    assert!(saw_prd_confirmed);

    // 8. RevisePrd roundtrip (now expecting revision 2 after decision resolve).
    let prd_draft = PrdDraft {
        repository_id: REPO_ID.to_string(),
        prd_id: "default".to_string(),
        base_revision: 2,
        base_source_digest: Some("digest-v2".to_string()),
        markdown: "# Core PRD\nRevised\n".to_string(),
        dirty: true,
    };
    bridge.send(RuntimeCommand::RevisePrd {
        repository_id: REPO_ID.to_string(),
        prd_id: "default".to_string(),
        request: prd_draft.build_revise_request(),
    });
    let mut saw_prd_revised = false;
    for _ in 0..40 {
        if let Ok(Ok(ev)) =
            tokio::time::timeout(Duration::from_millis(100), bridge.events_rx.recv()).await
            && let RuntimeEvent::PrdRevised(doc) = ev
        {
            assert_eq!(doc.revision, 3);
            saw_prd_revised = true;
            break;
        }
    }
    assert!(saw_prd_revised);
    assert!(mock.last_prd_revise.lock().unwrap().is_some());
    assert!(mock.last_exec_req.lock().unwrap().is_some());

    bridge.send(RuntimeCommand::Shutdown);
    drop(bridge);
}

#[gpui::test]
async fn gpui_t010_editor_cockpit_cas_modal_and_menus_roundtrip(cx: &mut TestAppContext) {
    let recorder = Arc::new(RecordingNotificationBackend::default());
    let design = DesignSystem::from_embedded().unwrap();

    cx.update(register_keybindings);
    let notifier = NotificationDispatcher::with_backend(recorder.clone());
    let (shell_entity, window_cx) = cx.add_window_view(|window, cx| {
        let view = WorkbenchShell::with_notifier(design, None, notifier, cx);
        let focus = gpui::Focusable::focus_handle(&view, cx);
        window.focus(&focus, cx);
        view
    });
    let window = window_cx.window_handle();

    let catalog_json = serde_json::from_value(json!({
        "api_version": "2.0",
        "csrf_token": "mock-csrf-token",
        "machine": { "id": "local", "label": "dev", "kind": "local" },
        "workflow": { "enabled": true, "actor": "operator", "reason": null },
        "repositories": [{
            "id": REPO_ID,
            "label": "anvil",
            "project_id": "anvil-ui-v2",
            "expected_schema_version": 28,
            "writable": true,
            "native_writer": true
        }]
    }))
    .unwrap();

    let snapshot_json = serde_json::from_value(json!({
        "api_version": "2.0",
        "observed_at": "2026-12-07T16:00:00Z",
        "machine": { "id": "local", "label": "dev", "kind": "local" },
        "repository": {
            "id": REPO_ID,
            "label": "anvil",
            "project_id": "anvil-ui-v2",
            "expected_schema_version": 28,
            "writable": true,
            "native_writer": true
        },
        "snapshot": {
            "payload": {
                "prds": [{ "ref": { "prd_id": "default" }, "title": "Core", "status": "approved" }],
                "tasks": [
                    {
                        "id": "T010",
                        "local_id": "T010",
                        "ref": { "prd_id": "default", "task_id": "T010" },
                        "title": "Task Ten",
                        "status": "needs_review",
                        "priority": "high",
                        "depends_on": []
                    },
                    {
                        "id": "T009",
                        "local_id": "T009",
                        "ref": { "prd_id": "default", "task_id": "T009" },
                        "title": "Task Nine",
                        "status": "ready",
                        "priority": "medium",
                        "depends_on": []
                    }
                ]
            }
        },
        "task_revisions": { "default:T010": 1, "default:T009": 1 },
        "task_editability": {},
        "workflow": { "versions": { "default:T010": "abcd".repeat(16) } }
    }))
    .unwrap();

    // Feed Catalog + Snapshot + PRD + Inspection + duplicate Inbox
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.handle_runtime_event(RuntimeEvent::CatalogLoaded(catalog_json), cx);
            shell.handle_runtime_event(RuntimeEvent::SnapshotLoaded(snapshot_json), cx);
            shell.handle_runtime_event(
                RuntimeEvent::PrdLoaded(sample_prd_doc(1, "# Core PRD\n", true)),
                cx,
            );
            shell.handle_runtime_event(
                RuntimeEvent::TaskInspectionLoaded(sample_inspection(1, "Task Ten", true)),
                cx,
            );
            shell.handle_runtime_event(RuntimeEvent::InboxLoaded(sample_inbox(1)), cx);
            shell.handle_runtime_event(RuntimeEvent::InboxLoaded(sample_inbox(1)), cx);
        });
    });
    cx.run_until_parked();

    cx.read(|app| {
        assert_eq!(recorder.snapshot().len(), 1);
        let menus = app.get_menus().expect("app menus set");
        assert!(menus.iter().any(|m| m.name == "Anvil (2)"));
    });

    // Focus TaskTitle inside Document tab: typing 'j'/'k' edits title, does NOT switch task!
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.set_editor_focus(Some(EditorFocusField::TaskTitle), cx);
        });
    });
    cx.run_until_parked();

    cx.simulate_keystrokes(window, "j k z backspace");
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert_eq!(s.selected_task_id.as_deref(), Some("T010"));
        assert_eq!(s.task_draft.as_ref().unwrap().title, "Task Tenjk");
        assert!(s.task_draft.as_ref().unwrap().dirty);
    });

    // Consecutive SaveDraft guard + non-409 failure recovery + Conflict Rebase onto v2.
    cx.dispatch_action(window, SaveDraft);
    cx.read(|app| {
        assert!(shell_entity.read(app).state.read(app).save_in_flight);
    });
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.handle_runtime_event(
                RuntimeEvent::TaskRevisionFailed {
                    repository_id: REPO_ID.into(),
                    prd_id: "default".into(),
                    task_id: "T010".into(),
                    message: "500 backend error".into(),
                },
                cx,
            );
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(!s.save_in_flight);
        assert_eq!(s.last_error.as_deref(), Some("500 backend error"));
    });
    cx.dispatch_action(window, SaveDraft);
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.handle_runtime_event(
                RuntimeEvent::TaskRevisionConflict {
                    repository_id: REPO_ID.into(),
                    prd_id: "default".into(),
                    task_id: "T010".into(),
                    message: "409 conflict".into(),
                },
                cx,
            );
            shell.handle_runtime_event(
                RuntimeEvent::TaskInspectionLoaded(sample_inspection(2, "Server Ten", true)),
                cx,
            );
            shell.rebase_active_draft(cx);
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        let d = s.task_draft.as_ref().unwrap();
        assert_eq!(d.base_revision, 2);
        assert_eq!(d.title, "Task Tenjk");
        assert!(!s.save_in_flight);
    });

    // Read-only task refuses focus/typing/priority/agentic apply/save!
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.discard_active_draft(cx);
            shell.handle_runtime_event(
                RuntimeEvent::TaskInspectionLoaded(sample_inspection(2, "Locked Task", false)),
                cx,
            );
            shell.set_editor_focus(Some(EditorFocusField::TaskTitle), cx);
            shell.cycle_task_priority(cx);
            shell.propose_draft_refinement(cx);
        });
    });
    cx.simulate_keystrokes(window, "x");
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(s.editor_focus.is_none());
        assert_eq!(s.task_draft.as_ref().unwrap().title, "Locked Task");
        assert!(s.draft_proposal.is_none());
    });

    // Restore editable task; verify Continue matches non-default stored ID and survives Metadata update.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.handle_runtime_event(
                RuntimeEvent::TaskInspectionLoaded(sample_inspection(2, "Editable", true)),
                cx,
            );
            shell.open_execution_preview(ExecutionPreviewOperation::Continue, cx);
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(s.cas_modal.is_none());
        assert!(s.last_error.as_deref().unwrap().contains("continuable"));
    });
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.state.update(cx, |s, _| {
                s.selected_prd_id = "named-prd".into();
                s.snapshot.as_mut().unwrap().workflow = json!({
                    "versions": { "named-prd:T010": "abcd".repeat(16) }
                })
                .as_object()
                .unwrap()
                .clone();
            });
            let exec_status: anvil_client::ExecutionStatusResponseV2 = serde_json::from_value(json!({
                "inspection_id": "insp-named-1",
                "operation": "run",
                "state": "needs_review",
                "dispatch_state": "consumed",
                "run_id": "run-named-1",
                "task_id": "named-prd:T010",
                "local_children_stopped": true,
                "acceptance": "pending",
                "continuation": { "state": "requires_preview", "reason": "continue ready", "prior_run_id": null }
            }))
            .unwrap();
            let meta_status: anvil_client::ExecutionStatusResponseV2 = serde_json::from_value(json!({
                "inspection_id": "insp-meta-1",
                "operation": "metadata",
                "state": "capabilities_ready",
                "dispatch_state": "consumed",
                "run_id": null,
                "task_id": null,
                "local_children_stopped": true,
                "acceptance": "ready",
                "continuation": { "state": "unavailable", "reason": "meta", "prior_run_id": null }
            }))
            .unwrap();
            shell.handle_runtime_event(RuntimeEvent::ExecutionStatusUpdated(exec_status), cx);
            shell.handle_runtime_event(RuntimeEvent::ExecutionStatusUpdated(meta_status), cx);
            shell.open_execution_preview(ExecutionPreviewOperation::Continue, cx);
            shell.close_cas_modal(cx);
            shell.state.update(cx, |s, _| {
                s.selected_prd_id = "default".into();
                s.snapshot.as_mut().unwrap().workflow = json!({
                    "versions": { "default:T010": "abcd".repeat(16) }
                })
                .as_object()
                .unwrap()
                .clone();
            });
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert_eq!(
            s.active_execution_status.as_ref().unwrap().inspection_id,
            "insp-named-1"
        );
        assert!(s.active_capabilities_status.is_some());
    });

    // Render task-mode ReviewEvidence and VersionsActivity cleanly before PRD editing.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.set_right_tab(RightPaneTab::ReviewEvidence, cx);
        });
    });
    cx.run_until_parked();
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.set_right_tab(RightPaneTab::VersionsActivity, cx);
        });
    });
    cx.run_until_parked();

    // Verify empty-title task validation prevents save_in_flight & records last_error.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.set_right_tab(RightPaneTab::Document, cx);
            shell.state.update(cx, |s, _| {
                let d = s.task_draft.as_mut().unwrap();
                d.title = "   ".into();
                d.dirty = true;
            });
            shell.save_active_draft(cx);
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(!s.save_in_flight);
        assert!(s.last_error.as_deref().unwrap().contains("title"));
    });

    // PRD editor consecutive Cmd+S: empty markdown refused, PrdRevisionFailed unlocks save,
    // and PrdRevised clears last_error + dirty flag + advances base_revision!
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.open_prd_editor(cx);
            shell.state.update(cx, |s, _| {
                let pd = s.prd_draft.as_mut().unwrap();
                pd.markdown = "   ".into();
                pd.dirty = true;
            });
            shell.save_active_draft(cx);
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(!s.save_in_flight);
        assert!(s.last_error.as_deref().unwrap().contains("markdown"));
    });
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.discard_active_draft(cx);
            shell.open_prd_editor(cx);
        });
    });
    cx.run_until_parked();
    cx.simulate_keystrokes(window, "a b");
    cx.dispatch_action(window, SaveDraft);
    cx.read(|app| {
        assert!(shell_entity.read(app).state.read(app).save_in_flight);
    });
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.handle_runtime_event(
                RuntimeEvent::PrdRevisionFailed {
                    repository_id: REPO_ID.into(),
                    prd_id: "default".into(),
                    message: "502 temporary error".into(),
                },
                cx,
            );
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(!s.save_in_flight);
        assert_eq!(s.last_error.as_deref(), Some("502 temporary error"));
    });
    cx.dispatch_action(window, SaveDraft);
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.handle_runtime_event(
                RuntimeEvent::PrdRevised(sample_prd_doc(2, "# Core PRD\nab", true)),
                cx,
            );
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert_eq!(s.right_tab, RightPaneTab::Document);
        assert!(!s.save_in_flight);
        assert!(s.last_error.is_none());
        assert_eq!(s.status_notice.as_deref(), Some("PRD saved (v2)"));
        assert!(!s.prd_draft.as_ref().unwrap().dirty);
        assert_eq!(s.prd_draft.as_ref().unwrap().base_revision, 2);
    });
    cx.simulate_keystrokes(window, "c");
    cx.read(|app| {
        let d = shell_entity.read(app).state.read(app).prd_draft.as_ref().unwrap();
        assert_eq!(d.base_revision, 2);
        assert_eq!(d.markdown, "# Core PRD\nabc");
        assert!(d.dirty);
    });
    cx.dispatch_action(window, ExitEditor);
    cx.run_until_parked();

    // PRD decision resolution: empty refused, typed + confirmed clears active_decision_id & input.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.set_right_tab(RightPaneTab::ReviewEvidence, cx);
            shell.open_prd_action_preview(PrdActionKind::ResolveDecision, Some("DEC-1".into()), cx);
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(s.cas_modal.is_none());
        assert!(s.last_error.as_deref().unwrap().contains("resolution"));
    });
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.focus_decision_input("DEC-1".into(), cx);
        });
    });
    cx.run_until_parked();
    cx.simulate_keystrokes(window, "y e s");
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.open_prd_action_preview(PrdActionKind::ResolveDecision, Some("DEC-1".into()), cx);
        });
    });
    // Keystroke while CAS Loading modal is open must NOT mutate prd_draft or decision_inputs!
    cx.simulate_keystrokes(window, "z");
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert_eq!(s.decision_input(REPO_ID, "default", "DEC-1"), "yes");
    });
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.handle_runtime_event(
                RuntimeEvent::CasActionConfirmed {
                    target: CasPreviewTarget::PrdAction {
                        repository_id: REPO_ID.into(),
                        prd_id: "default".into(),
                        action: PrdActionKind::ResolveDecision,
                        expected_revision: 2,
                        decision_id: Some("DEC-1".into()),
                        resolution: Some("yes".into()),
                    },
                    message: "resolved".into(),
                },
                cx,
            );
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(s.active_decision_id.is_none());
        assert_eq!(s.decision_input(REPO_ID, "default", "DEC-1"), "");
    });

    // Close -> Duplicate CAS Modal: requires duplicate_of AND reason, blocks close while submitting.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            let target = CasPreviewTarget::TaskAction {
                repository_id: REPO_ID.to_string(),
                prd_id: "default".to_string(),
                task_id: "T010".to_string(),
                action: TaskActionKind::Close,
                task_version: "abcd".repeat(16),
            };
            shell.state.update(cx, |s, _| {
                s.cas_modal = Some(CasModalState::Loading {
                    target: target.clone(),
                    label: "Close".into(),
                });
            });
            shell.handle_runtime_event(
                RuntimeEvent::CasPreviewLoaded {
                    target,
                    preview: serde_json::from_value(json!({
                        "preview_id": "p-close",
                        "title": "Close T010",
                        "details": ["Marks T010 closed"],
                        "requires_confirmation": true,
                        "requires_reason": true,
                        "resolutions": [{ "id": "duplicate", "label": "Duplicate" }]
                    }))
                    .unwrap(),
                },
                cx,
            );
        });
    });
    cx.run_until_parked();

    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.select_cas_resolution("duplicate", cx);
        });
    });
    cx.run_until_parked();
    // Selecting Duplicate focused DuplicateOf: type T009, then switch to Reason and type "dupe"
    cx.simulate_keystrokes(window, "T 0 0 9");
    cx.dispatch_action(window, ConfirmCas);
    cx.read(|app| {
        let Some(CasModalState::Ready(ready)) = &shell_entity.read(app).state.read(app).cas_modal
        else {
            panic!("modal stays open until reason filled");
        };
        assert!(!ready.submitting);
        assert_eq!(ready.duplicate_of, "T009");
        assert!(ready.error_banner.is_some());
    });

    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.focus_cas_field(CasModalFocusField::Reason, cx);
        });
    });
    cx.run_until_parked();
    cx.simulate_keystrokes(window, "space d u p e space");
    // Exercise confirm_cas_modal trimming & non-duplicate duplicate_of omission before final submit:
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.select_cas_resolution("cancelled", cx);
        });
    });
    cx.read(|app| {
        let Some(CasModalState::Ready(ready)) = &shell_entity.read(app).state.read(app).cas_modal
        else {
            panic!("modal present");
        };
        assert!(ready.duplicate_of.is_empty());
        assert_eq!(ready.reason.trim(), "dupe");
    });
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.select_cas_resolution("duplicate", cx);
            shell.state.update(cx, |s, _| {
                if let Some(CasModalState::Ready(r)) = &mut s.cas_modal {
                    r.duplicate_of = " T009 ".into();
                }
            });
        });
    });
    cx.dispatch_action(window, ConfirmCas);
    // TogglePalette (Cmd+K), Escape/close_cas_modal, and mismatched CasActionError must NOT clear submitting!
    cx.dispatch_action(window, TogglePalette);
    cx.dispatch_action(window, ExitEditor);
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.handle_runtime_event(
                RuntimeEvent::CasActionError {
                    target: None,
                    preview_id: Some("stale-other-preview".into()),
                    is_conflict: false,
                    message: "stale failure".into(),
                },
                cx,
            );
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(!s.palette_open);
        let Some(CasModalState::Ready(ready)) = &s.cas_modal
        else {
            panic!("modal must remain open while submitting");
        };
        assert_eq!(ready.reason.trim(), "dupe");
        assert_eq!(ready.duplicate_of.trim(), "T009");
        assert!(ready.error_banner.is_none());
        assert!(ready.submitting);
        assert!(!ready.can_confirm());
    });

    // Inject matching CasOutcomeUnknown -> clears submitting & locks confirm.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.handle_runtime_event(
                RuntimeEvent::CasOutcomeUnknown {
                    preview_id: "p-close".into(),
                    message: "outcome_unknown: please refresh".into(),
                },
                cx,
            );
        });
    });
    cx.read(|app| {
        let Some(CasModalState::Ready(ready)) = &shell_entity.read(app).state.read(app).cas_modal
        else {
            panic!("modal stays open on outcome_unknown");
        };
        assert!(!ready.submitting);
        assert!(!ready.can_confirm());
        assert!(ready.outcome_unknown_banner.is_some());
    });

    // Verify OpenInbox switches lens and clears editing state cleanly.
    cx.dispatch_action(window, ExitEditor);
    cx.dispatch_action(window, OpenInbox);
    cx.run_until_parked();
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(s.cas_modal.is_none());
        assert!(s.editor_focus.is_none());
    });
}

#[test]
fn settings_draft_diff_clear_fields_and_api_guard() {
    let server: anvil_client::GlobalSettingsResponseV2 =
        serde_json::from_value(initial_mock_settings()).unwrap();
    let mut draft = SettingsDraft::from_settings(&server);
    assert!(draft.build_preview_request(&server).is_none());

    // Whitespace-only strings normalize to clear_fields when previously set; unchanged whitespace stays no-op.
    draft.default_actor = "  operator  ".into();
    assert!(draft.build_preview_request(&server).is_none());

    draft.llm_model = "   ".into();
    draft.default_actor = String::new();
    draft.llm_tier = None;
    draft.score_ceiling = None;
    draft.llm_reasoning_effort = LlmReasoningEffortV2::High;
    draft.auto_expand = false;
    draft.auto_expand_threshold = 2;

    let req = draft
        .build_preview_request(&server)
        .expect("diff should produce preview request");
    assert_eq!(req.expected_config_digest.as_deref(), Some(server.config_digest.as_str()));
    assert_eq!(req.llm_reasoning_effort, Some(LlmReasoningEffortV2::High));
    assert_eq!(req.auto_expand, Some(false));
    assert_eq!(req.auto_expand_threshold, Some(2));
    assert!(req.llm_model.is_none());
    assert!(req.default_actor.is_none());
    assert!(req.llm_tier.is_none());
    assert!(req.score_ceiling.is_none());
    assert!(req.llm_provider.is_none());
    assert_eq!(
        req.clear_fields,
        vec![
            ClearableSettingFieldV2::ScoreCeiling,
            ClearableSettingFieldV2::LlmTier,
            ClearableSettingFieldV2::LlmModel,
            ClearableSettingFieldV2::DefaultActor,
        ]
    );

    // Clearing provider + bedrock/custom fields works cleanly too.
    draft.llm_provider = None;
    let req2 = draft.build_preview_request(&server).unwrap();
    assert!(req2.clear_fields.contains(&ClearableSettingFieldV2::LlmProvider));

    // llm_allow_api guard blocks API-token providers until opted in.
    let mut modal_state = SettingsModalState {
        draft: Some(SettingsDraft::from_settings(&server)),
        ..Default::default()
    };
    assert!(!modal_state.is_api_provider_blocked());
    for api_provider in [
        LlmProviderNameV2::Openai,
        LlmProviderNameV2::Anthropic,
        LlmProviderNameV2::Bedrock,
        LlmProviderNameV2::Custom,
    ] {
        modal_state.draft.as_mut().unwrap().llm_provider = Some(api_provider);
        assert!(modal_state.is_api_provider_blocked());
    }
    modal_state.draft.as_mut().unwrap().llm_allow_api = true;
    assert!(!modal_state.is_api_provider_blocked());
}

async fn pump_until(
    cx: &mut TestAppContext,
    shell_entity: &gpui::Entity<WorkbenchShell>,
    bridge: &Arc<AnvilRuntimeBridge>,
    pred: fn(&anvil_desktop::state::AppState) -> bool,
) -> bool {
    let executor = cx.background_executor.clone();
    for _ in 0..50 {
        executor.timer(Duration::from_millis(20)).await;
        cx.update(|app| {
            shell_entity.update(app, |shell, cx| {
                while let Ok(ev) = bridge.events_rx.try_recv() {
                    shell.handle_runtime_event(ev, cx);
                }
            });
        });
        cx.run_until_parked();
        let done = cx.read(|app| pred(shell_entity.read(app).state.read(app)));
        if done {
            return true;
        }
    }
    false
}

#[gpui::test]
async fn gpui_t003_settings_load_preview_confirm_and_conflict_recovery(cx: &mut TestAppContext) {
    let rt = tokio::runtime::Runtime::new().unwrap();
    let (base_url, mock) = rt.block_on(spawn_roundtrip_mock());

    let tmp = TempDirGuard::new("gpui-settings");
    let store = DraftStore::new(tmp.path());
    let bridge = Arc::new(
        AnvilRuntimeBridge::start_with_drafts(AnvilClientConfig::local(&base_url), store)
            .expect("start bridge"),
    );

    cx.update(register_keybindings);
    let design = DesignSystem::from_embedded().unwrap();
    let (shell_entity, window_cx) = cx.add_window_view(|window, cx| {
        let view = WorkbenchShell::with_bridge_manual_pump(
            design,
            Arc::clone(&bridge),
            NotificationDispatcher::with_backend(Arc::new(RecordingNotificationBackend::default())),
            cx,
        );
        let focus = gpui::Focusable::focus_handle(&view, cx);
        window.focus(&focus, cx);
        view
    });
    let window = window_cx.window_handle();

    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            s.catalog.is_some() && s.snapshot.is_some()
        })
        .await,
        "initial catalog + snapshot loaded"
    );

    // 1. Open Global Settings via Command Palette -> fetches GET /api/v2/settings + GET /api/v2/harnesses.
    cx.dispatch_action(window, TogglePalette);
    cx.run_until_parked();
    cx.simulate_keystrokes(window, "s e t t i n g s");
    cx.dispatch_action(window, PaletteConfirm);
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            s.settings.is_open && !s.settings.loading && s.settings.harnesses.is_some()
        })
        .await,
        "settings + harnesses loaded"
    );

    // Verify subscription vs opt-in API-token grouping and missing CLI status detail.
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(!s.palette_open);
        let harnesses = s.settings.harnesses.as_ref().unwrap();
        let sub_ids: Vec<HarnessIdV2> = harnesses
            .harnesses
            .iter()
            .filter(|h| h.billing_mode == HarnessBillingModeV2::Subscription)
            .map(|h| h.id)
            .collect();
        let api_ids: Vec<HarnessIdV2> = harnesses
            .harnesses
            .iter()
            .filter(|h| h.billing_mode == HarnessBillingModeV2::ApiToken)
            .map(|h| h.id)
            .collect();
        assert_eq!(
            sub_ids,
            vec![HarnessIdV2::AgentSdk, HarnessIdV2::Codex, HarnessIdV2::Agy]
        );
        assert_eq!(
            api_ids,
            vec![
                HarnessIdV2::Openai,
                HarnessIdV2::Anthropic,
                HarnessIdV2::Bedrock,
                HarnessIdV2::Custom
            ]
        );
        let codex = harnesses
            .harnesses
            .iter()
            .find(|h| h.id == HarnessIdV2::Codex)
            .unwrap();
        assert!(!codex.available);
        assert!(codex.status_detail.contains("not found"));
    });

    // 2. While Settings modal is open, NextTask / ViewColumns / SaveDraft / TogglePalette are blocked.
    cx.dispatch_action(window, NextTask);
    cx.dispatch_action(window, ViewColumns);
    cx.dispatch_action(window, SaveDraft);
    cx.dispatch_action(window, TogglePalette);
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert_eq!(s.left_view, LeftViewMode::Stages);
        assert!(!s.palette_open);
        assert!(!s.save_in_flight);
    });

    // 3. llm_allow_api guard blocks selecting API-token providers while disabled.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.set_settings_provider(LlmProviderNameV2::Openai, cx);
        });
    });
    cx.read(|app| {
        let draft = shell_entity
            .read(app)
            .state
            .read(app)
            .settings
            .draft
            .as_ref()
            .unwrap();
        assert_eq!(draft.llm_provider, Some(LlmProviderNameV2::AgentSdk));
    });

    // 4. Switch to subscription provider + guardrails + clear DefaultActor & replace LlmModel via keystrokes.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.set_settings_provider(LlmProviderNameV2::Agy, cx);
            shell.set_settings_tier(Some(LlmTierNameV2::Opus), cx);
            shell.set_settings_effort(LlmReasoningEffortV2::High, cx);
            shell.toggle_settings_auto_expand(cx);
            shell.set_settings_auto_expand_threshold(2, cx);
            shell.set_settings_score_ceiling(Some(5), cx);
            shell.focus_settings_field(SettingsTextField::DefaultActor, cx);
        });
    });
    cx.run_until_parked();
    // Clear "operator" (8 chars) using Backspace keystrokes.
    cx.simulate_keystrokes(
        window,
        "backspace backspace backspace backspace backspace backspace backspace backspace",
    );
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.focus_settings_field(SettingsTextField::LlmModel, cx);
        });
    });
    cx.run_until_parked();
    // Clear "claude-sonnet-4-5" (17 chars) and type "gemini-2.5-pro".
    for _ in 0..17 {
        cx.simulate_keystrokes(window, "backspace");
    }
    cx.simulate_keystrokes(window, "g e m i n i - 2 . 5 - p r o");

    cx.read(|app| {
        let draft = shell_entity
            .read(app)
            .state
            .read(app)
            .settings
            .draft
            .as_ref()
            .unwrap();
        assert_eq!(draft.llm_provider, Some(LlmProviderNameV2::Agy));
        assert_eq!(draft.llm_tier, Some(LlmTierNameV2::Opus));
        assert_eq!(draft.llm_reasoning_effort, LlmReasoningEffortV2::High);
        assert!(!draft.auto_expand);
        assert_eq!(draft.auto_expand_threshold, 2);
        assert_eq!(draft.score_ceiling, Some(5));
        assert_eq!(draft.default_actor, "");
        assert_eq!(draft.llm_model, "gemini-2.5-pro");
    });

    // 5. Preview -> Discard -> Preview -> Confirm persistence roundtrip.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.preview_settings_update(cx);
        });
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            !s.settings.busy && s.settings.pending_preview.is_some()
        })
        .await,
        "settings preview loaded"
    );
    let preview_req = mock.last_settings_preview.lock().unwrap().clone().unwrap();
    assert_eq!(preview_req["llm_provider"], json!("agy"));
    assert_eq!(preview_req["clear_fields"], json!(["default_actor"]));
    assert!(preview_req.get("llm_allow_api").is_none());

    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.discard_settings_preview(cx);
        });
    });
    cx.read(|app| {
        assert!(
            shell_entity
                .read(app)
                .state
                .read(app)
                .settings
                .pending_preview
                .is_none()
        );
    });

    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.preview_settings_update(cx);
        });
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            !s.settings.busy && s.settings.pending_preview.is_some()
        })
        .await
    );
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.confirm_settings_update(cx);
        });
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            !s.settings.busy
                && s.settings.pending_preview.is_none()
                && s.settings.status_message.is_some()
        })
        .await,
        "settings confirm persisted"
    );
    assert!(mock.last_settings_confirm.lock().unwrap().is_some());

    // Close via Escape (ExitEditor) and reopen to verify persisted reload from server.
    cx.dispatch_action(window, ExitEditor);
    cx.read(|app| {
        assert!(!shell_entity.read(app).state.read(app).settings.is_open);
    });
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.open_settings_modal(cx);
        });
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            s.settings.is_open && !s.settings.loading
        })
        .await
    );
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        let loaded = s.settings.settings.as_ref().unwrap();
        assert_eq!(loaded.llm_provider, Some(LlmProviderNameV2::Agy));
        assert_eq!(loaded.llm_model.as_deref(), Some("gemini-2.5-pro"));
        assert_eq!(loaded.default_actor, None);
        assert_eq!(loaded.score_ceiling, Some(5));
        assert!(!loaded.auto_expand);
        assert_eq!(loaded.auto_expand_threshold, 2);
    });

    // 6. Opt in to llm_allow_api -> hit 409 stale_digest -> Refresh recovers -> Confirm succeeds.
    mock.settings_conflict.store(true, Ordering::SeqCst);
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.toggle_settings_allow_api(cx);
            shell.set_settings_provider(LlmProviderNameV2::Custom, cx);
            shell.focus_settings_field(SettingsTextField::CustomBaseUrl, cx);
        });
    });
    cx.run_until_parked();
    cx.simulate_keystrokes(window, "h t t p s : / / e x a m p l e . t e s t / v 1");
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.preview_settings_update(cx);
        });
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            !s.settings.busy && s.settings.conflict_detected
        })
        .await,
        "409 conflict surfaced"
    );
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(s.settings.conflict_detected);
        assert!(s.settings.pending_preview.is_none());
        assert!(s.settings.error_message.as_deref().unwrap().contains("409"));
    });

    // Recover by refreshing settings and re-applying opt-in custom provider.
    mock.settings_conflict.store(false, Ordering::SeqCst);
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.open_settings_modal(cx);
        });
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            !s.settings.loading && !s.settings.conflict_detected
        })
        .await,
        "refresh cleared 409 conflict"
    );
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.toggle_settings_allow_api(cx);
            shell.set_settings_provider(LlmProviderNameV2::Custom, cx);
            shell.preview_settings_update(cx);
        });
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            !s.settings.busy && s.settings.pending_preview.is_some()
        })
        .await
    );
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.confirm_settings_update(cx);
        });
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            !s.settings.busy
                && s.settings.pending_preview.is_none()
                && s.settings.status_message.is_some()
        })
        .await
    );
    cx.read(|app| {
        let loaded = shell_entity
            .read(app)
            .state
            .read(app)
            .settings
            .settings
            .as_ref()
            .unwrap();
        assert!(loaded.llm_allow_api);
        assert_eq!(loaded.llm_provider, Some(LlmProviderNameV2::Custom));
    });

    bridge.send(RuntimeCommand::Shutdown);
    drop(bridge);
}

#[test]
fn host_profile_store_persists_0600_refuses_symlinks_traversal_and_unsafe_urls() {
    for bad_url in [
        "http://localhost:8780",
        "https://localhost:8780",
        "https://sub.localhost:8780",
        "http://127.0.0.1:0",
        "http://127.0.0.1:8780\\sub",
        "http://127.0.0.1:8780 extra",
        "http://example.test:8780",
        "http://192.168.1.50:8780",
        "http://[::1]:8780",
        "http://user@127.0.0.1:8780",
        "http://user:pass@127.0.0.1:8780",
        "http://127.0.0.1:8780/prefix",
        "http://127.0.0.1:8780?q=1",
        "http://127.0.0.1:8780#frag",
        "ftp://127.0.0.1:8780",
        "javascript:alert(1)",
        "",
    ] {
        assert!(
            anvil_client::validate_endpoint(bad_url).is_err(),
            "anvil_client should reject {bad_url:?}"
        );
        assert!(
            HostProfile::new("bad", "Bad Host", bad_url, None).is_err(),
            "HostProfile should reject {bad_url:?}"
        );
    }

    let p1 = HostProfile::new("local", "Local Controller", "http://127.0.0.1:8780/", None)
        .expect("loopback http accepted");
    assert_eq!(p1.base_url, "http://127.0.0.1:8780");

    let p2 = HostProfile::new(
        "remote-node",
        "Remote Node",
        "https://host-b.example.test/",
        Some("secret-bearer-token-123".to_string()),
    )
    .expect("https profile accepted");
    assert_eq!(p2.base_url, "https://host-b.example.test");
    let dbg = format!("{p2:?}");
    assert!(!dbg.contains("secret-bearer-token-123"));
    assert!(dbg.contains("[REDACTED]"));

    let p3 = HostProfile::new(
        "synthetic-cgnat",
        "Synthetic HTTPS",
        "https://100.64.0.10:8443",
        None,
    )
    .expect("https synthetic IP accepted");
    assert_eq!(p3.base_url, "https://100.64.0.10:8443");

    // Reject whitespace/control chars in bearer tokens.
    assert!(
        HostProfile::new(
            "bad-tok",
            "Bad Token",
            "https://host-b.example.test",
            Some("bad token".to_string())
        )
        .is_err()
    );
    assert!(
        HostProfile::new(
            "bad-crlf",
            "Bad CRLF",
            "https://host-b.example.test",
            Some("tok\r\nX: 1".to_string())
        )
        .is_err()
    );

    let tmp = TempDirGuard::new("hosts");
    assert!(HostProfileStore::new(tmp.path().join("../escape.json")).is_err());

    let store_path = tmp.path().join("config").join("anvil").join("workbench-hosts.json");
    let store = HostProfileStore::new(&store_path).expect("valid store path");
    assert_eq!(store.load().expect("missing file ok"), None);

    let hosts_file = WorkbenchHostsFile {
        schema_version: 1,
        active_host_id: Some("remote-node".to_string()),
        hosts: vec![p1.clone(), p2.clone()],
    };
    store.save(&hosts_file).expect("atomic save succeeds");

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let file_mode = std::fs::symlink_metadata(&store_path)
            .unwrap()
            .permissions()
            .mode()
            & 0o777;
        assert_eq!(file_mode, 0o600);
        let dir_mode = std::fs::symlink_metadata(store_path.parent().unwrap())
            .unwrap()
            .permissions()
            .mode()
            & 0o777;
        assert_eq!(dir_mode, 0o700);
    }

    let left_tmps: Vec<_> = std::fs::read_dir(store_path.parent().unwrap())
        .unwrap()
        .filter_map(|e| e.ok())
        .filter(|e| e.file_name().to_string_lossy().starts_with(".tmp_"))
        .collect();
    assert!(left_tmps.is_empty(), "no leftover temp files");

    let reloaded = store
        .load()
        .expect("load saved hosts")
        .expect("saved file present");
    assert_eq!(reloaded, hosts_file);

    // Oversized file refusal.
    let huge_path = tmp.path().join("huge-hosts.json");
    std::fs::write(&huge_path, vec![b' '; MAX_HOSTS_FILE_BYTES + 16]).unwrap();
    let huge_store = HostProfileStore::new(&huge_path).unwrap();
    assert!(huge_store.load().is_err());

    // Symlink target & symlink parent directory refusal.
    #[cfg(unix)]
    {
        let symlink_target = tmp.path().join("symlink-hosts.json");
        std::os::unix::fs::symlink(&store_path, &symlink_target).unwrap();
        let sym_store = HostProfileStore::new(&symlink_target).unwrap();
        assert!(sym_store.load().is_err());
        assert!(sym_store.save(&hosts_file).is_err());

        let symlink_dir = tmp.path().join("symlink-dir");
        std::os::unix::fs::symlink(store_path.parent().unwrap(), &symlink_dir).unwrap();
        let sym_dir_store = HostProfileStore::new(symlink_dir.join("workbench-hosts.json")).unwrap();
        assert!(sym_dir_store.load().is_err());
        assert!(sym_dir_store.save(&hosts_file).is_err());
    }
}

struct HostFixtureSpec {
    repo_id: &'static str,
    repo_label: &'static str,
    prd_id: &'static str,
    task_id: &'static str,
    task_title: &'static str,
    inbox_count: u64,
    default_actor: &'static str,
    llm_model: &'static str,
    frontier_count: u64,
    frontier_sha_char: char,
    expected_bearer: Option<&'static str>,
}

struct HostMockStats {
    sse_opened: AtomicUsize,
    sse_active: AtomicUsize,
    authorized_requests: AtomicUsize,
    unauthorized_requests: AtomicUsize,
}

impl Default for HostMockStats {
    fn default() -> Self {
        Self {
            sse_opened: AtomicUsize::new(0),
            sse_active: AtomicUsize::new(0),
            authorized_requests: AtomicUsize::new(0),
            unauthorized_requests: AtomicUsize::new(0),
        }
    }
}

async fn spawn_distinct_host_mock(spec: HostFixtureSpec) -> (String, Arc<HostMockStats>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let stats = Arc::new(HostMockStats::default());
    let stats_srv = Arc::clone(&stats);
    let spec = Arc::new(spec);

    tokio::spawn(async move {
        while let Ok((mut socket, _)) = listener.accept().await {
            let stats_conn = Arc::clone(&stats_srv);
            let spec_conn = Arc::clone(&spec);
            tokio::spawn(async move {
                let mut reader = BufReader::new(&mut socket);
                let mut first = String::new();
                if reader.read_line(&mut first).await.unwrap_or(0) == 0 {
                    return;
                }
                let mut parts = first.split_whitespace();
                let method = parts.next().unwrap_or("").to_string();
                let target = parts.next().unwrap_or("").to_string();

                let mut auth_header: Option<String> = None;
                let mut content_length = 0usize;
                loop {
                    let mut line = String::new();
                    if reader.read_line(&mut line).await.unwrap_or(0) == 0 {
                        break;
                    }
                    let trimmed = line.trim_end_matches(['\r', '\n']);
                    if trimmed.is_empty() {
                        break;
                    }
                    if let Some((k, v)) = trimmed.split_once(':') {
                        if k.eq_ignore_ascii_case("authorization") {
                            auth_header = Some(v.trim().to_string());
                        } else if k.eq_ignore_ascii_case("content-length") {
                            content_length = v.trim().parse::<usize>().unwrap_or(0);
                        }
                    }
                }
                if content_length > 0 {
                    let mut body = vec![0u8; content_length];
                    let _ = reader.read_exact(&mut body).await;
                }

                if let Some(expected_tok) = spec_conn.expected_bearer {
                    let expected = format!("Bearer {expected_tok}");
                    if auth_header.as_deref() == Some(expected.as_str()) {
                        stats_conn.authorized_requests.fetch_add(1, Ordering::SeqCst);
                    } else {
                        stats_conn
                            .unauthorized_requests
                            .fetch_add(1, Ordering::SeqCst);
                        let body = br#"{"ok":false,"error":{"code":"unauthorized","message":"missing bearer"}}"#;
                        let head = format!(
                            "HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                            body.len()
                        );
                        let _ = socket.write_all(head.as_bytes()).await;
                        let _ = socket.write_all(body).await;
                        return;
                    }
                }

                if method == "GET" && target == "/api/v2/events" {
                    stats_conn.sse_opened.fetch_add(1, Ordering::SeqCst);
                    stats_conn.sse_active.fetch_add(1, Ordering::SeqCst);
                    let head = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n";
                    if socket.write_all(head.as_bytes()).await.is_err() {
                        stats_conn.sse_active.fetch_sub(1, Ordering::SeqCst);
                        return;
                    }
                    let hello = json!({
                        "api_version": "2.0",
                        "observed_at": "2026-12-07T18:00:00Z",
                        "repositories": [{
                            "repository_id": spec_conn.repo_id,
                            "available": true,
                            "event_count": spec_conn.frontier_count,
                            "frontier_sha256": spec_conn.frontier_sha_char.to_string().repeat(64),
                            "size_bytes": 2048
                        }]
                    });
                    if socket
                        .write_all(format!("event: hello\ndata: {hello}\n\n").as_bytes())
                        .await
                        .is_err()
                        || socket.flush().await.is_err()
                    {
                        stats_conn.sse_active.fetch_sub(1, Ordering::SeqCst);
                        return;
                    }
                    // Keep SSE stream open until client closes its TCP connection.
                    let (mut rd, mut wr) = socket.into_split();
                    let mut read_buf = [0u8; 16];
                    loop {
                        tokio::select! {
                            res = rd.read(&mut read_buf) => {
                                if matches!(res, Ok(0) | Err(_)) {
                                    break;
                                }
                            }
                            _ = tokio::time::sleep(Duration::from_millis(25)) => {
                                if wr.write_all(b": keepalive\n\n").await.is_err()
                                    || wr.flush().await.is_err()
                                {
                                    break;
                                }
                            }
                        }
                    }
                    stats_conn.sse_active.fetch_sub(1, Ordering::SeqCst);
                    return;
                }

                let (status, body) = match (method.as_str(), target.as_str()) {
                    ("GET", "/api/v2/catalog") => (
                        200,
                        json!({
                            "api_version": "2.0",
                            "machine": { "id": spec_conn.default_actor, "label": spec_conn.repo_label, "kind": "local" },
                            "repositories": [{
                                "id": spec_conn.repo_id,
                                "label": spec_conn.repo_label,
                                "project_id": spec_conn.prd_id,
                                "expected_schema_version": 28,
                                "writable": true,
                                "native_writer": true
                            }],
                            "workflow": { "enabled": true, "actor": spec_conn.default_actor, "reason": null },
                            "csrf_token": format!("csrf-{}", spec_conn.default_actor)
                        }),
                    ),
                    ("GET", "/api/v2/inbox") => (
                        200,
                        json!({
                            "api_version": "2.0",
                            "observed_at": "2026-12-07T18:00:00Z",
                            "tasks": [{
                                "repository_id": spec_conn.repo_id,
                                "repository_label": spec_conn.repo_label,
                                "project_id": spec_conn.prd_id,
                                "prd_id": spec_conn.prd_id,
                                "task_id": spec_conn.task_id,
                                "stored_task_id": format!("{}:{}", spec_conn.prd_id, spec_conn.task_id),
                                "title": spec_conn.task_title,
                                "priority": "high",
                                "updated_at": "2026-12-07T18:00:00Z",
                                "revision": 1,
                                "has_evidence": false,
                                "actions": []
                            }],
                            "decisions": [],
                            "repository_errors": [],
                            "summary": {
                                "repositories_total": 1,
                                "repositories_ok": 1,
                                "repositories_failed": 0,
                                "needs_review_count": spec_conn.inbox_count,
                                "decision_count": 0
                            }
                        }),
                    ),
                    ("GET", p) if p == format!("/api/v2/repositories/{}/snapshot", spec_conn.repo_id) => (
                        200,
                        json!({
                            "api_version": "2.0",
                            "observed_at": "2026-12-07T18:00:00Z",
                            "machine": { "id": spec_conn.default_actor, "label": spec_conn.repo_label, "kind": "local" },
                            "repository": {
                                "id": spec_conn.repo_id,
                                "label": spec_conn.repo_label,
                                "project_id": spec_conn.prd_id,
                                "expected_schema_version": 28,
                                "writable": true,
                                "native_writer": true
                            },
                            "snapshot": {
                                "payload": {
                                    "prds": [{ "ref": { "prd_id": spec_conn.prd_id }, "title": spec_conn.repo_label, "status": "approved" }],
                                    "tasks": [{
                                        "ref": { "prd_id": spec_conn.prd_id, "task_id": spec_conn.task_id },
                                        "local_id": spec_conn.task_id,
                                        "title": spec_conn.task_title,
                                        "status": "needs_review",
                                        "priority": "high",
                                        "dependency_refs": []
                                    }]
                                }
                            },
                            "task_revisions": { format!("{}:{}", spec_conn.prd_id, spec_conn.task_id): 1 },
                            "task_editability": {},
                            "workflow": { "enabled": true }
                        }),
                    ),
                    ("GET", p) if p == format!("/api/v2/repositories/{}/prds/{}", spec_conn.repo_id, spec_conn.prd_id) => (
                        200,
                        json!({
                            "api_version": "2.0",
                            "repository_id": spec_conn.repo_id,
                            "prd_id": spec_conn.prd_id,
                            "title": spec_conn.repo_label,
                            "status": "approved",
                            "revision": 1,
                            "is_default": false,
                            "content_available": true,
                            "source_digest": "d1",
                            "content_digest": "c1",
                            "source_size_bytes": 16,
                            "markdown": format!("# {}", spec_conn.repo_label),
                            "decisions": [],
                            "counts_by_kind": {}
                        }),
                    ),
                    ("GET", p) if p.starts_with(&format!("/api/v2/repositories/{}/bundles", spec_conn.repo_id)) => (
                        200,
                        json!({
                            "api_version": "2.0",
                            "repository_id": spec_conn.repo_id,
                            "project_id": spec_conn.prd_id,
                            "prd_id": spec_conn.prd_id,
                            "plans": [],
                            "truncated": false,
                            "pagination": {}
                        }),
                    ),
                    ("GET", p) if p == format!(
                        "/api/v2/repositories/{}/tasks/{}/{}/inspection",
                        spec_conn.repo_id, spec_conn.prd_id, spec_conn.task_id
                    ) => (
                        200,
                        json!({
                            "api_version": "2.0",
                            "repository_id": spec_conn.repo_id,
                            "prd_id": spec_conn.prd_id,
                            "task_id": spec_conn.task_id,
                            "stored_task_id": format!("{}:{}", spec_conn.prd_id, spec_conn.task_id),
                            "revision": 1,
                            "editable": false,
                            "editability_reason": "in review",
                            "task": {
                                "id": spec_conn.task_id,
                                "title": spec_conn.task_title,
                                "description": "Host switch verification task",
                                "status": "needs_review",
                                "priority": "high"
                            },
                            "actions": [],
                            "execution": { "state": "idle", "can_run": false, "can_continue": false },
                            "evidence": null,
                            "attempt_view": {},
                            "evidence_preflight": {},
                            "reviews": [],
                            "git_diff": { "available": false }
                        }),
                    ),
                    ("GET", "/api/v2/settings") => (
                        200,
                        json!({
                            "api_version": "2.0",
                            "exists": true,
                            "writable": true,
                            "llm_provider": "agent-sdk",
                            "llm_allow_api": false,
                            "llm_model": spec_conn.llm_model,
                            "llm_tier": "sonnet",
                            "llm_reasoning_effort": "medium",
                            "auto_expand": true,
                            "auto_expand_threshold": 4,
                            "score_ceiling": null,
                            "default_actor": spec_conn.default_actor,
                            "bedrock_region": null,
                            "bedrock_profile": null,
                            "custom_base_url": null,
                            "custom_api_key_env": null,
                            "config_digest": spec_conn.frontier_sha_char.to_string().repeat(64)
                        }),
                    ),
                    ("GET", "/api/v2/harnesses") => (
                        200,
                        json!({
                            "api_version": "2.0",
                            "active_provider": "agent-sdk",
                            "llm_allow_api": false,
                            "harnesses": [{
                                "id": "agent-sdk",
                                "label": "Claude Code (Subscription)",
                                "billing_mode": "subscription",
                                "recommended": true,
                                "available": true,
                                "configured": true,
                                "status_detail": "Ready",
                                "supports_reasoning_effort": true,
                                "supports_tiers": true
                            }]
                        }),
                    ),
                    ("GET", "/api/v2/host") => (
                        200,
                        json!({
                            "api_version": "2.0",
                            "observed_at": "2026-12-07T16:00:00Z",
                            "machine": {
                                "id": format!("machine-{}", spec_conn.prd_id),
                                "label": spec_conn.repo_label,
                                "kind": "local"
                            },
                            "host_label": format!("Host {}", spec_conn.repo_label),
                            "anvil_version": "0.1.0",
                            "schema_version": 28,
                            "enrolled_repositories": 1,
                            "write_policy": {
                                "allow_writes": true,
                                "actor": spec_conn.default_actor,
                                "mode": "read_write",
                                "writable_repositories": 1,
                                "read_only_repositories": 0,
                                "allowed_origins_count": 1
                            },
                            "logs": [
                                {
                                    "timestamp": "2026-12-07T16:00:00Z",
                                    "source": "controller",
                                    "level": "info",
                                    "action": "controller.boot",
                                    "repository_id": spec_conn.repo_id,
                                    "repository_label": spec_conn.repo_label,
                                    "actor": spec_conn.default_actor,
                                    "target": spec_conn.prd_id,
                                    "message": format!("Bootstrapped {}", spec_conn.repo_label)
                                },
                                {
                                    "timestamp": "2026-12-07T16:00:01Z",
                                    "source": "frontier",
                                    "level": "info",
                                    "action": "frontier.observed",
                                    "repository_id": spec_conn.repo_id,
                                    "repository_label": spec_conn.repo_label,
                                    "actor": null,
                                    "target": spec_conn.prd_id,
                                    "message": format!("Frontier count {}", spec_conn.frontier_count)
                                },
                                {
                                    "timestamp": "2026-12-07T16:00:02Z",
                                    "source": "score_job",
                                    "level": "warn",
                                    "action": "score.queued",
                                    "repository_id": spec_conn.repo_id,
                                    "repository_label": spec_conn.repo_label,
                                    "actor": spec_conn.default_actor,
                                    "target": spec_conn.task_id,
                                    "message": format!("Queued score for {}", spec_conn.task_id)
                                }
                            ],
                            "logs_truncated": false
                        }),
                    ),
                    _ => (404, json!({ "ok": false, "error": { "code": "not_found", "message": "not found" } })),
                };
                let bytes = serde_json::to_vec(&body).unwrap();
                let resp = format!(
                    "HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    bytes.len()
                );
                let _ = socket.write_all(resp.as_bytes()).await;
                let _ = socket.write_all(&bytes).await;
            });
        }
    });

    (format!("http://{addr}"), stats)
}

#[gpui::test]
async fn gpui_t007_2_host_switch_tears_down_sse_resets_state_and_reloads_from_new_host(
    cx: &mut TestAppContext,
) {
    let rt = tokio::runtime::Runtime::new().unwrap();
    let (url_a, stats_a) = rt.block_on(spawn_distinct_host_mock(HostFixtureSpec {
        repo_id: "111111111111111111111111",
        repo_label: "Alpha Host",
        prd_id: "prd-alpha",
        task_id: "TA01",
        task_title: "Alpha Host Task",
        inbox_count: 1,
        default_actor: "actor-alpha",
        llm_model: "model-alpha",
        frontier_count: 101,
        frontier_sha_char: 'a',
        expected_bearer: None,
    }));
    let (url_b, stats_b) = rt.block_on(spawn_distinct_host_mock(HostFixtureSpec {
        repo_id: "222222222222222222222222",
        repo_label: "Beta Host",
        prd_id: "prd-beta",
        task_id: "TB02",
        task_title: "Beta Host Task",
        inbox_count: 2,
        default_actor: "actor-beta",
        llm_model: "model-beta",
        frontier_count: 202,
        frontier_sha_char: 'b',
        expected_bearer: Some("tok-host-b"),
    }));

    let tmp = TempDirGuard::new("host-switch");
    let hosts_path = tmp.path().join("config").join("anvil").join("workbench-hosts.json");
    let host_store = HostProfileStore::new(&hosts_path).unwrap();
    let profile_a = HostProfile::new("host-a", "Alpha Node", &url_a, None).unwrap();
    let profile_b = HostProfile::new(
        "host-b",
        "Beta Node",
        &url_b,
        Some("tok-host-b".to_string()),
    )
    .unwrap();
    host_store
        .save(&WorkbenchHostsFile {
            schema_version: 1,
            active_host_id: Some("host-a".to_string()),
            hosts: vec![profile_a.clone(), profile_b.clone()],
        })
        .unwrap();

    let draft_store = DraftStore::new(tmp.path().join("drafts"));
    let bridge = Arc::new(
        AnvilRuntimeBridge::start_with_drafts(AnvilClientConfig::local(&url_a), draft_store)
            .expect("start bridge on host A"),
    );
    let design = DesignSystem::from_embedded().unwrap();
    let recorder = Arc::new(RecordingNotificationBackend::default());
    let notifier = NotificationDispatcher::with_backend(recorder);

    cx.update(register_keybindings);
    let bridge_view = bridge.clone();
    let store_view = host_store.clone();
    let (shell_entity, window_cx) = cx.add_window_view(|window, cx| {
        let view = WorkbenchShell::with_bridge_and_host_store_manual_pump(
            design,
            bridge_view,
            notifier,
            Some(store_view),
            cx,
        );
        let focus = gpui::Focusable::focus_handle(&view, cx);
        window.focus(&focus, cx);
        view
    });
    let window = window_cx.window_handle();

    // 1. Wait for Host A bootstrap + live SSE + inspection.
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            matches!(s.connection_status, ConnectionStatus::Connected)
                && s.catalog
                    .as_ref()
                    .is_some_and(|c| c.repositories.first().map(|r| r.label.as_str()) == Some("Alpha Host"))
                && s.active_inspection
                    .as_ref()
                    .is_some_and(|i| i.task_id == "TA01")
                && s.latest_frontier
                    .as_ref()
                    .and_then(|f| f.repositories.first())
                    .and_then(|r| r.event_count)
                    == Some(101)
                && s.inbox.as_ref().map(|i| i.summary.needs_review_count) == Some(1)
        })
        .await,
        "Host A loaded completely"
    );
    assert_eq!(stats_a.sse_opened.load(Ordering::SeqCst), 1);
    assert_eq!(stats_a.sse_active.load(Ordering::SeqCst), 1);

    // Load settings on Host A and inject transient UI state that must be cleared on host switch.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.open_settings_modal(cx);
        });
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            s.settings.is_open && !s.settings.loading && s.settings.settings.is_some()
        })
        .await,
        "Host A settings loaded"
    );
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.close_settings_modal(cx);
            shell.state.update(cx, |s, _| {
                let diag = s.host_diagnostics.as_ref().expect("Host A diagnostics loaded");
                assert_eq!(diag.host_label, "Host Alpha Host");
                assert_eq!(diag.write_policy.actor.as_deref(), Some("actor-alpha"));
                assert_eq!(diag.logs.len(), 3);
                s.last_error = Some("stale host A error".to_string());
                s.status_notice = Some("stale host A notice".to_string());
                s.active_lens = ActiveLens::Host;
                s.host_log_filter = Some(HostLogSourceV2::Controller);
                assert_eq!(s.filtered_host_logs().len(), 1);
                s.editing_prd = true;
                s.decision_inputs.insert(
                    (
                        "111111111111111111111111".to_string(),
                        "prd-alpha".to_string(),
                        "DEC-A".to_string(),
                    ),
                    "stale input".to_string(),
                );
            });
            shell.toggle_host_dropdown(cx);
            assert!(shell.state.read(cx).host_dropdown_open);
        });
    });

    // 2. Switch to Host B -> immediate reset + RuntimeCommand::SwitchHost.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.switch_to_host("host-b".to_string(), cx);
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert_eq!(s.host_switcher.active_host_id.as_deref(), Some("host-b"));
        assert!(!s.host_dropdown_open);
        assert!(matches!(s.connection_status, ConnectionStatus::Connecting));
        assert!(s.catalog.is_none());
        assert!(s.inbox.is_none());
        assert!(s.snapshot.is_none());
        assert!(s.active_prd.is_none());
        assert!(s.bundles.is_none());
        assert!(s.active_inspection.is_none());
        assert!(s.latest_frontier.is_none());
        assert!(s.settings.settings.is_none());
        assert!(s.host_diagnostics.is_none());
        assert!(s.host_log_filter.is_none());
        assert!(s.last_error.is_none());
        assert!(s.status_notice.is_none());
        assert!(s.decision_inputs.is_empty());
        assert!(!s.editing_prd);
        assert_eq!(s.active_lens, ActiveLens::Workspace);
    });

    // 3. Pump until Host B loads completely (including SSE + bearer token auth).
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            !s.pending_host_switch
                && matches!(s.connection_status, ConnectionStatus::Connected)
                && s.catalog
                    .as_ref()
                    .is_some_and(|c| c.repositories.first().map(|r| r.label.as_str()) == Some("Beta Host"))
                && s.selected_repo_id.as_deref() == Some("222222222222222222222222")
                && s.selected_prd_id == "prd-beta"
                && s.active_inspection
                    .as_ref()
                    .is_some_and(|i| i.task_id == "TB02")
                && s.latest_frontier
                    .as_ref()
                    .and_then(|f| f.repositories.first())
                    .and_then(|r| r.event_count)
                    == Some(202)
                && s.inbox.as_ref().map(|i| i.summary.needs_review_count) == Some(2)
                && s.host_diagnostics
                    .as_ref()
                    .is_some_and(|d| d.host_label == "Host Beta Host")
        })
        .await,
        "Host B loaded completely"
    );
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.open_host_diagnostics(cx);
            shell.set_host_log_filter(Some(HostLogSourceV2::ScoreJob), cx);
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        let diag = s.host_diagnostics.as_ref().unwrap();
        assert_eq!(diag.host_label, "Host Beta Host");
        assert_eq!(diag.write_policy.actor.as_deref(), Some("actor-beta"));
        assert!(diag.logs.iter().all(|l| l.message != "Bootstrapped Alpha Host"));
        let filtered = s.filtered_host_logs();
        assert_eq!(filtered.len(), 1);
        assert_eq!(filtered[0].target.as_deref(), Some("TB02"));
    });
    assert_eq!(bridge.base_url(), url_b);
    assert_eq!(stats_b.sse_opened.load(Ordering::SeqCst), 1);
    assert_eq!(stats_b.sse_active.load(Ordering::SeqCst), 1);
    assert!(stats_b.authorized_requests.load(Ordering::SeqCst) >= 5);
    assert_eq!(stats_b.unauthorized_requests.load(Ordering::SeqCst), 0);

    // Wait briefly for Host A's keepalive loop to detect client socket closure and verify 0 active SSEs on Host A.
    let executor = cx.background_executor.clone();
    for _ in 0..40 {
        if stats_a.sse_active.load(Ordering::SeqCst) == 0 {
            break;
        }
        std::thread::sleep(Duration::from_millis(10));
        executor.timer(Duration::from_millis(10)).await;
    }
    assert_eq!(
        stats_a.sse_active.load(Ordering::SeqCst),
        0,
        "Host A SSE subscription must be torn down after host switch"
    );

    // Verify Host B settings are fetched fresh without Host A contamination.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.open_settings_modal(cx);
        });
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            s.settings.is_open && !s.settings.loading && s.settings.settings.is_some()
        })
        .await,
        "Host B settings loaded"
    );
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        let settings = s.settings.settings.as_ref().unwrap();
        assert_eq!(settings.default_actor.as_deref(), Some("actor-beta"));
        assert_eq!(settings.llm_model.as_deref(), Some("model-beta"));
    });
    cx.dispatch_action(window, ExitEditor);

    // Verify Host B became active in persisted workbench-hosts.json (mode 0600).
    let persisted = host_store.load().unwrap().unwrap();
    assert_eq!(persisted.active_host_id.as_deref(), Some("host-b"));

    // 4. Attempting to add an unsafe URL via Host Manager modal fails closed without breaking Host B.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.open_host_modal(cx);
            shell.focus_host_field(HostModalField::Label, cx);
        });
    });
    cx.run_until_parked();
    cx.simulate_keystrokes(window, "B a d");
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.focus_host_field(HostModalField::BaseUrl, cx);
        });
    });
    cx.run_until_parked();
    cx.simulate_keystrokes(window, "h t t p : / / l o c a l h o s t : 9 9 9 9");
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.save_and_connect_host_modal(cx);
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(s.host_switcher.modal.is_open);
        assert!(s.host_switcher.modal.error_message.is_some());
        assert_eq!(s.host_switcher.active_host_id.as_deref(), Some("host-b"));
        assert_eq!(s.selected_repo_id.as_deref(), Some("222222222222222222222222"));
    });
    cx.dispatch_action(window, ExitEditor);
    cx.read(|app| {
        assert!(!shell_entity.read(app).state.read(app).host_switcher.modal.is_open);
    });

    // 5. Switch back to Host A via Command Palette / SwitchHost and verify clean roundtrip.
    cx.dispatch_action(window, TogglePalette);
    cx.run_until_parked();
    cx.simulate_keystrokes(window, "a l p h a space n o d e");
    cx.dispatch_action(window, PaletteConfirm);
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            !s.pending_host_switch
                && matches!(s.connection_status, ConnectionStatus::Connected)
                && s.selected_repo_id.as_deref() == Some("111111111111111111111111")
                && s.active_inspection
                    .as_ref()
                    .is_some_and(|i| i.task_id == "TA01")
                && s.latest_frontier
                    .as_ref()
                    .and_then(|f| f.repositories.first())
                    .and_then(|r| r.event_count)
                    == Some(101)
        })
        .await,
        "Switched back to Host A cleanly"
    );
    for _ in 0..40 {
        if stats_b.sse_active.load(Ordering::SeqCst) == 0 {
            break;
        }
        std::thread::sleep(Duration::from_millis(10));
        executor.timer(Duration::from_millis(10)).await;
    }
    assert_eq!(stats_b.sse_active.load(Ordering::SeqCst), 0);

    bridge.send(RuntimeCommand::Shutdown);
    drop(bridge);
}

#[test]
fn claim_telemetry_ttl_relative_age_and_snapshot_mapping() {
    let base = parse_rfc3339_unix_secs("2026-12-07T15:00:00Z").expect("valid UTC timestamp");
    assert_eq!(
        parse_rfc3339_unix_secs("2026-12-07T15:00:00.123456Z"),
        Some(base)
    );
    assert_eq!(
        parse_rfc3339_unix_secs("2026-12-07T07:00:00-08:00"),
        Some(base)
    );
    assert_eq!(
        parse_rfc3339_unix_secs("2026-12-07T20:30:00+05:30"),
        Some(base)
    );
    assert_eq!(parse_rfc3339_unix_secs("not-a-timestamp"), None);

    let healthy = format_lease_ttl("2026-12-07T17:15:00Z", base);
    assert_eq!(healthy.health, LeaseHealth::Healthy);
    assert_eq!(healthy.label, "2h 15m left");

    let exact_hr = format_lease_ttl("2026-12-07T18:00:00Z", base);
    assert_eq!(exact_hr.health, LeaseHealth::Healthy);
    assert_eq!(exact_hr.label, "3h left");

    let soon = format_lease_ttl("2026-12-07T15:10:00Z", base);
    assert_eq!(soon.health, LeaseHealth::ExpiringSoon);
    assert_eq!(soon.label, "10m left");

    let expired = format_lease_ttl("2026-12-07T14:59:59Z", base);
    assert_eq!(expired.health, LeaseHealth::Expired);
    assert_eq!(expired.label, "expired");

    assert_eq!(format_relative_age("2026-12-07T14:59:58Z", base), "just now");
    assert_eq!(format_relative_age("2026-12-07T14:59:30Z", base), "30s ago");
    assert_eq!(format_relative_age("2026-12-07T14:55:00Z", base), "5m ago");
    assert_eq!(format_relative_age("2026-12-07T13:00:00Z", base), "2h ago");
    assert_eq!(format_relative_age("2026-12-04T15:00:00Z", base), "3d ago");

    let ds = DesignSystem::from_embedded().unwrap();
    let mut state = AppState::new(ds);
    let snap: anvil_client::RepositorySnapshotResponseV2 = serde_json::from_value(json!({
        "api_version": "2.0",
        "observed_at": "2026-12-07T15:00:00Z",
        "machine": { "id": "local", "label": "dev", "kind": "local" },
        "repository": {
            "id": REPO_ID,
            "label": "anvil",
            "project_id": "anvil-ui-v2",
            "expected_schema_version": 28,
            "writable": true,
            "native_writer": true
        },
        "snapshot": {
            "payload": {
                "prds": [{ "ref": { "prd_id": "default" }, "title": "Core", "status": "approved" }],
                "tasks": [{
                    "ref": { "prd_id": "default", "task_id": "T052" },
                    "local_id": "T052",
                    "title": "Claimed Task",
                    "status": "in_progress",
                    "priority": "high"
                }]
            }
        },
        "task_revisions": { "default:T052": 2 },
        "task_editability": { "default:T052": { "editable": false, "reason": "claimed" } },
        "claim_telemetry": {
            "default:T052": {
                "claim_id": "C05200001",
                "claimed_by": "codex",
                "session_id": "sess-1",
                "created_at": "2026-12-07T14:00:00Z",
                "lease_expires_at": "2026-12-07T18:00:00Z",
                "last_heartbeat_at": "2026-12-07T14:55:00Z",
                "renewal_count": 2,
                "last_renewed_at": "2026-12-07T14:55:00Z",
                "latest_progress_phase": "verifying"
            }
        },
        "workflow": { "enabled": true, "actor": "codex" }
    }))
    .unwrap();
    state.apply_snapshot(snap);
    let rows = state.tasks_for_active_prd();
    assert_eq!(rows.len(), 1);
    let tel = rows[0].claim_telemetry.as_ref().expect("telemetry attached");
    assert_eq!(tel.claim_id, "C05200001");
    assert_eq!(tel.claimed_by, "codex");
    assert_eq!(tel.renewal_count, 2);
    assert_eq!(tel.latest_progress_phase.as_deref(), Some("verifying"));

    state.set_palette_query("claims");
    let items = state.filtered_palette_items();
    assert!(
        items
            .iter()
            .any(|i| i.action == PaletteAction::SwitchLens(ActiveLens::Claims))
    );
}

#[gpui::test]
async fn gpui_t005_2_claim_telemetry_badges_renew_conflicts_and_merge_check(
    cx: &mut TestAppContext,
) {
    #[derive(Default)]
    struct T0052MockState {
        renewal_count: AtomicUsize,
        lease_expires_at: Mutex<String>,
        renew_preview_hits: AtomicUsize,
        renew_confirm_hits: AtomicUsize,
        conflicts_hits: AtomicUsize,
        merge_check_hits: AtomicUsize,
    }

    let mock = Arc::new(T0052MockState {
        renewal_count: AtomicUsize::new(1),
        lease_expires_at: Mutex::new("2099-12-07T20:00:00Z".to_string()),
        ..Default::default()
    });
    let mock_srv = Arc::clone(&mock);

    let rt = tokio::runtime::Runtime::new().unwrap();
    let base_url = rt.block_on(async move {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            while let Ok((mut socket, _)) = listener.accept().await {
                let mock_conn = Arc::clone(&mock_srv);
                tokio::spawn(async move {
                    let mut reader = BufReader::new(&mut socket);
                    let mut first = String::new();
                    if reader.read_line(&mut first).await.unwrap_or(0) == 0 {
                        return;
                    }
                    let mut parts = first.split_whitespace();
                    let method = parts.next().unwrap_or("").to_string();
                    let target = parts.next().unwrap_or("").to_string();
                    let mut content_length = 0usize;
                    loop {
                        let mut line = String::new();
                        if reader.read_line(&mut line).await.unwrap_or(0) == 0 {
                            break;
                        }
                        let trimmed = line.trim_end_matches(['\r', '\n']);
                        if trimmed.is_empty() {
                            break;
                        }
                        if let Some((k, v)) = trimmed.split_once(':')
                            && k.eq_ignore_ascii_case("content-length")
                        {
                            content_length = v.trim().parse::<usize>().unwrap_or(0);
                        }
                    }
                    if content_length > 0 {
                        let mut body = vec![0u8; content_length];
                        let _ = reader.read_exact(&mut body).await;
                    }

                    if method == "GET" && target == "/api/v2/events" {
                        let head = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n";
                        let _ = socket.write_all(head.as_bytes()).await;
                        let hello = json!({
                            "api_version": "2.0",
                            "observed_at": "2026-12-07T15:00:00Z",
                            "repositories": [{
                                "repository_id": REPO_ID,
                                "available": true,
                                "event_count": 5,
                                "frontier_sha256": "c".repeat(64),
                                "size_bytes": 1024
                            }]
                        });
                        let _ = socket
                            .write_all(format!("event: hello\ndata: {hello}\n\n").as_bytes())
                            .await;
                        let _ = socket.flush().await;
                        let (mut rd, mut wr) = socket.into_split();
                        let mut buf = [0u8; 8];
                        loop {
                            tokio::select! {
                                res = rd.read(&mut buf) => {
                                    if matches!(res, Ok(0) | Err(_)) { break; }
                                }
                                _ = tokio::time::sleep(Duration::from_millis(50)) => {
                                    if wr.write_all(b": keepalive\n\n").await.is_err() { break; }
                                }
                            }
                        }
                        return;
                    }

                    let renew_cnt = mock_conn.renewal_count.load(Ordering::SeqCst) as u64;
                    let expires = mock_conn.lease_expires_at.lock().unwrap().clone();
                    let telemetry_json = json!({
                        "claim_id": "C05200001",
                        "claimed_by": "codex",
                        "session_id": "sess-052",
                        "created_at": "2026-12-07T14:00:00Z",
                        "lease_expires_at": expires,
                        "last_heartbeat_at": "2026-12-07T15:05:00Z",
                        "renewal_count": renew_cnt,
                        "last_renewed_at": "2026-12-07T15:05:00Z",
                        "latest_progress_phase": "implementing"
                    });

                    let (status, body) = match (method.as_str(), target.as_str()) {
                        ("GET", "/api/v2/catalog") => (
                            200,
                            json!({
                                "api_version": "2.0",
                                "machine": { "id": "local", "label": "dev", "kind": "local" },
                                "repositories": [{
                                    "id": REPO_ID,
                                    "label": "anvil-overseer",
                                    "project_id": "anvil-ui-v2",
                                    "expected_schema_version": 28,
                                    "writable": true,
                                    "native_writer": true
                                }],
                                "workflow": { "enabled": true, "actor": "codex", "reason": null },
                                "csrf_token": "csrf-052"
                            }),
                        ),
                        ("GET", "/api/v2/inbox") => (
                            200,
                            json!({
                                "api_version": "2.0",
                                "observed_at": "2026-12-07T15:05:00Z",
                                "tasks": [],
                                "decisions": [],
                                "repository_errors": [],
                                "summary": {
                                    "repositories_total": 1,
                                    "repositories_ok": 1,
                                    "repositories_failed": 0,
                                    "needs_review_count": 0,
                                    "decision_count": 0
                                }
                            }),
                        ),
                        ("GET", p) if p.ends_with("/snapshot") => (
                            200,
                            json!({
                                "api_version": "2.0",
                                "observed_at": "2026-12-07T15:05:00Z",
                                "machine": { "id": "local", "label": "dev", "kind": "local" },
                                "repository": {
                                    "id": REPO_ID,
                                    "label": "anvil-overseer",
                                    "project_id": "anvil-ui-v2",
                                    "expected_schema_version": 28,
                                    "writable": true,
                                    "native_writer": true
                                },
                                "snapshot": {
                                    "payload": {
                                        "prds": [{ "ref": { "prd_id": "default" }, "title": "Core", "status": "approved" }],
                                        "tasks": [{
                                            "ref": { "prd_id": "default", "task_id": "T052" },
                                            "local_id": "T052",
                                            "title": "Surface claim badges & lease counters",
                                            "status": "in_progress",
                                            "priority": "high",
                                            "dependency_refs": []
                                        }]
                                    }
                                },
                                "task_revisions": { "default:T052": 1 },
                                "task_editability": { "default:T052": { "editable": false, "reason": "task is claimed" } },
                                "claim_telemetry": { "default:T052": telemetry_json },
                                "workflow": { "enabled": true, "versions": { "default:T052": "v".repeat(64) } }
                            }),
                        ),
                        ("GET", p) if p.ends_with("/prds/default") => (
                            200,
                            json!({
                                "api_version": "2.0",
                                "repository_id": REPO_ID,
                                "prd_id": "default",
                                "title": "Core",
                                "status": "approved",
                                "revision": 1,
                                "is_default": true,
                                "content_available": true,
                                "markdown": "# Core",
                                "decisions": [],
                                "counts_by_kind": {}
                            }),
                        ),
                        ("GET", p) if p.contains("/bundles") => (
                            200,
                            json!({
                                "api_version": "2.0",
                                "repository_id": REPO_ID,
                                "project_id": "anvil-ui-v2",
                                "prd_id": "default",
                                "plans": [],
                                "truncated": false,
                                "pagination": {}
                            }),
                        ),
                        ("GET", p) if p.ends_with("/tasks/default/T052/inspection") => (
                            200,
                            json!({
                                "api_version": "2.0",
                                "repository_id": REPO_ID,
                                "prd_id": "default",
                                "task_id": "T052",
                                "stored_task_id": "T052",
                                "revision": 1,
                                "editable": false,
                                "editability_reason": "claimed by codex",
                                "task": {
                                    "id": "T052",
                                    "title": "Surface claim badges & lease counters",
                                    "description": "Display claim telemetry & renew lease",
                                    "status": "in_progress",
                                    "priority": "high"
                                },
                                "actions": [
                                    { "id": "release", "label": "Release", "enabled": true, "destructive": false }
                                ],
                                "execution": { "state": "idle", "can_run": false, "can_continue": false },
                                "evidence": null,
                                "attempt_view": {},
                                "evidence_preflight": {},
                                "reviews": [],
                                "git_diff": { "available": false },
                                "claim_telemetry": telemetry_json
                            }),
                        ),
                        ("GET", p) if p.starts_with(&format!("/api/v2/repositories/{REPO_ID}/conflicts")) => {
                            mock_conn.conflicts_hits.fetch_add(1, Ordering::SeqCst);
                            (
                                200,
                                json!({
                                    "api_version": "2.0",
                                    "repository_id": REPO_ID,
                                    "project_id": "anvil-ui-v2",
                                    "prd_id": "default",
                                    "conflict_groups": [{
                                        "id": "CG-T052-T053",
                                        "name": "Desktop left_pane",
                                        "task_ids": ["T052", "T053"],
                                        "reason": "Both touch left_pane.rs",
                                        "active_task_ids": ["T052"]
                                    }],
                                    "count": 1,
                                    "active_claims": [{
                                        "claim_id": "C05200001",
                                        "task_id": "T052",
                                        "prd_id": "default",
                                        "local_task_id": "T052",
                                        "claimed_by": "codex",
                                        "session_id": "sess-052",
                                        "branch": "agent/t052",
                                        "created_at": "2026-12-07T14:00:00Z",
                                        "lease_expires_at": expires,
                                        "last_heartbeat_at": "2026-12-07T15:05:00Z",
                                        "renewal_count": renew_cnt,
                                        "last_renewed_at": "2026-12-07T15:05:00Z",
                                        "latest_progress_phase": "implementing"
                                    }]
                                }),
                            )
                        }
                        ("GET", p) if p.ends_with("/tasks/default/T052/merge-check") => {
                            mock_conn.merge_check_hits.fetch_add(1, Ordering::SeqCst);
                            (
                                200,
                                json!({
                                    "api_version": "2.0",
                                    "repository_id": REPO_ID,
                                    "prd_id": "default",
                                    "task_id": "T052",
                                    "stored_task_id": "T052",
                                    "available": true,
                                    "ok": false,
                                    "branch": "agent/t052",
                                    "base_ref": "main",
                                    "remote_checked": false,
                                    "behind_count": 1,
                                    "has_conflicts": true,
                                    "conflict_probe": "conflict",
                                    "reason": "Branch behind main with sibling overlap",
                                    "siblings": {
                                        "probed": 1,
                                        "truncated": false,
                                        "conflicts": [{
                                            "branch": "agent/t053",
                                            "tasks": [{
                                                "task_id": "T053",
                                                "claim_id": "C05300001",
                                                "claimed_by": "agy"
                                            }],
                                            "files": ["apps/desktop/crates/anvil-desktop/src/left_pane.rs"]
                                        }],
                                        "skipped": [],
                                        "shared_surfaces": [],
                                        "surface_skipped": []
                                    }
                                }),
                            )
                        }
                        ("POST", p) if p.ends_with("/tasks/default/T052/claim/renew/preview") => {
                            mock_conn.renew_preview_hits.fetch_add(1, Ordering::SeqCst);
                            (
                                200,
                                json!({
                                    "preview_id": "p".repeat(43),
                                    "title": "Renew Claim C05200001",
                                    "details": ["Extend lease TTL by 240m"]
                                }),
                            )
                        }
                        ("POST", p) if p.ends_with("/tasks/default/T052/claim/renew/confirm") => {
                            mock_conn.renew_confirm_hits.fetch_add(1, Ordering::SeqCst);
                            let next_cnt =
                                mock_conn.renewal_count.fetch_add(1, Ordering::SeqCst) as u64 + 1;
                            *mock_conn.lease_expires_at.lock().unwrap() =
                                "2099-12-08T00:00:00Z".to_string();
                            (
                                200,
                                json!({
                                    "ok": true,
                                    "claim_id": "C05200001",
                                    "renewed": true,
                                    "progress_source": "event",
                                    "lease_expires_at": "2099-12-08T00:00:00Z",
                                    "last_heartbeat_at": "2026-12-07T15:25:00Z",
                                    "renewal_count": next_cnt,
                                    "last_renewed_at": "2026-12-07T15:25:00Z"
                                }),
                            )
                        }
                        _ => (404, json!({ "ok": false, "error": { "code": "not_found", "message": "not found" } })),
                    };
                    let bytes = serde_json::to_vec(&body).unwrap();
                    let resp = format!(
                        "HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                        bytes.len()
                    );
                    let _ = socket.write_all(resp.as_bytes()).await;
                    let _ = socket.write_all(&bytes).await;
                });
            }
        });
        format!("http://{addr}")
    });

    let tmp = TempDirGuard::new("t005-2");
    let bridge = Arc::new(
        AnvilRuntimeBridge::start_with_drafts(
            AnvilClientConfig::local(&base_url),
            DraftStore::new(tmp.path().join("drafts")),
        )
        .expect("start bridge"),
    );
    let design = DesignSystem::from_embedded().unwrap();
    let recorder = Arc::new(RecordingNotificationBackend::default());
    let notifier = NotificationDispatcher::with_backend(recorder);

    cx.update(register_keybindings);
    let bridge_view = bridge.clone();
    let (shell_entity, window_cx) = cx.add_window_view(|window, cx| {
        let view = WorkbenchShell::with_bridge_manual_pump(design, bridge_view, notifier, cx);
        let focus = gpui::Focusable::focus_handle(&view, cx);
        window.focus(&focus, cx);
        view
    });
    let window = window_cx.window_handle();

    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            matches!(s.connection_status, ConnectionStatus::Connected)
                && s.snapshot.is_some()
                && s.active_inspection
                    .as_ref()
                    .and_then(|i| i.claim_telemetry.as_ref())
                    .is_some()
        })
        .await,
        "initial claim telemetry loaded"
    );

    // 1. Verify List/Board rows & Inspector expose actor, TTL, renewal_count, progress_phase & Release.
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        let rows = s.tasks_for_active_prd();
        assert_eq!(rows.len(), 1);
        let row_tel = rows[0].claim_telemetry.as_ref().unwrap();
        assert_eq!(row_tel.claimed_by, "codex");
        assert_eq!(row_tel.renewal_count, 1);
        assert_eq!(row_tel.latest_progress_phase.as_deref(), Some("implementing"));
        assert_eq!(row_tel.lease_expires_at, "2099-12-07T20:00:00Z");

        let insp_tel = s
            .active_inspection
            .as_ref()
            .unwrap()
            .claim_telemetry
            .as_ref()
            .unwrap();
        assert_eq!(insp_tel.claim_id, "C05200001");
        assert_eq!(insp_tel.renewal_count, 1);

        let acts = legal_task_actions(s);
        assert!(acts.iter().any(|(_, k, _)| *k == TaskActionKind::Release));
    });

    // Render Board & ReviewEvidence views cleanly without layout/panic issues.
    cx.dispatch_action(window, ViewColumns);
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.set_right_tab(RightPaneTab::ReviewEvidence, cx);
        });
    });
    cx.run_until_parked();

    // 2. Switch to Claims & Conflicts lens -> loads conflicts + merge-check.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.switch_lens(ActiveLens::Claims, cx);
        });
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            s.active_lens == ActiveLens::Claims
                && s.conflicts.is_some()
                && s.merge_check.is_some()
        })
        .await,
        "claims & conflicts + merge-check loaded"
    );
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        let conflicts = s.conflicts.as_ref().unwrap();
        assert_eq!(conflicts.count, 1);
        assert_eq!(conflicts.active_claims.len(), 1);
        assert_eq!(conflicts.active_claims[0].claimed_by, "codex");
        assert_eq!(conflicts.conflict_groups[0].active_task_ids, vec!["T052"]);
        let mc = s.merge_check.as_ref().unwrap();
        assert!(!mc.ok);
        assert_eq!(mc.has_conflicts, Some(true));
        assert_eq!(mc.behind_count, Some(1));
        assert_eq!(mc.siblings.conflicts.len(), 1);
        assert_eq!(mc.siblings.conflicts[0].branch, "agent/t053");
    });

    // 3. Route Renew through Preview -> Confirm -> immediate snapshot/inspection/conflicts update.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.open_claim_renew_preview(cx);
        });
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            matches!(
                &s.cas_modal,
                Some(CasModalState::Ready(r)) if matches!(r.target, CasPreviewTarget::ClaimRenew { .. })
            )
        })
        .await,
        "claim renew CAS preview ready"
    );
    cx.dispatch_action(window, ConfirmCas);
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            s.cas_modal.is_none()
                && s.active_inspection
                    .as_ref()
                    .and_then(|i| i.claim_telemetry.as_ref())
                    .is_some_and(|t| t.renewal_count == 2)
                && s.tasks_for_active_prd()
                    .first()
                    .and_then(|r| r.claim_telemetry.as_ref())
                    .is_some_and(|t| t.renewal_count == 2)
                && s.conflicts
                    .as_ref()
                    .and_then(|c| c.active_claims.first())
                    .is_some_and(|c| c.renewal_count == 2)
        })
        .await,
        "renew confirm updated TTL and renewal counters across snapshot, inspection, and conflicts"
    );
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        let insp_tel = s
            .active_inspection
            .as_ref()
            .unwrap()
            .claim_telemetry
            .as_ref()
            .unwrap();
        assert_eq!(insp_tel.lease_expires_at, "2099-12-08T00:00:00Z");
        assert_eq!(insp_tel.renewal_count, 2);
    });
    assert_eq!(mock.renew_preview_hits.load(Ordering::SeqCst), 1);
    assert_eq!(mock.renew_confirm_hits.load(Ordering::SeqCst), 1);
    assert!(mock.conflicts_hits.load(Ordering::SeqCst) >= 2);
    assert!(mock.merge_check_hits.load(Ordering::SeqCst) >= 1);

    // 4. Selecting a claim from Claims lens navigates to Workspace ReviewEvidence & fetches merge check.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.select_claim_task("default".to_string(), "T052".to_string(), cx);
        });
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            s.active_lens == ActiveLens::Workspace
                && s.right_tab == RightPaneTab::ReviewEvidence
                && s.active_inspection.is_some()
                && s.merge_check.is_some()
        })
        .await,
        "select_claim_task navigated to inspector with merge check"
    );

    bridge.send(RuntimeCommand::Shutdown);
    drop(bridge);
}

#[test]
fn overseer_modals_validate_api_opt_in_prd_id_bundle_selection_and_checkpoint_inputs() {
    let design = DesignSystem::from_embedded().expect("design tokens");
    let mut state = AppState::new(design);
    state.selected_repo_id = Some(REPO_ID.to_string());
    state.selected_prd_id = "default".to_string();
    state.selected_task_id = Some("T010".to_string());

    // API-token provider requires llm_allow_api=true
    let mut score_modal = ScoreModalState {
        is_open: true,
        scope: ScoreScope::Task,
        rescore: true,
        use_llm: true,
        provider: Some(LlmProviderNameV2::Openai),
        model: "gpt-5.4".to_string(),
        reasoning_effort: Some(LlmReasoningEffortV2::High),
        focus_model: false,
        error_banner: None,
    };
    assert!(score_modal.build_target(&state).is_err());

    // Subscription harness is allowed even when llm_allow_api=false
    score_modal.provider = Some(LlmProviderNameV2::Codex);
    let tgt = score_modal.build_target(&state).expect("codex score target");
    assert_eq!(
        tgt,
        CasPreviewTarget::Score {
            repository_id: REPO_ID.to_string(),
            prd_id: Some("default".to_string()),
            all_prds: false,
            task_id: Some("T010".to_string()),
            rescore: true,
            use_llm: true,
            provider: Some(LlmProviderNameV2::Codex),
            model: Some("gpt-5.4".to_string()),
            reasoning_effort: Some(LlmReasoningEffortV2::High),
        }
    );

    // Enabling llm_allow_api permits API-token providers
    score_modal.provider = Some(LlmProviderNameV2::Anthropic);
    state.settings.settings = Some(
        serde_json::from_value(json!({
            "api_version": "2.0",
            "exists": true,
            "config_digest": "d".repeat(64),
            "writable": true,
            "llm_allow_api": true,
            "llm_reasoning_effort": "medium",
            "auto_expand": true,
            "auto_expand_threshold": 3
        }))
        .unwrap(),
    );
    assert!(score_modal.build_target(&state).is_ok());

    // PrdCreateModalState validates prd_id client-side
    let mut prd_modal = PrdCreateModalState::default();
    prd_modal.open();
    assert!(prd_modal.build_target(REPO_ID).is_err());
    prd_modal.prd_id = "bad..prd".to_string();
    assert!(prd_modal.build_target(REPO_ID).is_err());
    prd_modal.prd_id = "payments-v2".to_string();
    prd_modal.title = "Payments V2".to_string();
    assert_eq!(
        prd_modal.build_target(REPO_ID).unwrap(),
        CasPreviewTarget::PrdCreate {
            repository_id: REPO_ID.to_string(),
            prd_id: "payments-v2".to_string(),
            title: Some("Payments V2".to_string()),
            summary: None,
            markdown: None,
        }
    );

    // BundleCreateModalState requires valid bundle_id & >=1 task
    let mut bundle_modal = BundleCreateModalState::default();
    bundle_modal.open("B:001".to_string(), Vec::new());
    assert!(bundle_modal.build_target(REPO_ID, "default").is_err());
    bundle_modal.toggle_task("T010");
    assert!(bundle_modal.build_target(REPO_ID, "default").is_ok());

    // BundleCheckpointModalState requires commit_sha or pr_url
    let mut ckpt_modal = BundleCheckpointModalState::default();
    ckpt_modal.open("B:001".to_string());
    assert!(ckpt_modal.build_target(REPO_ID).is_err());
    ckpt_modal.commit_sha = "deadbeef1234".to_string();
    assert!(ckpt_modal.build_target(REPO_ID).is_ok());
}

#[gpui::test]
async fn gpui_overseer_score_plan_promote_prd_and_bundle_roundtrip(cx: &mut TestAppContext) {
    struct MockOverseer {
        planned: AtomicBool,
        promoted: AtomicBool,
        prd_created: AtomicBool,
        bundle_created: AtomicBool,
        bundle_checkpointed: AtomicBool,
        score_job_polls: AtomicUsize,
        score_preview_hits: AtomicUsize,
        score_confirm_hits: AtomicUsize,
        plan_hits: AtomicUsize,
        review_tasks_hits: AtomicUsize,
        prd_create_hits: AtomicUsize,
        bundle_create_hits: AtomicUsize,
        bundle_checkpoint_hits: AtomicUsize,
    }
    let mock = Arc::new(MockOverseer {
        planned: AtomicBool::new(false),
        promoted: AtomicBool::new(false),
        prd_created: AtomicBool::new(false),
        bundle_created: AtomicBool::new(false),
        bundle_checkpointed: AtomicBool::new(false),
        score_job_polls: AtomicUsize::new(0),
        score_preview_hits: AtomicUsize::new(0),
        score_confirm_hits: AtomicUsize::new(0),
        plan_hits: AtomicUsize::new(0),
        review_tasks_hits: AtomicUsize::new(0),
        prd_create_hits: AtomicUsize::new(0),
        bundle_create_hits: AtomicUsize::new(0),
        bundle_checkpoint_hits: AtomicUsize::new(0),
    });

    let m = Arc::clone(&mock);
    let rt = tokio::runtime::Runtime::new().unwrap();
    let base_url = rt.block_on(async move {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            while let Ok((mut socket, _)) = listener.accept().await {
                let m = Arc::clone(&m);
                tokio::spawn(async move {
                    let mut reader = BufReader::new(&mut socket);
                    let mut first = String::new();
                    if reader.read_line(&mut first).await.unwrap_or(0) == 0 {
                        return;
                    }
                    let mut parts = first.split_whitespace();
                    let method = parts.next().unwrap_or("").to_string();
                    let target = parts.next().unwrap_or("").to_string();
                    let mut content_length = 0usize;
                    loop {
                        let mut line = String::new();
                        if reader.read_line(&mut line).await.unwrap_or(0) == 0 {
                            break;
                        }
                        let trimmed = line.trim_end_matches(['\r', '\n']);
                        if trimmed.is_empty() {
                            break;
                        }
                        if let Some((k, v)) = trimmed.split_once(':')
                            && k.eq_ignore_ascii_case("content-length")
                        {
                            content_length = v.trim().parse::<usize>().unwrap_or(0);
                        }
                    }
                    let mut body_bytes = vec![0u8; content_length];
                    if content_length > 0 {
                        let _ = reader.read_exact(&mut body_bytes).await;
                    }
                    let body = String::from_utf8_lossy(&body_bytes).to_string();

                    if method == "GET" && target == "/api/v2/events" {
                        let head = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n";
                        let _ = socket.write_all(head.as_bytes()).await;
                        let hello = json!({
                            "api_version": "2.0",
                            "observed_at": "2026-12-07T16:00:00Z",
                            "repositories": [{
                                "repository_id": REPO_ID,
                                "available": true,
                                "event_count": 5,
                                "frontier_sha256": "c".repeat(64),
                                "size_bytes": 1024
                            }]
                        });
                        let _ = socket
                            .write_all(format!("event: hello\ndata: {hello}\n\n").as_bytes())
                            .await;
                        let _ = socket.flush().await;
                        let (mut rd, mut wr) = socket.into_split();
                        let mut buf = [0u8; 8];
                        loop {
                            tokio::select! {
                                res = rd.read(&mut buf) => {
                                    if matches!(res, Ok(0) | Err(_)) { break; }
                                }
                                _ = tokio::time::sleep(Duration::from_millis(50)) => {
                                    if wr.write_all(b": keepalive\n\n").await.is_err() { break; }
                                }
                            }
                        }
                        return;
                    }

                    let (status, _ct, resp_body) = handle_overseer_mock(&m, &method, &target, &body);
                    let resp = format!(
                        "HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{resp_body}",
                        resp_body.len()
                    );
                    let _ = socket.write_all(resp.as_bytes()).await;
                });
            }
        });
        format!("http://127.0.0.1:{}", addr.port())
    });

    fn handle_overseer_mock(m: &MockOverseer, method: &str, target: &str, body: &str) -> (u16, &'static str, String) {
        if target == "/api/v2/catalog" {
            return (
                200,
                "application/json",
                json!({
                    "api_version": "2.0",
                    "machine": { "id": "local", "label": "dev", "kind": "local" },
                    "csrf_token": "csrf-t006",
                    "workflow": { "enabled": true, "actor": "codex", "reason": null },
                    "repositories": [{
                        "id": REPO_ID,
                        "label": "Overseer Repo",
                        "project_id": "overseer-proj",
                        "expected_schema_version": 28,
                        "writable": true,
                        "native_writer": true
                    }]
                })
                .to_string(),
            );
        }
        if target == "/api/v2/inbox" {
            return (
                200,
                "application/json",
                json!({
                    "api_version": "2.0",
                    "observed_at": "2026-12-07T16:00:00Z",
                    "tasks": [],
                    "decisions": [],
                    "repository_errors": [],
                    "summary": {
                        "repositories_total": 1,
                        "repositories_ok": 1,
                        "repositories_failed": 0,
                        "needs_review_count": 0,
                        "decision_count": 0
                    }
                })
                .to_string(),
            );
        }
        if target == "/api/v2/settings" {
            return (
                200,
                "application/json",
                json!({
                    "api_version": "2.0",
                    "exists": true,
                    "config_digest": "d".repeat(64),
                    "writable": true,
                    "llm_provider": "codex",
                    "llm_allow_api": false,
                    "llm_reasoning_effort": "medium",
                    "auto_expand": true,
                    "auto_expand_threshold": 3
                })
                .to_string(),
            );
        }
        if target == "/api/v2/harnesses" {
            return (
                200,
                "application/json",
                json!({
                    "api_version": "2.0",
                    "active_provider": "codex",
                    "llm_allow_api": false,
                    "harnesses": [
                        {
                            "id": "codex",
                            "label": "Codex",
                            "billing_mode": "subscription",
                            "recommended": true,
                            "available": true,
                            "configured": true,
                            "status_detail": "Ready",
                            "supports_reasoning_effort": true,
                            "supports_tiers": false
                        },
                        {
                            "id": "openai",
                            "label": "OpenAI",
                            "billing_mode": "api_token",
                            "recommended": false,
                            "available": false,
                            "configured": false,
                            "status_detail": "Opt-in required",
                            "supports_reasoning_effort": false,
                            "supports_tiers": false
                        }
                    ]
                })
                .to_string(),
            );
        }
        if target == format!("/api/v2/repositories/{REPO_ID}/snapshot") {
            let mut prds = vec![json!({
                "ref": { "prd_id": "default" },
                "title": "Main PRD",
                "status": "approved"
            })];
            if m.prd_created.load(Ordering::SeqCst) {
                prds.push(json!({
                    "ref": { "prd_id": "payments-v2" },
                    "title": "Payments V2",
                    "status": "draft"
                }));
            }
            let mut tasks = vec![json!({
                "ref": { "prd_id": "default", "task_id": "T010" },
                "local_id": "T010",
                "title": "Large epic task",
                "status": "ready",
                "priority": "high",
                "dependency_refs": []
            })];
            if m.planned.load(Ordering::SeqCst) {
                let st = if m.promoted.load(Ordering::SeqCst) {
                    "ready"
                } else {
                    "drafted"
                };
                tasks.push(json!({
                    "ref": { "prd_id": "default", "task_id": "T011" },
                    "local_id": "T011",
                    "title": "Planned task",
                    "status": st,
                    "priority": "medium",
                    "dependency_refs": []
                }));
            }
            return (
                200,
                "application/json",
                json!({
                    "api_version": "2.0",
                    "observed_at": "2026-12-07T16:00:00Z",
                    "machine": { "id": "local", "label": "dev", "kind": "local" },
                    "repository": {
                        "id": REPO_ID,
                        "label": "Overseer Repo",
                        "project_id": "overseer-proj",
                        "expected_schema_version": 28,
                        "writable": true,
                        "native_writer": true
                    },
                    "snapshot": {
                        "payload": {
                            "prds": prds,
                            "tasks": tasks,
                            "active_claims": [],
                            "conflict_groups": []
                        }
                    },
                    "task_revisions": { "default:T010": 1 },
                    "task_editability": { "default:T010": { "editable": true, "reason": null } },
                    "workflow": { "enabled": true, "versions": { "default:T010": "v".repeat(64) } }
                })
                .to_string(),
            );
        }
        if target == format!("/api/v2/repositories/{REPO_ID}/prds/default") {
            return (
                200,
                "application/json",
                json!({
                    "api_version": "2.0",
                    "repository_id": REPO_ID,
                    "prd_id": "default",
                    "title": "Main PRD",
                    "status": "approved",
                    "revision": 1,
                    "is_default": true,
                    "content_available": true,
                    "source_digest": "d".repeat(64),
                    "content_digest": "e".repeat(64),
                    "source_size_bytes": 24,
                    "markdown": "# Main PRD\n",
                    "decisions": [],
                    "counts_by_kind": {},
                    "parse_warnings": []
                })
                .to_string(),
            );
        }
        if target == format!("/api/v2/repositories/{REPO_ID}/prds/payments-v2") {
            return (
                200,
                "application/json",
                json!({
                    "api_version": "2.0",
                    "repository_id": REPO_ID,
                    "prd_id": "payments-v2",
                    "title": "Payments V2",
                    "status": "draft",
                    "revision": 1,
                    "is_default": false,
                    "content_available": true,
                    "source_digest": "f".repeat(64),
                    "content_digest": "a".repeat(64),
                    "source_size_bytes": 18,
                    "markdown": "# Payments V2\n",
                    "decisions": [],
                    "counts_by_kind": {},
                    "parse_warnings": []
                })
                .to_string(),
            );
        }
        if target.starts_with(&format!("/api/v2/repositories/{REPO_ID}/tasks/default/")) {
            return (
                200,
                "application/json",
                serde_json::to_string(&sample_inspection(1, "Task", true)).unwrap(),
            );
        }
        if target.starts_with(&format!("/api/v2/repositories/{REPO_ID}/bundles")) && method == "GET" {
            let plans = if m.bundle_created.load(Ordering::SeqCst) {
                let st = if m.bundle_checkpointed.load(Ordering::SeqCst) {
                    "checkpointed"
                } else {
                    "planned"
                };
                vec![json!({ "id": "B:002", "status": st, "task_ids": ["T010"] })]
            } else {
                vec![]
            };
            return (
                200,
                "application/json",
                json!({
                    "api_version": "2.0",
                    "repository_id": REPO_ID,
                    "project_id": "overseer-proj",
                    "prd_id": "default",
                    "plans": plans,
                    "truncated": false,
                    "pagination": {}
                })
                .to_string(),
            );
        }
        if target == format!("/api/v2/repositories/{REPO_ID}/conflicts?prd_id=default") {
            return (
                200,
                "application/json",
                json!({
                    "api_version": "2.0",
                    "repository_id": REPO_ID,
                    "project_id": "overseer-proj",
                    "prd_id": "default",
                    "conflict_groups": [],
                    "count": 0,
                    "active_claims": []
                })
                .to_string(),
            );
        }
        if target == format!("/api/v2/repositories/{REPO_ID}/score/jobs") {
            return (
                200,
                "application/json",
                json!({
                    "api_version": "2.0",
                    "repository_id": REPO_ID,
                    "jobs": []
                })
                .to_string(),
            );
        }
        if method == "POST" && target == format!("/api/v2/repositories/{REPO_ID}/score/preview") {
            m.score_preview_hits.fetch_add(1, Ordering::SeqCst);
            let parsed: Value = serde_json::from_str(body).unwrap();
            assert_eq!(parsed["use_llm"], json!(true));
            assert_eq!(parsed["provider"], json!("codex"));
            assert_eq!(parsed["model"], json!("gpt-5.4"));
            assert_eq!(parsed["reasoning_effort"], json!("high"));
            return (
                200,
                "application/json",
                json!({
                    "preview_id": "sp".repeat(22),
                    "title": "Score default via codex",
                    "details": ["Scope: default"]
                })
                .to_string(),
            );
        }
        if method == "POST" && target == format!("/api/v2/repositories/{REPO_ID}/score/confirm") {
            m.score_confirm_hits.fetch_add(1, Ordering::SeqCst);
            return (
                202,
                "application/json",
                json!({
                    "api_version": "2.0",
                    "job_id": "0123456789abcdef0123456789abcdef",
                    "repository_id": REPO_ID,
                    "state": "queued",
                    "prd_id": "default",
                    "all_prds": false,
                    "rescore": false,
                    "use_llm": true,
                    "provider": "codex",
                    "model": "gpt-5.4",
                    "reasoning_effort": "high",
                    "queued_at": "2026-12-07T16:00:00Z",
                    "scored_count": 0,
                    "scored_task_ids": [],
                    "expansion_queue": []
                })
                .to_string(),
            );
        }
        if target == format!("/api/v2/repositories/{REPO_ID}/score/jobs/0123456789abcdef0123456789abcdef") {
            let n = m.score_job_polls.fetch_add(1, Ordering::SeqCst);
            let st = if n == 0 { "running" } else { "succeeded" };
            let exp = if n == 0 {
                vec![]
            } else {
                vec![json!({
                    "task_id": "T010",
                    "title": "Large epic task",
                    "complexity": 8,
                    "suggested_subtasks": 3,
                    "depth": 0
                })]
            };
            return (
                200,
                "application/json",
                json!({
                    "api_version": "2.0",
                    "job_id": "0123456789abcdef0123456789abcdef",
                    "repository_id": REPO_ID,
                    "state": st,
                    "prd_id": "default",
                    "all_prds": false,
                    "rescore": false,
                    "use_llm": true,
                    "provider": "codex",
                    "model": "gpt-5.4",
                    "reasoning_effort": "high",
                    "queued_at": "2026-12-07T16:00:00Z",
                    "started_at": "2026-12-07T16:00:01Z",
                    "finished_at": if n == 0 { Value::Null } else { json!("2026-12-07T16:00:02Z") },
                    "scored_count": if n == 0 { 0 } else { 1 },
                    "scored_task_ids": if n == 0 { json!([]) } else { json!(["T010"]) },
                    "provider_used": "codex",
                    "expansion_queue": exp
                })
                .to_string(),
            );
        }
        if method == "POST" && target == format!("/api/v2/repositories/{REPO_ID}/plan/preview") {
            return (
                200,
                "application/json",
                json!({ "preview_id": "pl".repeat(22), "title": "Plan default", "details": ["Generate T011"] }).to_string(),
            );
        }
        if method == "POST" && target == format!("/api/v2/repositories/{REPO_ID}/plan/confirm") {
            m.plan_hits.fetch_add(1, Ordering::SeqCst);
            m.planned.store(true, Ordering::SeqCst);
            return (
                200,
                "application/json",
                json!({
                    "ok": true,
                    "prd_id": "default",
                    "features": 1,
                    "tasks": 2,
                    "promoted_to_drafted": ["T011"],
                    "conflict_groups": 0,
                    "pruned_task_ids": [],
                    "pruned_feature_ids": [],
                    "warnings": [],
                    "warning_count": 0,
                    "llm_generated": 0
                })
                .to_string(),
            );
        }
        if method == "POST" && target == format!("/api/v2/repositories/{REPO_ID}/review-tasks/preview") {
            return (
                200,
                "application/json",
                json!({ "preview_id": "rt".repeat(22), "title": "Promote T011", "details": ["T011 -> ready"] }).to_string(),
            );
        }
        if method == "POST" && target == format!("/api/v2/repositories/{REPO_ID}/review-tasks/confirm") {
            m.review_tasks_hits.fetch_add(1, Ordering::SeqCst);
            m.promoted.store(true, Ordering::SeqCst);
            return (
                200,
                "application/json",
                json!({
                    "ok": true,
                    "prd_id": "default",
                    "all_prds": false,
                    "promoted_to_reviewed": ["T011"],
                    "promoted_to_ready": ["T011"],
                    "blocked": []
                })
                .to_string(),
            );
        }
        if method == "POST" && target == format!("/api/v2/repositories/{REPO_ID}/prds/create/preview") {
            return (
                200,
                "application/json",
                json!({ "preview_id": "pc".repeat(22), "title": "Create payments-v2", "details": ["payments-v2"] }).to_string(),
            );
        }
        if method == "POST" && target == format!("/api/v2/repositories/{REPO_ID}/prds/create/confirm") {
            m.prd_create_hits.fetch_add(1, Ordering::SeqCst);
            m.prd_created.store(true, Ordering::SeqCst);
            return (
                200,
                "application/json",
                json!({
                    "api_version": "2.0",
                    "repository_id": REPO_ID,
                    "prd_id": "payments-v2",
                    "title": "Payments V2",
                    "status": "draft",
                    "revision": 1,
                    "is_default": false,
                    "content_available": true,
                    "source_digest": "f".repeat(64),
                    "content_digest": "a".repeat(64),
                    "source_size_bytes": 18,
                    "markdown": "# Payments V2\n",
                    "decisions": [],
                    "counts_by_kind": {},
                    "parse_warnings": []
                })
                .to_string(),
            );
        }
        if method == "POST" && target == format!("/api/v2/repositories/{REPO_ID}/bundles/create/preview") {
            return (
                200,
                "application/json",
                json!({ "preview_id": "bc".repeat(22), "title": "Create bundle B:002", "details": ["Tasks: T010"] }).to_string(),
            );
        }
        if method == "POST" && target == format!("/api/v2/repositories/{REPO_ID}/bundles/create/confirm") {
            m.bundle_create_hits.fetch_add(1, Ordering::SeqCst);
            m.bundle_created.store(true, Ordering::SeqCst);
            return (
                200,
                "application/json",
                json!({
                    "ok": true,
                    "bundle": { "id": "B:002", "status": "planned" },
                    "execution_plan": { "id": "B:002", "task_ids": ["T010"] }
                })
                .to_string(),
            );
        }
        if method == "POST" && target == format!("/api/v2/repositories/{REPO_ID}/bundles/B%3A002/checkpoint/preview") {
            return (
                200,
                "application/json",
                json!({ "preview_id": "bk".repeat(22), "title": "Checkpoint B:002", "details": ["commit deadbeef"] }).to_string(),
            );
        }
        if method == "POST" && target == format!("/api/v2/repositories/{REPO_ID}/bundles/B%3A002/checkpoint/confirm") {
            m.bundle_checkpoint_hits.fetch_add(1, Ordering::SeqCst);
            m.bundle_checkpointed.store(true, Ordering::SeqCst);
            return (
                200,
                "application/json",
                json!({
                    "ok": true,
                    "bundle_id": "B:002",
                    "commit_sha": "deadbeef",
                    "pr_url": "https://example.test/pr/42",
                    "recorded_at": "2026-12-07T16:10:00Z",
                    "recorded_by": "codex",
                    "status": "checkpointed"
                })
                .to_string(),
            );
        }
        (404, "application/json", json!({}).to_string())
    }

    let tmp = TempDirGuard::new("overseer");
    let bridge = Arc::new(
        AnvilRuntimeBridge::start_with_drafts(
            AnvilClientConfig::local(&base_url),
            DraftStore::new(tmp.path()),
        )
        .unwrap(),
    );

    let design = DesignSystem::from_embedded().unwrap();
    let notifier = NotificationDispatcher::with_backend(Arc::new(
        RecordingNotificationBackend::default(),
    ));
    cx.update(register_keybindings);
    let bridge_view = Arc::clone(&bridge);
    let (shell_entity, window_cx) = cx.add_window_view(|window, cx| {
        let view = WorkbenchShell::with_bridge_manual_pump(design, bridge_view, notifier, cx);
        let focus = gpui::Focusable::focus_handle(&view, cx);
        window.focus(&focus, cx);
        view
    });
    let window = window_cx.window_handle();

    let boot_ok = pump_until(cx, &shell_entity, &bridge, |s| s.selected_task_id.is_some()).await;
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(
            boot_ok,
            "initial repo bootstrapped (last_error={:?}, catalog={:?}, snapshot={:?})",
            s.last_error,
            s.catalog.as_ref().map(|c| c.repositories.len()),
            s.snapshot.is_some(),
        );
    });

    // 1. Score modal -> harness + model + effort -> Preview -> Confirm 202 -> Background poll Succeeded + expansion queue
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.open_score_modal(cx));
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            s.score_modal.is_open && s.settings.harnesses.is_some()
        })
        .await,
        "score modal loaded harnesses"
    );
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.set_score_mode(true, Some(LlmProviderNameV2::Codex), cx);
            shell.set_score_effort(Some(LlmReasoningEffortV2::High), cx);
            shell.state.update(cx, |s, _| {
                s.score_modal.model = "gpt-5.4".to_string();
            });
            shell.request_score_preview(cx);
        });
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            matches!(&s.cas_modal, Some(CasModalState::Ready(r)) if matches!(r.target, CasPreviewTarget::Score { .. }))
        })
        .await,
        "score preview modal ready"
    );
    cx.dispatch_action(window, ConfirmCas);
    let mut polled_ok = false;
    for _ in 0..80 {
        if pump_until(cx, &shell_entity, &bridge, |s| {
            s.cas_modal.is_none()
                && s.active_score_job
                    .as_ref()
                    .is_some_and(|j| j.state == ScoreJobStateV2::Succeeded)
                && !s.latest_expansion_queue().is_empty()
        })
        .await
        {
            polled_ok = true;
            break;
        }
        std::thread::sleep(Duration::from_millis(25));
    }
    assert!(
        polled_ok,
        "score job polled to Succeeded and populated expansion queue"
    );
    assert_eq!(mock.score_preview_hits.load(Ordering::SeqCst), 1);
    assert_eq!(mock.score_confirm_hits.load(Ordering::SeqCst), 1);

    // 2. Plan -> Promote Ready
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.request_plan_preview(cx));
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            matches!(&s.cas_modal, Some(CasModalState::Ready(r)) if matches!(r.target, CasPreviewTarget::Plan { .. }))
        })
        .await
    );
    cx.dispatch_action(window, ConfirmCas);
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            s.cas_modal.is_none()
                && s.tasks_for_active_prd()
                    .iter()
                    .any(|t| t.task_id == "T011" && t.status == "drafted")
        })
        .await,
        "plan created T011 drafted"
    );

    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.request_review_tasks_preview(cx));
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            matches!(&s.cas_modal, Some(CasModalState::Ready(r)) if matches!(r.target, CasPreviewTarget::ReviewTasks { .. }))
        })
        .await
    );
    cx.dispatch_action(window, ConfirmCas);
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            s.cas_modal.is_none()
                && s.tasks_for_active_prd()
                    .iter()
                    .any(|t| t.task_id == "T011" && t.status == "ready")
        })
        .await,
        "promote ready transitioned T011 to ready"
    );

    // 3. Bundles: Create B:002 -> Checkpoint B:002
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.switch_lens(ActiveLens::Bundles, cx);
            shell.open_bundle_create_modal(cx);
            shell.state.update(cx, |s, _| {
                s.bundle_create_modal.bundle_id = "B:002".to_string();
                s.bundle_create_modal.selected_task_ids.clear();
                s.bundle_create_modal.selected_task_ids.insert("T010".into());
            });
            shell.request_bundle_create_preview(cx);
        });
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            matches!(&s.cas_modal, Some(CasModalState::Ready(r)) if matches!(r.target, CasPreviewTarget::BundleCreate { .. }))
        })
        .await
    );
    cx.dispatch_action(window, ConfirmCas);
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            s.cas_modal.is_none()
                && s.bundles
                    .as_ref()
                    .is_some_and(|b| b.plans.iter().any(|p| p.get("id").and_then(|v| v.as_str()) == Some("B:002")))
        })
        .await,
        "bundle B:002 created"
    );

    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.open_bundle_checkpoint_modal("B:002".into(), cx);
            shell.state.update(cx, |s, _| {
                s.bundle_checkpoint_modal.commit_sha = "deadbeef".into();
                s.bundle_checkpoint_modal.pr_url = "https://example.test/pr/42".into();
            });
            shell.request_bundle_checkpoint_preview(cx);
        });
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            matches!(&s.cas_modal, Some(CasModalState::Ready(r)) if matches!(r.target, CasPreviewTarget::BundleCheckpoint { .. }))
        })
        .await
    );
    cx.dispatch_action(window, ConfirmCas);
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            s.cas_modal.is_none()
                && s.bundles.as_ref().is_some_and(|b| {
                    b.plans.iter().any(|p| {
                        p.get("status").and_then(|v| v.as_str()) == Some("checkpointed")
                    })
                })
        })
        .await,
        "bundle B:002 checkpointed"
    );

    // 4. Create Named PRD payments-v2 -> opens PRD Word Processor cleanly
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.switch_lens(ActiveLens::Workspace, cx);
            shell.open_prd_create_modal(cx);
            shell.state.update(cx, |s, _| {
                s.prd_create_modal.prd_id = "payments-v2".into();
                s.prd_create_modal.title = "Payments V2".into();
            });
            shell.request_prd_create_preview(cx);
        });
    });
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            matches!(&s.cas_modal, Some(CasModalState::Ready(r)) if matches!(r.target, CasPreviewTarget::PrdCreate { .. }))
        })
        .await
    );
    cx.dispatch_action(window, ConfirmCas);
    assert!(
        pump_until(cx, &shell_entity, &bridge, |s| {
            s.cas_modal.is_none()
                && s.editing_prd
                && s.selected_prd_id == "payments-v2"
                && s.active_prd.as_ref().is_some_and(|p| p.prd_id == "payments-v2")
        })
        .await,
        "named PRD payments-v2 created and opened in PRD editor"
    );

    assert_eq!(mock.plan_hits.load(Ordering::SeqCst), 1);
    assert_eq!(mock.review_tasks_hits.load(Ordering::SeqCst), 1);
    assert_eq!(mock.prd_create_hits.load(Ordering::SeqCst), 1);
    assert_eq!(mock.bundle_create_hits.load(Ordering::SeqCst), 1);
    assert_eq!(mock.bundle_checkpoint_hits.load(Ordering::SeqCst), 1);

    bridge.send(RuntimeCommand::Shutdown);
    drop(bridge);
}
