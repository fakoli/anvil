use anvil_client::{
    AnvilClientConfig, ClearableSettingFieldV2, CloseResolution, ExecutionPreviewOperation,
    HarnessBillingModeV2, HarnessIdV2, InboxResponseV2, LlmProviderNameV2, LlmReasoningEffortV2,
    LlmTierNameV2, PrdActionKind, TaskActionKind, TaskInspectionResponseV2, TaskPriority,
};
use anvil_desktop::agentic_strip::DraftProposal;
use anvil_desktop::cas_modal::{CasModalFocusField, CasModalState, CasPreviewTarget, CasReadyModal};
use anvil_desktop::editor::{
    DraftKey, DraftStore, EditorFocusField, MAX_DRAFT_BYTES, PrdDraft, RightPaneTab, TaskDraft,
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
use anvil_desktop::state::LeftViewMode;
use anvil_desktop::theme::DesignSystem;
use anvil_desktop::{
    ConfirmCas, ExitEditor, NextTask, OpenInbox, PaletteConfirm, SaveDraft, TogglePalette,
    ViewColumns, WorkbenchShell, register_keybindings,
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
