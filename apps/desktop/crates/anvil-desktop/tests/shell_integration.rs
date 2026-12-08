use anvil_client::AnvilClientConfig;
use anvil_desktop::runtime::AnvilRuntimeBridge;
use anvil_desktop::state::{normalize_stage, ActiveLens, AppState, ConnectionStatus, LeftViewMode};
use anvil_desktop::theme::{DesignSystem, DESIGN_TOKENS_JSON, ThemeId};
use anvil_desktop::{
    ClosePalette, DesktopLaunchConfig, NextTask, PaletteConfirm, PaletteDown, PaletteUp, PrevTask,
    TogglePalette, ToggleRail, ToggleTheme, ViewColumns, ViewGraph, ViewStages, WorkbenchShell,
    register_keybindings,
};
use gpui::{Rgba, TestAppContext, VisualContext};
use serde_json::{json, Value};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::TcpListener;

const REPO_ID: &str = "0123456789abcdef01234567";

#[test]
fn design_tokens_match_embedded_json_exactly() {
    let ds = DesignSystem::from_embedded().expect("parse embedded design tokens");
    assert_eq!(ds.schema_version, "1.0");
    assert_eq!(ds.layout.rail_width, 224.0);
    assert_eq!(ds.layout.left_pane_default_percent, 47.0);
    assert_eq!(ds.layout.left_pane_min_width, 320.0);
    assert_eq!(ds.layout.right_pane_min_width, 360.0);
    assert_eq!(ds.layout.titlebar_height, 42.0);
    assert_eq!(ds.spacing.xs, 4.0);
    assert_eq!(ds.spacing.xxl, 24.0);
    assert_eq!(ds.typography.base, 13.0);

    assert_eq!(ds.forge_dark.label, "Forge Dark");
    assert!(ds.forge_dark.is_dark);
    assert_eq!(ds.drafting_table.label, "Drafting Table");
    assert!(!ds.drafting_table.is_dark);

    let raw: Value = serde_json::from_str(DESIGN_TOKENS_JSON).unwrap();
    let dark_colors = raw["themes"]["forge_dark"]["colors"].as_object().unwrap();
    let light_colors = raw["themes"]["drafting_table"]["colors"].as_object().unwrap();
    assert_eq!(dark_colors.len(), 30);
    assert_eq!(light_colors.len(), 30);

    let parse = |key: &str, table: &serde_json::Map<String, Value>| -> Rgba {
        let hex = table[key]["rgba_u32"].as_str().unwrap();
        anvil_desktop::theme::parse_rgba_u32(hex).unwrap()
    };
    assert_eq!(ds.forge_dark.bg_app, parse("bg_app", dark_colors));
    assert_eq!(ds.forge_dark.accent, parse("accent", dark_colors));
    assert_eq!(ds.drafting_table.bg_app, parse("bg_app", light_colors));
    assert_eq!(ds.drafting_table.accent, parse("accent", light_colors));

    let launch = DesktopLaunchConfig {
        base_url: "http://127.0.0.1:8780".to_string(),
        bearer_token: Some("desktop-secret-token".to_string()),
    };
    let launch_dbg = format!("{launch:?}");
    assert!(!launch_dbg.contains("desktop-secret-token"));
    assert!(launch_dbg.contains("[REDACTED]"));
}

#[test]
fn app_state_navigation_stages_columns_graph_and_palette() {
    let ds = DesignSystem::from_embedded().unwrap();
    let mut state = AppState::new(ds);
    assert_eq!(state.theme, ThemeId::ForgeDark);
    state.toggle_theme();
    assert_eq!(state.theme, ThemeId::DraftingTable);

    // Clamp split pointer respecting left/right minimums
    state.set_split_from_pointer(100.0, 0.0, 1000.0);
    assert!((state.split_percent - 32.0).abs() < 0.01);
    state.set_split_from_pointer(900.0, 0.0, 1000.0);
    assert!((state.split_percent - 64.0).abs() < 0.01);

    let snapshot_json = json!({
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
                        "ref": { "prd_id": "default", "task_id": "T001" },
                        "local_id": "T001",
                        "title": "Done task",
                        "status": "done",
                        "priority": "high",
                        "dependency_refs": []
                    },
                    {
                        "ref": { "prd_id": "default", "task_id": "T002" },
                        "local_id": "T002",
                        "title": "Ready foundation",
                        "status": "ready",
                        "priority": "high",
                        "dependency_refs": ["T001"]
                    },
                    {
                        "ref": { "prd_id": "default", "task_id": "T003" },
                        "local_id": "T003",
                        "title": "Review target",
                        "status": "needs_review",
                        "priority": "critical",
                        "dependency_refs": ["T002"]
                    },
                    {
                        "ref": { "prd_id": "default", "task_id": "T004" },
                        "local_id": "T004",
                        "title": "Cyclic A",
                        "status": "drafted",
                        "priority": "low",
                        "dependency_refs": ["T005"]
                    },
                    {
                        "ref": { "prd_id": "default", "task_id": "T005" },
                        "local_id": "T005",
                        "title": "Cyclic B",
                        "status": "drafted",
                        "priority": "low",
                        "dependency_refs": ["T004"]
                    }
                ]
            }
        },
        "task_revisions": { "default:T003": 4 },
        "task_editability": {},
        "workflow": {}
    });
    state.apply_snapshot(serde_json::from_value(snapshot_json).unwrap());

    // `done` is collapsed by default so T001 is hidden in Stages `j`/`k`
    let visible = state.ordered_visible_task_ids();
    assert_eq!(visible, vec!["T003", "T002", "T004", "T005"]);
    assert_eq!(state.selected_task_id.as_deref(), Some("T003"));
    assert_eq!(state.select_next_task().as_deref(), Some("T002"));
    assert_eq!(state.select_next_task().as_deref(), Some("T004"));
    assert_eq!(state.select_prev_task().as_deref(), Some("T002"));

    // Expanding `done` exposes T001 in navigation order
    state.toggle_stage("done");
    assert!(state.ordered_visible_task_ids().contains(&"T001".to_string()));

    // Graph topological layering resolves roots & cycle cleanly without hanging
    let layers = state.dependency_layers();
    assert_eq!(layers[0].tasks[0].task_id, "T001");
    assert_eq!(layers[1].tasks[0].task_id, "T002");
    assert_eq!(layers[2].tasks[0].task_id, "T003");
    assert!(!layers[3].tasks.is_empty());

    // Status normalization matches Anvil State terminal & rework semantics
    assert_eq!(normalize_stage("accepted"), "done");
    assert_eq!(normalize_stage("rejected"), "drafted");
    assert_eq!(normalize_stage("needs_review"), "needs_review");

    // Cross-PRD dependencies do not collide with intra-PRD task IDs
    let scoped_snap = json!({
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
                "prds": [{ "ref": { "prd_id": "ui-v2" }, "title": "UI v2", "status": "approved" }],
                "tasks": [
                    {
                        "ref": { "prd_id": "ui-v2", "task_id": "T001" },
                        "local_id": "T001",
                        "title": "Approved item",
                        "status": "accepted",
                        "priority": "high",
                        "dependency_refs": [{ "prd_id": "other-prd", "task_id": "T001" }]
                    },
                    {
                        "ref": { "prd_id": "ui-v2", "task_id": "T002" },
                        "local_id": "T002",
                        "title": "Next ready",
                        "status": "ready",
                        "priority": "high",
                        "dependency_refs": [{ "prd_id": "ui-v2", "task_id": "T001" }]
                    }
                ]
            }
        },
        "task_revisions": {},
        "task_editability": {},
        "workflow": {}
    });
    let mut scoped_state = AppState::new(DesignSystem::from_embedded().unwrap());
    scoped_state.apply_snapshot(serde_json::from_value(scoped_snap).unwrap());
    assert_eq!(scoped_state.selected_prd_id, "ui-v2");
    assert_eq!(scoped_state.ordered_visible_task_ids(), vec!["T002"]);
    let scoped_layers = scoped_state.dependency_layers();
    assert_eq!(scoped_layers.len(), 2);
    assert_eq!(scoped_layers[0].tasks[0].depends_on, vec!["other-prd:T001"]);
    assert_eq!(scoped_layers[1].tasks[0].depends_on, vec!["T001"]);

    // Palette filtering matches tasks & views
    state.set_palette_query("review target");
    let items = state.filtered_palette_items();
    assert_eq!(items.len(), 1);
    assert!(items[0].label.contains("T003"));
}

async fn spawn_workbench_mock() -> (String, Arc<AtomicUsize>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let sse_hits = Arc::new(AtomicUsize::new(0));
    let sse_hits_srv = Arc::clone(&sse_hits);

    tokio::spawn(async move {
        let mut req_idx = 0usize;
        while let Ok((mut socket, _)) = listener.accept().await {
            let sse_hits_conn = Arc::clone(&sse_hits_srv);
            let idx = req_idx;
            req_idx += 1;
            tokio::spawn(async move {
                let mut reader = BufReader::new(&mut socket);
                let mut first_line = String::new();
                let _ = reader.read_line(&mut first_line).await;
                let mut parts = first_line.split_whitespace();
                let method = parts.next().unwrap_or("");
                let target = parts.next().unwrap_or("");

                loop {
                    let mut line = String::new();
                    if reader.read_line(&mut line).await.unwrap_or(0) == 0 {
                        break;
                    }
                    if line == "\r\n" || line == "\n" {
                        break;
                    }
                }

                let (status, body) = match (method, target) {
                    ("GET", "/api/v2/catalog") => (
                        200,
                        json!({
                            "api_version": "2.0",
                            "machine": { "id": "local", "label": "dev", "kind": "local" },
                            "repositories": [{
                                "id": REPO_ID,
                                "label": "anvil-core",
                                "project_id": "anvil-ui-v2",
                                "expected_schema_version": 28,
                                "writable": true,
                                "native_writer": true
                            }],
                            "workflow": { "enabled": true, "actor": "operator", "reason": null },
                            "csrf_token": "csrf-gpui"
                        }),
                    ),
                    ("GET", "/api/v2/inbox") => (
                        200,
                        json!({
                            "api_version": "2.0",
                            "observed_at": "2026-12-07T16:10:00Z",
                            "tasks": [{
                                "repository_id": REPO_ID,
                                "repository_label": "anvil-core",
                                "project_id": "anvil-ui-v2",
                                "prd_id": "default",
                                "task_id": "T009",
                                "stored_task_id": "T009",
                                "title": "GPUI Shell",
                                "priority": "high",
                                "updated_at": "2026-12-07T16:10:00Z",
                                "revision": 2,
                                "has_evidence": false,
                                "actions": []
                            }],
                            "decisions": [],
                            "repository_errors": [],
                            "summary": {
                                "repositories_total": 1,
                                "repositories_ok": 1,
                                "repositories_failed": 0,
                                "needs_review_count": 1,
                                "decision_count": 0
                            }
                        }),
                    ),
                    ("GET", p) if p.ends_with("/snapshot") => {
                        let rev = if sse_hits_conn.load(Ordering::SeqCst) > 0 && idx > 2 {
                            3
                        } else {
                            1
                        };
                        (
                            200,
                            json!({
                                "api_version": "2.0",
                                "observed_at": "2026-12-07T16:10:00Z",
                                "machine": { "id": "local", "label": "dev", "kind": "local" },
                                "repository": {
                                    "id": REPO_ID,
                                    "label": "anvil-core",
                                    "project_id": "anvil-ui-v2",
                                    "expected_schema_version": 28,
                                    "writable": true,
                                    "native_writer": true
                                },
                                "snapshot": {
                                    "payload": {
                                        "prds": [{ "ref": { "prd_id": "default" }, "title": "Core PRD", "status": "approved" }],
                                        "tasks": [
                                            { "ref": { "prd_id": "default", "task_id": "T008" }, "local_id": "T008", "title": "Rust Client", "status": "ready", "priority": "high", "dependency_refs": [] },
                                            { "ref": { "prd_id": "default", "task_id": "T009" }, "local_id": "T009", "title": "GPUI Shell", "status": "needs_review", "priority": "high", "dependency_refs": ["T008"] }
                                        ]
                                    }
                                },
                                "task_revisions": { "default:T008": 1, "default:T009": rev },
                                "task_editability": {},
                                "workflow": {}
                            }),
                        )
                    }
                    ("GET", p) if p.contains("/prds/default") => (
                        200,
                        json!({
                            "api_version": "2.0",
                            "repository_id": REPO_ID,
                            "prd_id": "default",
                            "title": "Core PRD",
                            "status": "approved",
                            "revision": 2,
                            "is_default": true,
                            "content_available": true,
                            "source_digest": null,
                            "content_digest": null,
                            "source_size_bytes": 10,
                            "markdown": "# Core PRD",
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
                    ("GET", "/api/v2/events") => {
                        sse_hits_conn.fetch_add(1, Ordering::SeqCst);
                        let head = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n";
                        let _ = socket.write_all(head.as_bytes()).await;
                        let hello = json!({
                            "api_version": "2.0",
                            "observed_at": "2026-12-07T16:10:00Z",
                            "repositories": [{
                                "repository_id": REPO_ID,
                                "available": true,
                                "event_count": 10,
                                "frontier_sha256": "a".repeat(64),
                                "size_bytes": 1024
                            }]
                        });
                        let _ = socket
                            .write_all(format!("event: hello\ndata: {hello}\n\n").as_bytes())
                            .await;
                        let _ = socket.flush().await;
                        tokio::time::sleep(Duration::from_millis(60)).await;
                        let delta = json!({
                            "api_version": "2.0",
                            "observed_at": "2026-12-07T16:10:05Z",
                            "repositories": [{
                                "repository_id": REPO_ID,
                                "available": true,
                                "event_count": 11,
                                "frontier_sha256": "b".repeat(64),
                                "size_bytes": 1088
                            }]
                        });
                        let _ = socket
                            .write_all(format!("event: frontier\ndata: {delta}\n\n").as_bytes())
                            .await;
                        let _ = socket.flush().await;
                        tokio::time::sleep(Duration::from_millis(400)).await;
                        return;
                    }
                    _ => (404, json!({ "ok": false, "error": { "code": "not_found", "message": "Missing" } })),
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

    (format!("http://{addr}"), sse_hits)
}

#[tokio::test]
async fn runtime_bridge_streams_catalog_snapshot_and_sse_off_render_thread() {
    let (base_url, sse_hits) = spawn_workbench_mock().await;
    let bridge = AnvilRuntimeBridge::start(AnvilClientConfig::local(&base_url))
        .expect("start runtime bridge");

    let ds = DesignSystem::from_embedded().unwrap();
    let mut state = AppState::new(ds);
    let mut saw_catalog = false;
    let mut saw_snapshot = false;
    let mut saw_inbox = false;
    let mut saw_sse_delta = false;

    for _ in 0..40 {
        let Ok(Ok(event)) =
            tokio::time::timeout(Duration::from_millis(100), bridge.events_rx.recv()).await
        else {
            continue;
        };
        match event {
            anvil_desktop::runtime::RuntimeEvent::CatalogLoaded(cat) => {
                saw_catalog = true;
                state.apply_catalog(cat);
            }
            anvil_desktop::runtime::RuntimeEvent::InboxLoaded(inbox) => {
                saw_inbox = true;
                state.inbox = Some(inbox);
            }
            anvil_desktop::runtime::RuntimeEvent::SnapshotLoaded(snap) => {
                saw_snapshot = true;
                state.apply_snapshot(snap);
            }
            anvil_desktop::runtime::RuntimeEvent::PrdLoaded(doc) => {
                state.active_prd = Some(doc);
            }
            anvil_desktop::runtime::RuntimeEvent::BundlesLoaded(b) => {
                state.bundles = Some(b);
            }
            anvil_desktop::runtime::RuntimeEvent::Frontier(upd) => {
                state.apply_frontier_update(upd);
                if state
                    .latest_frontier
                    .as_ref()
                    .and_then(|f| f.repositories.first())
                    .and_then(|r| r.event_count)
                    == Some(11)
                {
                    saw_sse_delta = true;
                }
            }
            anvil_desktop::runtime::RuntimeEvent::Error(err) => {
                panic!("unexpected runtime error: {err}");
            }
            _ => {}
        }
        if saw_catalog && saw_snapshot && saw_inbox && saw_sse_delta {
            break;
        }
    }

    assert!(saw_catalog);
    assert!(saw_snapshot);
    assert!(saw_inbox);
    assert!(saw_sse_delta);
    assert_eq!(sse_hits.load(Ordering::SeqCst), 1);
    assert_eq!(state.selected_repo_id.as_deref(), Some(REPO_ID));
    assert_eq!(state.tasks_for_active_prd().len(), 2);

    bridge.shutdown();
}

#[tokio::test]
async fn runtime_bridge_resolves_named_prds_and_drops_without_blocking() {
    // 1. Named PRD repo ("custom-prd", no "default") resolves cleanly with zero 404 errors.
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        while let Ok((mut socket, _)) = listener.accept().await {
            tokio::spawn(async move {
                let mut reader = BufReader::new(&mut socket);
                let mut first = String::new();
                let _ = reader.read_line(&mut first).await;
                let mut parts = first.split_whitespace();
                let method = parts.next().unwrap_or("");
                let target = parts.next().unwrap_or("");
                loop {
                    let mut l = String::new();
                    if reader.read_line(&mut l).await.unwrap_or(0) == 0 || l == "\r\n" || l == "\n" {
                        break;
                    }
                }
                let (status, body) = match (method, target) {
                    ("GET", "/api/v2/catalog") => (
                        200,
                        json!({
                            "api_version": "2.0",
                            "machine": { "id": "local", "label": "dev", "kind": "local" },
                            "repositories": [{
                                "id": REPO_ID,
                                "label": "named-repo",
                                "project_id": "anvil-ui-v2",
                                "expected_schema_version": 28,
                                "writable": true,
                                "native_writer": true
                            }],
                            "workflow": { "enabled": true }
                        }),
                    ),
                    ("GET", p) if p.ends_with("/snapshot") => (
                        200,
                        json!({
                            "api_version": "2.0",
                            "observed_at": "2026-12-07T16:10:00Z",
                            "machine": { "id": "local", "label": "dev", "kind": "local" },
                            "repository": {
                                "id": REPO_ID,
                                "label": "named-repo",
                                "project_id": "anvil-ui-v2",
                                "expected_schema_version": 28,
                                "writable": true,
                                "native_writer": true
                            },
                            "snapshot": {
                                "payload": {
                                    "prds": [{ "ref": { "prd_id": "custom-prd" }, "title": "Custom PRD", "status": "approved" }],
                                    "tasks": [{ "ref": { "prd_id": "custom-prd", "task_id": "T100" }, "local_id": "T100", "title": "Custom task", "status": "ready", "priority": "high" }]
                                }
                            },
                            "task_revisions": { "custom-prd:T100": 2 },
                            "task_editability": {},
                            "workflow": {}
                        }),
                    ),
                    ("GET", p) if p.ends_with("/prds/custom-prd") => (
                        200,
                        json!({
                            "api_version": "2.0",
                            "repository_id": REPO_ID,
                            "prd_id": "custom-prd",
                            "title": "Custom PRD",
                            "status": "approved",
                            "revision": 1,
                            "is_default": false,
                            "content_available": true,
                            "markdown": "# Custom",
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
                            "prd_id": "custom-prd",
                            "plans": [],
                            "truncated": false,
                            "pagination": {}
                        }),
                    ),
                    ("GET", "/api/v2/inbox") => (
                        200,
                        json!({
                            "api_version": "2.0",
                            "observed_at": "2026-12-07T16:10:00Z",
                            "tasks": [],
                            "decisions": [{
                                "repository_id": REPO_ID,
                                "repository_label": "named-repo",
                                "project_id": "anvil-ui-v2",
                                "prd_id": "custom-prd",
                                "decision_id": "D001",
                                "kind": "needs_decision",
                                "location": "## Open Questions",
                                "text": "Decide layout",
                                "suggested_resolution_field": "resolution"
                            }],
                            "repository_errors": [],
                            "summary": {
                                "repositories_total": 1,
                                "repositories_ok": 1,
                                "repositories_failed": 0,
                                "needs_review_count": 0,
                                "decision_count": 1
                            }
                        }),
                    ),
                    ("GET", "/api/v2/events") => {
                        let head = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n";
                        let _ = socket.write_all(head.as_bytes()).await;
                        tokio::time::sleep(Duration::from_millis(250)).await;
                        return;
                    }
                    _ => (404, json!({ "ok": false, "error": { "code": "not_found", "message": "Unexpected 404" } })),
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

    let bridge = AnvilRuntimeBridge::start(AnvilClientConfig::local(format!("http://{addr}")))
        .expect("start named prd bridge");
    let mut state = AppState::new(DesignSystem::from_embedded().unwrap());
    for _ in 0..30 {
        let Ok(Ok(ev)) =
            tokio::time::timeout(Duration::from_millis(50), bridge.events_rx.recv()).await
        else {
            continue;
        };
        match ev {
            anvil_desktop::runtime::RuntimeEvent::CatalogLoaded(cat) => state.apply_catalog(cat),
            anvil_desktop::runtime::RuntimeEvent::SnapshotLoaded(snap) => state.apply_snapshot(snap),
            anvil_desktop::runtime::RuntimeEvent::PrdLoaded(doc) => state.active_prd = Some(doc),
            anvil_desktop::runtime::RuntimeEvent::InboxLoaded(inbox) => state.inbox = Some(inbox),
            anvil_desktop::runtime::RuntimeEvent::Error(e) => {
                panic!("named PRD repo should not fail with HTTP error: {e}");
            }
            _ => {}
        }
        if state.snapshot.is_some() && state.active_prd.is_some() && state.inbox.is_some() {
            break;
        }
    }
    assert_eq!(state.selected_prd_id, "custom-prd");
    assert_eq!(
        state.active_prd.as_ref().map(|p| p.prd_id.as_str()),
        Some("custom-prd")
    );
    assert_eq!(state.inbox.as_ref().map(|i| i.decisions.len()), Some(1));
    bridge.shutdown();

    // 2. Dropping a bridge connected to a tarpit server never blocks the caller thread.
    let tarpit = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let tarpit_addr = tarpit.local_addr().unwrap();
    tokio::spawn(async move {
        let mut held = Vec::new();
        while let Ok((socket, _)) = tarpit.accept().await {
            held.push(socket);
        }
    });
    let blocked_bridge = AnvilRuntimeBridge::start(
        AnvilClientConfig::local(format!("http://{tarpit_addr}")).with_timeout(Duration::from_secs(20)),
    )
    .unwrap();
    let started = std::time::Instant::now();
    drop(blocked_bridge);
    assert!(started.elapsed() < Duration::from_millis(300));
}

#[gpui::test]
async fn gpui_shell_updates_reactively_and_dispatches_actions(cx: &mut TestAppContext) {
    let rt = tokio::runtime::Runtime::new().unwrap();
    let (base_url, _sse_hits) = rt.block_on(spawn_workbench_mock());

    let bridge =
        AnvilRuntimeBridge::start(AnvilClientConfig::local(&base_url)).expect("start runtime bridge");
    let design = DesignSystem::from_embedded().unwrap();

    cx.update(register_keybindings);
    let (shell_entity, window_cx) = cx.add_window_view(|window, cx| {
        let view = WorkbenchShell::new(design, None, cx);
        let focus = gpui::Focusable::focus_handle(&view, cx);
        window.focus(&focus, cx);
        view
    });
    let window = window_cx.window_handle();

    // Drain bridge events onto the GPUI foreground test thread without registering cross-thread wakers.
    let executor = cx.background_executor.clone();
    for _ in 0..40 {
        executor.timer(Duration::from_millis(25)).await;
        cx.update(|app| {
            shell_entity.update(app, |shell, cx| {
                while let Ok(ev) = bridge.events_rx.try_recv() {
                    shell.handle_runtime_event(ev, cx);
                }
            });
        });
        cx.run_until_parked();
        let ready = cx.read(|app| {
            let state = shell_entity.read(app).state.read(app);
            matches!(state.connection_status, ConnectionStatus::Connected)
                && state
                    .latest_frontier
                    .as_ref()
                    .and_then(|f| f.repositories.first())
                    .and_then(|r| r.event_count)
                    == Some(11)
                && state.snapshot.is_some()
        });
        if ready {
            break;
        }
    }

    cx.read(|app| {
        let state = shell_entity.read(app).state.read(app);
        assert_eq!(state.connection_status, ConnectionStatus::Connected);
        assert_eq!(state.selected_repo_id.as_deref(), Some(REPO_ID));
        assert_eq!(state.selected_task_id.as_deref(), Some("T009"));
        assert_eq!(
            state
                .inbox
                .as_ref()
                .map(|i| i.summary.needs_review_count),
            Some(1)
        );
        let tasks = state.tasks_for_active_prd();
        assert_eq!(tasks.len(), 2);
    });

    // Stale events from a non-selected repository are discarded cleanly
    let stale_snap: anvil_client::RepositorySnapshotResponseV2 = serde_json::from_value(json!({
        "api_version": "2.0",
        "observed_at": "2026-12-07T16:10:00Z",
        "machine": { "id": "local", "label": "dev", "kind": "local" },
        "repository": {
            "id": "aaaaaaaaaaaaaaaaaaaaaaaa",
            "label": "stale",
            "project_id": "other",
            "expected_schema_version": 28,
            "writable": false,
            "native_writer": false
        },
        "snapshot": { "payload": { "prds": [], "tasks": [] } },
        "task_revisions": {},
        "task_editability": {},
        "workflow": {}
    }))
    .unwrap();
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.handle_runtime_event(
                anvil_desktop::runtime::RuntimeEvent::SnapshotLoaded(stale_snap),
                cx,
            );
        });
    });
    cx.read(|app| {
        assert_eq!(
            shell_entity.read(app).state.read(app).selected_repo_id.as_deref(),
            Some(REPO_ID)
        );
        assert_eq!(
            shell_entity.read(app).state.read(app).tasks_for_active_prd().len(),
            2
        );
    });

    // Verify j / k transition selected_task_id deterministically (T009 -> T008 -> T009)
    cx.dispatch_action(window, NextTask);
    cx.read(|app| {
        assert_eq!(
            shell_entity.read(app).state.read(app).selected_task_id.as_deref(),
            Some("T008")
        );
    });
    cx.dispatch_action(window, PrevTask);
    cx.read(|app| {
        assert_eq!(
            shell_entity.read(app).state.read(app).selected_task_id.as_deref(),
            Some("T009")
        );
    });

    assert_eq!(LeftViewMode::Stages.label(), "List");
    assert_eq!(LeftViewMode::Columns.label(), "Board");
    assert_eq!(LeftViewMode::Graph.label(), "Dependencies");

    cx.dispatch_action(window, ToggleTheme);
    cx.dispatch_action(window, ViewColumns);
    cx.dispatch_action(window, ViewGraph);
    cx.dispatch_action(window, ViewStages);
    cx.dispatch_action(window, ToggleRail);
    cx.dispatch_action(window, TogglePalette);
    // Background NextTask must not fire while palette is open; Down + Enter executes palette item
    cx.dispatch_action(window, NextTask);
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(s.palette_open);
        assert_eq!(s.selected_task_id.as_deref(), Some("T009"));
    });
    cx.dispatch_action(window, PaletteDown);
    cx.dispatch_action(window, PaletteUp);
    cx.dispatch_action(window, ClosePalette);
    cx.run_until_parked();

    // Simulate keystrokes inside open command palette (type "b o a r d z", backspace -> "board", Enter)
    cx.dispatch_action(window, TogglePalette);
    cx.run_until_parked();
    cx.simulate_keystrokes(window, "b o a r d z backspace");
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(s.palette_open);
        assert_eq!(s.palette_query, "board");
    });
    cx.dispatch_action(window, PaletteConfirm);
    cx.run_until_parked();

    // Expand Board hides right inspector; Escape (ExitEditor) collapses Board; switching PRD resets expansion
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.toggle_repo_dropdown(cx);
            assert!(shell.state.read(cx).repo_dropdown_open);
            shell.toggle_board_expanded(cx);
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert_eq!(s.left_view, LeftViewMode::Columns);
        assert!(s.board_expanded);
    });
    cx.dispatch_action(window, anvil_desktop::ExitEditor);
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(!s.repo_dropdown_open);
        assert!(s.board_expanded);
    });
    cx.dispatch_action(window, anvil_desktop::ExitEditor);
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(!s.board_expanded);
    });
    cx.dispatch_action(window, ViewStages);
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert_eq!(s.left_view, LeftViewMode::Stages);
        assert!(!s.board_expanded);
    });
    cx.dispatch_action(window, ViewColumns);

    // Switching PRD clears stale active_prd and re-selects visible task
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.select_prd("other-prd".into(), cx);
        });
    });
    cx.read(|app| {
        let state = shell_entity.read(app).state.read(app);
        assert_eq!(state.selected_prd_id, "other-prd");
        assert!(state.active_prd.is_none());
        assert_eq!(state.theme, ThemeId::DraftingTable);
        assert_eq!(state.left_view, LeftViewMode::Columns);
        assert!(state.rail_collapsed);
        assert!(!state.palette_open);
        assert_eq!(state.active_lens, ActiveLens::Workspace);
    });

    bridge.shutdown();
}

#[test]
fn macos_bundle_metadata_and_packager_contract() {
    let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let plist_path = manifest_dir.join("Info.plist");
    let plist = std::fs::read_to_string(&plist_path).expect("read Info.plist");

    let pkg_version = env!("CARGO_PKG_VERSION");
    for required in [
        "<key>CFBundleDisplayName</key>",
        "<string>Anvil Workbench</string>",
        "<key>CFBundleExecutable</key>",
        "<string>anvil-desktop</string>",
        "<key>CFBundleIdentifier</key>",
        "<string>com.anvil.workbench</string>",
        "<key>CFBundleName</key>",
        "<key>CFBundlePackageType</key>",
        "<string>APPL</string>",
        "<key>CFBundleShortVersionString</key>",
        &format!("<string>{pkg_version}</string>"),
        "<key>LSMinimumSystemVersion</key>",
        "<key>LSUIElement</key>",
        "<false/>",
        "<key>NSHighResolutionCapable</key>",
        "<true/>",
        "<key>NSPrincipalClass</key>",
        "<string>NSApplication</string>",
    ] {
        assert!(
            plist.contains(required),
            "Info.plist missing required entry: {required}"
        );
    }

    let script_path = manifest_dir
        .parent()
        .and_then(|p| p.parent())
        .expect("apps/desktop root")
        .join("scripts")
        .join("package_macos_app.sh");
    let script = std::fs::read_to_string(&script_path).expect("read package_macos_app.sh");
    for needle in [
        "Anvil Workbench.app",
        "codesign --force --deep --sign -",
        "codesign --verify --deep --strict",
        "plutil -lint",
        "cargo build --release -p anvil-desktop",
    ] {
        assert!(
            script.contains(needle),
            "package_macos_app.sh missing expected step: {needle}"
        );
    }

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = std::fs::metadata(&script_path)
            .expect("stat package_macos_app.sh")
            .permissions()
            .mode();
        assert_ne!(
            mode & 0o111,
            0,
            "package_macos_app.sh must have executable permission bits"
        );
    }
}
