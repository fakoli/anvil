use anvil_client::{
    AnvilClientConfig, CloseResolution, ExecutionPreviewOperation, InboxResponseV2, PrdActionKind,
    TaskActionKind, TaskInspectionResponseV2, TaskPriority,
};
use anvil_desktop::agentic_strip::DraftProposal;
use anvil_desktop::cas_modal::{CasModalState, CasPreviewTarget, CasReadyModal};
use anvil_desktop::editor::{
    DraftKey, DraftStore, EditorFocusField, MAX_DRAFT_BYTES, PrdDraft, RightPaneTab, TaskDraft,
};
use anvil_desktop::macos::{
    NotificationDispatcher, PendingReviewMenuModel, RecordingNotificationBackend,
    sanitize_notification_text,
};
use anvil_desktop::review_cockpit::{DiffLineKind, parse_unified_diff};
use anvil_desktop::runtime::{AnvilRuntimeBridge, RuntimeCommand, RuntimeEvent};
use anvil_desktop::theme::DesignSystem;
use anvil_desktop::{
    ConfirmCas, ExitEditor, OpenInbox, SaveDraft, WorkbenchShell, register_keybindings,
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

fn sample_inspection(revision: u64, title: &str) -> TaskInspectionResponseV2 {
    serde_json::from_value(json!({
        "api_version": "2.0",
        "repository_id": REPO_ID,
        "prd_id": "default",
        "task_id": "T010",
        "stored_task_id": "T010",
        "revision": revision,
        "editable": true,
        "editability_reason": null,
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
            "commands_run": [{ "command": "cargo test --workspace", "exit_code": 0 }],
            "files_changed": ["src/editor.rs"],
            "submitted_at": "2026-12-07T16:00:00Z"
        },
        "attempt_view": {
            "claim_id": "C170D19D0",
            "actor": "fakoli",
            "generation": 1
        },
        "evidence_preflight": { "ok": true, "missing": [] },
        "reviews": [
            { "angle": "Correctness", "reviewer": "critic", "verdict": "PASS" }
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
            "text": "Should DraftStore encrypt or chmod 0600?",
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
}

async fn spawn_roundtrip_mock() -> (String, Arc<RoundtripMockState>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let mock = Arc::new(RoundtripMockState {
        task_revision: Mutex::new(1),
        prd_revision: Mutex::new(1),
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
                            "workflow": { "enabled": true, "actor": "fakoli", "reason": null },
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
                    ("GET", path) if path == format!("/api/v2/repositories/{REPO_ID}/prds/default") => (
                        "200 OK",
                        json!({
                            "api_version": "2.0",
                            "repository_id": REPO_ID,
                            "prd_id": "default",
                            "title": "Core PRD",
                            "status": "approved",
                            "revision": *st.prd_revision.lock().unwrap(),
                            "is_default": true,
                            "content_available": true,
                            "source_digest": "digest-v1",
                            "content_digest": "digest-v1",
                            "source_size_bytes": 18,
                            "markdown": "# Core PRD\nInitial\n",
                            "decisions": [{
                                "id": "DEC-1",
                                "kind": "open_question",
                                "location": "Section 4",
                                "text": "Should DraftStore chmod 0600?",
                                "context_paragraph": "Local draft persistence",
                                "suggested_resolution_field": "resolution",
                                "prd_ref": "default"
                            }],
                            "counts_by_kind": { "open_question": 1 },
                            "parse_warnings": []
                        }),
                    ),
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
                            serde_json::to_value(sample_inspection(rev, "Desktop Right Pane"))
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
                                serde_json::to_value(sample_inspection(*rev, title)).unwrap(),
                            )
                        }
                    }
                    ("POST", path) if path == format!("/api/v2/repositories/{REPO_ID}/prds/default/revise") => {
                        *st.last_prd_revise.lock().unwrap() = Some(req_json.clone());
                        let mut rev = st.prd_revision.lock().unwrap();
                        *rev += 1;
                        let md = req_json
                            .get("markdown")
                            .and_then(Value::as_str)
                            .unwrap_or("# Updated");
                        (
                            "200 OK",
                            json!({
                                "api_version": "2.0",
                                "repository_id": REPO_ID,
                                "prd_id": "default",
                                "title": "Core PRD",
                                "status": "approved",
                                "revision": *rev,
                                "is_default": true,
                                "content_available": true,
                                "source_digest": "digest-v2",
                                "content_digest": "digest-v2",
                                "source_size_bytes": md.len(),
                                "markdown": md,
                                "decisions": [],
                                "counts_by_kind": {},
                                "parse_warnings": []
                            }),
                        )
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
                        st.confirm_hits.fetch_add(1, Ordering::SeqCst);
                        if st.confirm_outcome_unknown.load(Ordering::SeqCst) {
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
                    ("POST", path) if path == format!("/api/v2/repositories/{REPO_ID}/prds/default/actions/preview") => (
                        "200 OK",
                        json!({
                            "preview_id": "prev-prd-1",
                            "title": "Resolve Decision DEC-1",
                            "details": ["Writes resolution into PRD"],
                            "requires_confirmation": true,
                            "requires_reason": false,
                            "resolutions": null
                        }),
                    ),
                    ("POST", path) if path == format!("/api/v2/repositories/{REPO_ID}/prds/default/actions/confirm") => (
                        "200 OK",
                        json!({
                            "api_version": "2.0",
                            "repository_id": REPO_ID,
                            "prd_id": "default",
                            "title": "Core PRD",
                            "status": "approved",
                            "revision": 1,
                            "is_default": true,
                            "content_available": true,
                            "source_digest": "digest-v1",
                            "content_digest": "digest-v1",
                            "source_size_bytes": 18,
                            "markdown": "# Core PRD\nInitial\n",
                            "decisions": [],
                            "counts_by_kind": {},
                            "parse_warnings": []
                        }),
                    ),
                    ("POST", path) if path == format!("/api/v2/repositories/{REPO_ID}/execution/preview") => {
                        *st.last_exec_req.lock().unwrap() = Some(req_json.clone());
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
                        json!({ "ok": false, "code": "not_found", "message": target }),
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
fn draft_store_atomic_permissions_traversal_and_size_bounds() {
    let tmp = TempDirGuard::new("drafts");
    let store = DraftStore::new(tmp.path());

    // Traversal-looking identifiers must stay inside root via hex-hashed filenames.
    let key = DraftKey::Task {
        repository_id: "../../etc".to_string(),
        prd_id: "../passwd".to_string(),
        task_id: "T/010".to_string(),
    };
    let mut draft = TaskDraft::from_inspection(&sample_inspection(1, "Original"));
    draft.repository_id = "../../etc".to_string();
    draft.prd_id = "../passwd".to_string();
    draft.task_id = "T/010".to_string();
    draft.dirty = true;

    store.save_task_draft(&draft).expect("save task draft");
    let entries: Vec<_> = std::fs::read_dir(tmp.path())
        .unwrap()
        .map(|e| e.unwrap().path())
        .collect();
    assert_eq!(entries.len(), 1);
    let fname = entries[0].file_name().unwrap().to_str().unwrap();
    assert!(fname.starts_with("task_") && fname.ends_with(".json"));

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = std::fs::metadata(&entries[0]).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600);
    }

    let loaded = store
        .load_task_draft(&key)
        .expect("load saved task draft")
        .expect("draft present");
    assert_eq!(loaded, draft);

    // Oversized draft write is rejected before hitting disk.
    let mut huge = draft.clone();
    huge.description = "x".repeat(MAX_DRAFT_BYTES + 128);
    let err = store.save_task_draft(&huge).unwrap_err();
    assert!(err.contains("exceeds maximum allowed size"));

    // Delete removes the local draft idempotently.
    store.delete(&key).expect("delete draft");
    assert!(store.load_task_draft(&key).unwrap().is_none());
    store.delete(&key).expect("idempotent delete");
}

#[test]
fn diff_parser_and_cas_modal_validation_and_agentic_draft_proposals() {
    let lines = parse_unified_diff(
        "diff --git a/x.rs b/x.rs\n--- a/x.rs\n+++ b/x.rs\n@@ -1,2 +1,2 @@\n-old\n+new\n same",
    );
    assert_eq!(lines[0].kind, DiffLineKind::FileHeader);
    assert_eq!(lines[1].kind, DiffLineKind::FileHeader);
    assert_eq!(lines[2].kind, DiffLineKind::FileHeader);
    assert_eq!(lines[3].kind, DiffLineKind::HunkHeader);
    assert_eq!(lines[4].kind, DiffLineKind::Removed);
    assert_eq!(lines[5].kind, DiffLineKind::Added);
    assert_eq!(lines[6].kind, DiffLineKind::Context);

    // CAS modal validation enforces resolution + reason + outcome_unknown lockout.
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
        submitting: false,
        outcome_unknown_banner: None,
        error_banner: None,
    };
    assert!(!modal.can_confirm());
    assert!(modal.validation_error().unwrap().contains("resolution"));

    modal.select_resolution_id("duplicate");
    assert_eq!(modal.selected_resolution, Some(CloseResolution::Duplicate));
    assert!(!modal.can_confirm());
    assert!(modal.validation_error().unwrap().contains("reason"));

    modal.reason = "Superseded by T011".to_string();
    assert!(modal.can_confirm());

    modal.outcome_unknown_banner = Some("outcome_unknown".to_string());
    assert!(!modal.can_confirm());

    // DraftProposal mutates only local TaskDraft (canonical inspection unchanged).
    let insp = sample_inspection(1, "Canonical Title");
    let mut draft = TaskDraft::from_inspection(&insp);
    let mut proposal = DraftProposal::build_for_draft(&draft);
    assert!(!proposal.applied);
    proposal.apply_to_draft(&mut draft);
    assert!(proposal.applied);
    assert!(draft.dirty);
    assert!(draft.description.contains("Scope & Constraints:"));
    assert_eq!(
        insp.task.get("title").and_then(Value::as_str),
        Some("Canonical Title")
    );
}

#[test]
fn macos_menu_model_and_notification_deduplication() {
    let inbox_v1 = sample_inbox(1);
    let model = PendingReviewMenuModel::from_inbox(&inbox_v1);
    assert_eq!(model.pending_count, 1);
    assert_eq!(model.decision_count, 1);
    assert_eq!(model.menu_bar_title(), "Anvil (2)");

    let backend = Arc::new(RecordingNotificationBackend::default());
    let mut dispatcher = NotificationDispatcher::with_backend(backend.clone());

    let first = dispatcher.notify_unseen(&inbox_v1);
    assert_eq!(first.len(), 1);
    // Repeated poll / SSE reconnect at the same revision must NOT emit duplicate notifications.
    let second = dispatcher.notify_unseen(&inbox_v1);
    assert!(second.is_empty());

    // Bumping revision generates a fresh notification once.
    let inbox_v2 = sample_inbox(2);
    let third = dispatcher.notify_unseen(&inbox_v2);
    assert_eq!(third.len(), 1);
    assert_eq!(backend.snapshot().len(), 2);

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

    // 1. Load task inspection (also restores nothing initially)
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

    // 2. Save local draft off-thread, then verify Reload restores it cleanly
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

    // 3. Simulate CAS 409 conflict: emits TaskRevisionConflict & keeps local draft intact!
    mock.revise_conflict.store(true, Ordering::SeqCst);
    bridge.send(RuntimeCommand::ReviseTask {
        repository_id: REPO_ID.to_string(),
        prd_id: "default".to_string(),
        task_id: "T010".to_string(),
        request: draft.build_revise_request(),
    });
    let mut conflict_msg = None;
    for _ in 0..40 {
        if let Ok(Ok(ev)) =
            tokio::time::timeout(Duration::from_millis(100), bridge.events_rx.recv()).await
            && let RuntimeEvent::TaskRevisionConflict(msg) = ev
        {
            conflict_msg = Some(msg);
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
            .is_some(),
        "dirty draft must stay preserved across 409 conflict"
    );

    // 4. Retry CAS save cleanly -> v1 -> v2 and discard local draft on success
    mock.revise_conflict.store(false, Ordering::SeqCst);
    bridge.send(RuntimeCommand::ReviseTask {
        repository_id: REPO_ID.to_string(),
        prd_id: "default".to_string(),
        task_id: "T010".to_string(),
        request: draft.build_revise_request(),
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
    let updated = revised_insp.expect("task revised");
    assert_eq!(updated.revision, 2);
    assert!(
        store
            .load_task_draft(&DraftKey::Task {
                repository_id: REPO_ID.to_string(),
                prd_id: "default".to_string(),
                task_id: "T010".to_string(),
            })
            .unwrap()
            .is_none(),
        "local draft deleted after successful CAS save"
    );

    // 5. Execution Preview -> Confirm (Run + Continue) and ConfirmCas 409 outcome_unknown no-replay
    let exec_target = CasPreviewTarget::Execution {
        repository_id: REPO_ID.to_string(),
        prd_id: "default".to_string(),
        task_id: "T010".to_string(),
        operation: ExecutionPreviewOperation::Continue,
        task_version: "deadbeef".repeat(8),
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

    // outcome_unknown must make exactly ONE confirm request and surface CasOutcomeUnknown (no retry)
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
        duplicate_of: None,
    });
    let mut saw_unknown = false;
    for _ in 0..40 {
        if let Ok(Ok(ev)) =
            tokio::time::timeout(Duration::from_millis(100), bridge.events_rx.recv()).await
            && let RuntimeEvent::CasOutcomeUnknown(msg) = ev
        {
            assert!(msg.contains("outcome_unknown"));
            saw_unknown = true;
            break;
        }
    }
    assert!(saw_unknown);
    assert_eq!(mock.confirm_hits.load(Ordering::SeqCst), 1);

    // 6. RevisePrd roundtrip
    let prd_draft = PrdDraft {
        repository_id: REPO_ID.to_string(),
        prd_id: "default".to_string(),
        base_revision: 1,
        base_source_digest: Some("digest-v1".to_string()),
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
            assert_eq!(doc.revision, 2);
            saw_prd_revised = true;
            break;
        }
    }
    assert!(saw_prd_revised);
    assert!(mock.last_prd_revise.lock().unwrap().is_some());
    assert!(mock.last_task_revise.lock().unwrap().is_some());
    assert!(mock.last_exec_req.lock().unwrap().is_some());

    bridge.shutdown();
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

    let catalog_json = serde_json::from_value(json!({
        "api_version": "2.0",
        "csrf_token": "mock-csrf-token",
        "machine": { "id": "local", "label": "dev", "kind": "local" },
        "workflow": { "enabled": true, "actor": "fakoli", "reason": null },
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

    // Feed CatalogLoaded + SnapshotLoaded + TaskInspectionLoaded + repeated InboxLoaded
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.handle_runtime_event(RuntimeEvent::CatalogLoaded(catalog_json), cx);
            shell.handle_runtime_event(RuntimeEvent::SnapshotLoaded(snapshot_json), cx);
            shell.handle_runtime_event(
                RuntimeEvent::TaskInspectionLoaded(sample_inspection(1, "Task Ten")),
                cx,
            );
            shell.handle_runtime_event(RuntimeEvent::InboxLoaded(sample_inbox(1)), cx);
            shell.handle_runtime_event(RuntimeEvent::InboxLoaded(sample_inbox(1)), cx);
        });
    });
    cx.run_until_parked();

    // Check macOS menu sync + deduplicated notification delivery
    cx.read(|app| {
        assert_eq!(recorder.snapshot().len(), 1);
        let menus = app.get_menus().expect("app menus set");
        assert!(menus.iter().any(|m| m.name == "Anvil (2)"));
    });

    // Focus TaskTitle inside Document tab: typing 'j' and 'k' must append to title, NOT switch task!
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.select_task("T010".into(), cx);
            shell.handle_runtime_event(
                RuntimeEvent::TaskInspectionLoaded(sample_inspection(1, "Task Ten")),
                cx,
            );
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

    // Agentic DraftProposal refinement modifies ONLY local draft
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.propose_draft_refinement(cx);
            shell.apply_draft_proposal(cx);
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(s.task_draft.as_ref().unwrap().description.contains("Scope & Constraints:"));
        assert!(s.draft_proposal.as_ref().unwrap().applied);
    });

    // Dispatch Escape (ExitEditor) then switch tabs ReviewEvidence / VersionsActivity
    cx.dispatch_action(window, ExitEditor);
    cx.run_until_parked();
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.set_right_tab(RightPaneTab::ReviewEvidence, cx);
            shell.set_right_tab(RightPaneTab::VersionsActivity, cx);
            shell.set_right_tab(RightPaneTab::Document, cx);
            shell.save_active_draft(cx);
            shell.open_prd_action_preview(PrdActionKind::Approve, None, cx);
        });
    });
    cx.dispatch_action(window, SaveDraft);
    cx.dispatch_action(window, OpenInbox);
    cx.run_until_parked();

    // Open CAS Modal with required resolution & reason; test validation + double-submit + outcome_unknown
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.handle_runtime_event(
                RuntimeEvent::CasPreviewLoaded {
                    target: CasPreviewTarget::TaskAction {
                        repository_id: REPO_ID.to_string(),
                        prd_id: "default".to_string(),
                        task_id: "T010".to_string(),
                        action: TaskActionKind::Close,
                        task_version: "abcd".repeat(16),
                    },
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

    // Attempt ConfirmCas before selecting resolution -> blocked cleanly with error banner
    cx.dispatch_action(window, ConfirmCas);
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        let Some(CasModalState::Ready(ready)) = &s.cas_modal else {
            panic!("modal must remain open");
        };
        assert!(!ready.submitting);
        assert!(ready.error_banner.is_some());
    });

    // Select resolution and type reason into modal, then ConfirmCas sets submitting=true once
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.select_cas_resolution("duplicate", cx);
        });
    });
    cx.run_until_parked();
    cx.simulate_keystrokes(window, "d u p e");
    cx.dispatch_action(window, ConfirmCas);
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        let Some(CasModalState::Ready(ready)) = &s.cas_modal else {
            panic!("modal still submitting");
        };
        assert_eq!(ready.reason, "dupe");
        assert!(ready.submitting);
        assert!(!ready.can_confirm());
    });

    // Inject CasOutcomeUnknown -> clears submitting and locks confirm with recovery banner
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.handle_runtime_event(
                RuntimeEvent::CasOutcomeUnknown("outcome_unknown: please refresh".into()),
                cx,
            );
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        let Some(CasModalState::Ready(ready)) = &s.cas_modal else {
            panic!("modal stays open on outcome_unknown");
        };
        assert!(!ready.submitting);
        assert!(!ready.can_confirm());
        assert!(ready.outcome_unknown_banner.is_some());
    });
}
