use anvil_client::sse::parse_sse_frame;
use anvil_client::types::*;
use anvil_client::{
    spawn_frontier_subscriber, AnvilClient, AnvilClientConfig, AnvilClientError, FrontierUpdate,
    SseBackoffConfig, MAX_RESPONSE_BYTES,
};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::TcpListener;

const REPO_ID: &str = "0123456789abcdef01234567";

#[derive(Debug, Clone)]
struct RecordedRequest {
    method: String,
    target: String,
    headers: HashMap<String, String>,
    body: String,
}

enum ServerReply {
    Json(u16, Value),
    Redirect(&'static str),
    OversizedBody(usize),
    Sse(Vec<&'static str>),
    SseStrings(Vec<String>),
}

async fn read_http_request(stream: &mut tokio::net::TcpStream) -> RecordedRequest {
    let mut reader = BufReader::new(stream);
    let mut request_line = String::new();
    reader.read_line(&mut request_line).await.unwrap();
    let mut parts = request_line.split_whitespace();
    let method = parts.next().unwrap_or("").to_string();
    let target = parts.next().unwrap_or("").to_string();

    let mut headers = HashMap::new();
    let mut content_length = 0usize;
    loop {
        let mut line = String::new();
        reader.read_line(&mut line).await.unwrap();
        let trimmed = line.trim_end_matches(['\r', '\n']);
        if trimmed.is_empty() {
            break;
        }
        if let Some((k, v)) = trimmed.split_once(':') {
            let key = k.trim().to_ascii_lowercase();
            let val = v.trim().to_string();
            if key == "content-length" {
                content_length = val.parse::<usize>().unwrap_or(0);
            }
            headers.insert(key, val);
        }
    }

    let mut body_buf = vec![0u8; content_length];
    if content_length > 0 {
        reader.read_exact(&mut body_buf).await.unwrap();
    }
    RecordedRequest {
        method,
        target,
        headers,
        body: String::from_utf8_lossy(&body_buf).into_owned(),
    }
}

async fn spawn_mock_server<F>(handler: F) -> (String, Arc<Mutex<Vec<RecordedRequest>>>)
where
    F: Fn(&RecordedRequest, usize) -> ServerReply + Send + Sync + 'static,
{
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let base_url = format!("http://{addr}");
    let recorded = Arc::new(Mutex::new(Vec::new()));
    let recorded_clone = Arc::clone(&recorded);
    let handler = Arc::new(handler);

    tokio::spawn(async move {
        let mut count = 0usize;
        while let Ok((mut socket, _)) = listener.accept().await {
            let req = read_http_request(&mut socket).await;
            let idx = count;
            count += 1;
            recorded_clone.lock().unwrap().push(req.clone());
            let reply = handler(&req, idx);
            match reply {
                ServerReply::Json(status, value) => {
                    let body = serde_json::to_vec(&value).unwrap();
                    let head = format!(
                        "HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                        body.len()
                    );
                    let _ = socket.write_all(head.as_bytes()).await;
                    let _ = socket.write_all(&body).await;
                }
                ServerReply::Redirect(loc) => {
                    let head = format!(
                        "HTTP/1.1 302 Found\r\nLocation: {loc}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    );
                    let _ = socket.write_all(head.as_bytes()).await;
                }
                ServerReply::OversizedBody(total_bytes) => {
                    let head = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {total_bytes}\r\nConnection: close\r\n\r\n"
                    );
                    let _ = socket.write_all(head.as_bytes()).await;
                }
                ServerReply::Sse(chunks) => {
                    let head = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n";
                    let _ = socket.write_all(head.as_bytes()).await;
                    for chunk in chunks {
                        let _ = socket.write_all(chunk.as_bytes()).await;
                        let _ = socket.flush().await;
                        tokio::time::sleep(Duration::from_millis(10)).await;
                    }
                }
                ServerReply::SseStrings(chunks) => {
                    let head = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n";
                    let _ = socket.write_all(head.as_bytes()).await;
                    for chunk in chunks {
                        let _ = socket.write_all(chunk.as_bytes()).await;
                        let _ = socket.flush().await;
                    }
                }
            }
            let _ = socket.shutdown().await;
        }
    });

    (base_url, recorded)
}

#[test]
fn validates_endpoints_identifiers_and_redacts_debug_secrets() {
    assert!(AnvilClient::new(AnvilClientConfig::local("http://localhost:8780")).is_err());
    assert!(AnvilClient::new(AnvilClientConfig::local("http://example.test:8780")).is_err());
    assert!(AnvilClient::new(AnvilClientConfig::local("http://user@127.0.0.1:8780")).is_err());
    assert!(AnvilClient::new(AnvilClientConfig::local("http://127.0.0.1:8780/sub")).is_err());
    assert!(AnvilClient::new(AnvilClientConfig::local("ftp://127.0.0.1:8780")).is_err());

    let cfg = AnvilClientConfig::local("https://connect.example.test")
        .with_bearer_token("super-secret-token");
    let debug_str = format!("{cfg:?}");
    assert!(!debug_str.contains("super-secret-token"));
    assert!(debug_str.contains("[REDACTED]"));

    let client = AnvilClient::new(cfg).expect("https remote client");
    assert_eq!(client.base_url(), "https://connect.example.test");
    assert_eq!(
        client.events_url(Some(REPO_ID)).unwrap(),
        format!("https://connect.example.test/api/v2/events?repository_id={REPO_ID}")
    );
    assert!(matches!(
        client.events_url(Some("bad..repo")),
        Err(AnvilClientError::InvalidIdentifier { .. })
    ));

    // Tokens containing whitespace or control bytes must fail closed
    assert!(AnvilClient::new(
        AnvilClientConfig::local("http://127.0.0.1:8780").with_bearer_token("tok with space")
    )
    .is_err());
    assert!(AnvilClient::new(
        AnvilClientConfig::local("http://127.0.0.1:8780").with_bearer_token("tok\r\nInject: 1")
    )
    .is_err());
}

#[test]
fn parses_sse_frames_across_edge_cases() {
    assert_eq!(parse_sse_frame(": keepalive").unwrap(), None);
    assert_eq!(parse_sse_frame("").unwrap(), None);
    assert_eq!(
        parse_sse_frame("data").unwrap(),
        Some(("message".to_string(), "".to_string()))
    );
    assert_eq!(
        parse_sse_frame("event: hello\r\ndata: {\"a\":1}").unwrap(),
        Some(("hello".to_string(), "{\"a\":1}".to_string()))
    );
    assert_eq!(
        parse_sse_frame("event: frontier\nevent\ndata: line1\ndata:  line2").unwrap(),
        Some(("message".to_string(), "line1\n line2".to_string()))
    );
}

#[tokio::test]
async fn enforces_csrf_origin_identifiers_redirects_and_all_v2_routes() {
    let (base_url, recorded) = spawn_mock_server(|req, _| {
        match (req.method.as_str(), req.target.as_str()) {
            ("GET", "/api/v2/catalog") => ServerReply::Json(
                200,
                json!({
                    "api_version": "2.0",
                    "machine": { "id": "local", "label": "dev", "kind": "local" },
                    "repositories": [{
                        "id": REPO_ID,
                        "label": "anvil",
                        "project_id": "anvil-ui-v2",
                        "expected_schema_version": 28,
                        "writable": true,
                        "native_writer": true
                    }],
                    "workflow": { "enabled": true, "actor": "operator", "reason": null },
                    "csrf_token": "csrf-tok-999"
                }),
            ),
            ("GET", path) if path.ends_with("/snapshot") => ServerReply::Json(
                200,
                json!({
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
                    "snapshot": { "payload": { "prds": [], "tasks": [] } },
                    "task_revisions": { "default:T008": 1 },
                    "task_editability": { "default:T008": { "editable": true, "reason": null } },
                    "workflow": { "enabled": true }
                }),
            ),
            ("GET", path) if path.ends_with("/tasks/default/T008/inspection") => ServerReply::Json(
                200,
                json!({
                    "api_version": "2.0",
                    "repository_id": REPO_ID,
                    "prd_id": "default",
                    "task_id": "T008",
                    "stored_task_id": "T008",
                    "revision": 1,
                    "editable": true,
                    "editability_reason": null,
                    "task": { "id": "T008", "title": "Init" },
                    "actions": [],
                    "execution": { "run": true },
                    "evidence": null,
                    "attempt_view": {},
                    "evidence_preflight": {},
                    "reviews": [],
                    "git_diff": { "available": false }
                }),
            ),
            ("GET", path) if path.ends_with("/prds/default") => ServerReply::Json(
                200,
                json!({
                    "api_version": "2.0",
                    "repository_id": REPO_ID,
                    "prd_id": "default",
                    "title": "Main PRD",
                    "status": "draft",
                    "revision": 1,
                    "is_default": true,
                    "content_available": true,
                    "source_digest": null,
                    "content_digest": null,
                    "source_size_bytes": 12,
                    "markdown": "# Main PRD",
                    "decisions": [],
                    "counts_by_kind": {}
                }),
            ),
            ("POST", path) if path.ends_with("/bundles/B%3A001/claim/preview") => ServerReply::Json(
                200,
                json!({
                    "preview_id": "p".repeat(43),
                    "title": "Claim bundle",
                    "details": ["Claim B:001"]
                }),
            ),
            ("POST", path) if path.ends_with("/bundles/B%3A001/claim/confirm") => ServerReply::Json(
                200,
                json!({
                    "ok": true,
                    "bundle_id": "B:001"
                }),
            ),
            ("POST", path) if path.ends_with("/execution/preview") => ServerReply::Json(
                200,
                json!({
                    "preview_id": "p".repeat(43),
                    "inspection_id": "i".repeat(43),
                    "operation": "run",
                    "title": "Run task T008",
                    "details": ["Run T008"]
                }),
            ),
            ("POST", path) if path.ends_with("/execution/confirm") => ServerReply::Json(
                202,
                json!({
                    "inspection_id": "i".repeat(43),
                    "operation": "run",
                    "state": "dispatched",
                    "continuation": { "reason": "Running" }
                }),
            ),
            ("POST", path) if path.ends_with("/tasks/default/T008/revise") => ServerReply::Json(
                200,
                json!({
                    "api_version": "2.0",
                    "repository_id": REPO_ID,
                    "prd_id": "default",
                    "task_id": "T008",
                    "stored_task_id": "T008",
                    "revision": 2,
                    "editable": true,
                    "task": { "id": "T008", "title": "Updated" },
                    "actions": [],
                    "execution": {},
                    "evidence": null,
                    "attempt_view": {},
                    "evidence_preflight": {},
                    "reviews": [],
                    "git_diff": { "available": false }
                }),
            ),
            ("GET", "/api/v2/settings") => ServerReply::Json(
                200,
                json!({
                    "api_version": "2.0",
                    "exists": true,
                    "writable": true,
                    "llm_provider": "agent-sdk",
                    "llm_allow_api": false,
                    "llm_model": null,
                    "llm_tier": null,
                    "llm_reasoning_effort": "medium",
                    "auto_expand": true,
                    "auto_expand_threshold": 4,
                    "score_ceiling": null,
                    "default_actor": "fakoli",
                    "bedrock_region": null,
                    "bedrock_profile": null,
                    "custom_base_url": null,
                    "custom_api_key_env": null,
                    "config_digest": "e".repeat(64)
                }),
            ),
            ("GET", "/api/v2/host") => ServerReply::Json(
                200,
                json!({
                    "api_version": "2.0",
                    "observed_at": "2026-12-07T16:00:00Z",
                    "machine": { "id": "local-dev", "label": "Local Node", "kind": "local" },
                    "host_label": "Primary Node",
                    "anvil_version": "0.1.0",
                    "schema_version": 28,
                    "enrolled_repositories": 2,
                    "write_policy": {
                        "allow_writes": true,
                        "actor": "e2e-operator",
                        "mode": "read_write",
                        "writable_repositories": 2,
                        "read_only_repositories": 0,
                        "allowed_origins_count": 1
                    },
                    "logs": [{
                        "timestamp": "2026-12-07T16:00:00Z",
                        "source": "controller",
                        "level": "info",
                        "action": "server.started",
                        "repository_id": REPO_ID,
                        "repository_label": "Alpha App",
                        "actor": "e2e-operator",
                        "target": "default",
                        "message": "Listening on 127.0.0.1"
                    }],
                    "logs_truncated": false
                }),
            ),
            ("GET", "/api/v2/harnesses") => ServerReply::Json(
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
                        "status_detail": "claude CLI available",
                        "supports_reasoning_effort": true,
                        "supports_tiers": true
                    }]
                }),
            ),
            ("POST", "/api/v2/settings/preview") => ServerReply::Json(
                200,
                json!({
                    "api_version": "2.0",
                    "preview_id": "s".repeat(43),
                    "expires_at": "2026-12-07T23:00:00Z",
                    "actor": "fakoli",
                    "requires_confirmation": true,
                    "summary": "Update 1 global setting(s): llm_provider",
                    "diff_keys": ["llm_provider"],
                    "expected_config_digest": "e".repeat(64)
                }),
            ),
            ("POST", "/api/v2/settings/confirm") => ServerReply::Json(
                200,
                json!({
                    "api_version": "2.0",
                    "updated_keys": ["llm_provider"],
                    "settings": {
                        "api_version": "2.0",
                        "exists": true,
                        "writable": true,
                        "llm_provider": "agy",
                        "llm_allow_api": false,
                        "llm_model": null,
                        "llm_tier": null,
                        "llm_reasoning_effort": "medium",
                        "auto_expand": true,
                        "auto_expand_threshold": 4,
                        "score_ceiling": null,
                        "default_actor": "fakoli",
                        "bedrock_region": null,
                        "bedrock_profile": null,
                        "custom_base_url": null,
                        "custom_api_key_env": null,
                        "config_digest": "f".repeat(64)
                    }
                }),
            ),
            ("GET", "/api/v2/inbox") => ServerReply::Json(
                200,
                json!({
                    "api_version": "2.0",
                    "observed_at": "2026-12-07T15:00:00Z",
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
            ("POST", path) if path.ends_with("/prds/default/revise") => ServerReply::Json(
                200,
                json!({
                    "api_version": "2.0",
                    "repository_id": REPO_ID,
                    "prd_id": "default",
                    "title": "Main PRD Revised",
                    "status": "draft",
                    "revision": 2,
                    "is_default": true,
                    "content_available": true,
                    "source_digest": null,
                    "content_digest": null,
                    "source_size_bytes": 18,
                    "markdown": "# Main PRD Revised",
                    "decisions": [],
                    "counts_by_kind": {}
                }),
            ),
            ("POST", path) if path.ends_with("/tasks/default/T008/preview") => ServerReply::Json(
                200,
                json!({
                    "preview_id": "p".repeat(43),
                    "title": "Claim T008",
                    "details": ["Claims T008"]
                }),
            ),
            ("POST", path) if path.ends_with("/tasks/default/T008/confirm") => ServerReply::Json(
                200,
                json!({
                    "ok": true,
                    "action": "claim",
                    "claim_id": "C99999"
                }),
            ),
            ("POST", path) if path.ends_with("/tasks/default/T009/confirm") => ServerReply::Json(
                409,
                json!({
                    "ok": false,
                    "error": {
                        "code": "outcome_unknown",
                        "message": "Refresh canonical state before retry."
                    }
                }),
            ),
            ("POST", path) if path.ends_with("/prds/default/actions/preview") => ServerReply::Json(
                200,
                json!({
                    "preview_id": "q".repeat(43),
                    "title": "Approve PRD",
                    "details": ["Marks PRD approved"]
                }),
            ),
            ("POST", path) if path.ends_with("/prds/default/actions/confirm") => ServerReply::Json(
                200,
                json!({
                    "api_version": "2.0",
                    "repository_id": REPO_ID,
                    "prd_id": "default",
                    "title": "Main PRD Revised",
                    "status": "approved",
                    "revision": 3,
                    "is_default": true,
                    "content_available": true,
                    "source_digest": null,
                    "content_digest": null,
                    "source_size_bytes": 18,
                    "markdown": "# Main PRD Revised",
                    "decisions": [],
                    "counts_by_kind": {}
                }),
            ),
            ("POST", path) if path.ends_with("/execution/metadata/preview") => ServerReply::Json(
                200,
                json!({
                    "preview_id": "m".repeat(43),
                    "inspection_id": "i".repeat(43),
                    "operation": "metadata",
                    "title": "Inspect metadata",
                    "details": ["Refresh models"]
                }),
            ),
            ("POST", path) if path.ends_with("/execution/metadata/confirm") => ServerReply::Json(
                200,
                json!({
                    "inspection_id": "i".repeat(43),
                    "operation": "metadata",
                    "state": "capabilities_ready",
                    "continuation": { "reason": "Ready" }
                }),
            ),
            ("GET", path) if path.contains("/bundles") => ServerReply::Json(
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
            ("GET", path) if path.starts_with(&format!("/api/v2/repositories/{REPO_ID}/conflicts")) => ServerReply::Json(
                200,
                json!({
                    "api_version": "2.0",
                    "repository_id": REPO_ID,
                    "project_id": "anvil-ui-v2",
                    "prd_id": "default",
                    "conflict_groups": [{
                        "id": "CG-T008-T009",
                        "name": "Shared lib.rs",
                        "task_ids": ["T008", "T009"],
                        "reason": "Both touch lib.rs",
                        "active_task_ids": ["T008"]
                    }],
                    "count": 1,
                    "active_claims": [{
                        "claim_id": "C11111111",
                        "task_id": "T008",
                        "prd_id": "default",
                        "local_task_id": "T008",
                        "claimed_by": "codex",
                        "session_id": "sess-1",
                        "branch": "agent/t008",
                        "created_at": "2026-12-07T15:00:00Z",
                        "lease_expires_at": "2026-12-07T19:00:00Z",
                        "last_heartbeat_at": "2026-12-07T15:10:00Z",
                        "renewal_count": 2,
                        "last_renewed_at": "2026-12-07T15:10:00Z",
                        "latest_progress_phase": "verifying"
                    }]
                }),
            ),
            ("GET", path) if path.ends_with("/tasks/default/T008/merge-check") => ServerReply::Json(
                200,
                json!({
                    "api_version": "2.0",
                    "repository_id": REPO_ID,
                    "prd_id": "default",
                    "task_id": "T008",
                    "stored_task_id": "T008",
                    "available": true,
                    "ok": true,
                    "branch": "agent/t008",
                    "base_ref": "main",
                    "remote_checked": false,
                    "behind_count": 0,
                    "has_conflicts": false,
                    "conflict_probe": "clean",
                    "siblings": {
                        "probed": 1,
                        "truncated": false,
                        "conflicts": [],
                        "skipped": [],
                        "shared_surfaces": [],
                        "surface_skipped": []
                    }
                }),
            ),
            ("POST", path) if path.ends_with("/tasks/default/T008/claim/renew/preview") => ServerReply::Json(
                200,
                json!({
                    "preview_id": "r".repeat(43),
                    "title": "Renew claim C11111111",
                    "details": ["Extend lease by 240m"]
                }),
            ),
            ("POST", path) if path.ends_with("/tasks/default/T008/claim/renew/confirm") => ServerReply::Json(
                200,
                json!({
                    "ok": true,
                    "claim_id": "C11111111",
                    "renewed": true,
                    "progress_source": "event",
                    "lease_expires_at": "2026-12-07T23:00:00Z",
                    "last_heartbeat_at": "2026-12-07T15:20:00Z",
                    "renewal_count": 3,
                    "last_renewed_at": "2026-12-07T15:20:00Z"
                }),
            ),
            ("GET", path) if path.ends_with("/score/jobs") => ServerReply::Json(
                200,
                json!({
                    "api_version": "2.0",
                    "repository_id": REPO_ID,
                    "jobs": [{
                        "api_version": "2.0",
                        "job_id": "0123456789abcdef0123456789abcdef",
                        "repository_id": REPO_ID,
                        "state": "succeeded",
                        "prd_id": "default",
                        "all_prds": false,
                        "rescore": false,
                        "use_llm": false,
                        "queued_at": "2026-12-07T15:20:00Z",
                        "started_at": "2026-12-07T15:20:01Z",
                        "finished_at": "2026-12-07T15:20:02Z",
                        "scored_count": 2,
                        "scored_task_ids": ["T008", "T009"],
                        "provider_used": "deterministic",
                        "expansion_queue": [{
                            "task_id": "T009",
                            "title": "Large epic",
                            "complexity": 9,
                            "suggested_subtasks": 4,
                            "depth": 0
                        }]
                    }]
                }),
            ),
            ("GET", path) if path.ends_with("/score/jobs/0123456789abcdef0123456789abcdef") => ServerReply::Json(
                200,
                json!({
                    "api_version": "2.0",
                    "job_id": "0123456789abcdef0123456789abcdef",
                    "repository_id": REPO_ID,
                    "state": "succeeded",
                    "prd_id": "default",
                    "all_prds": false,
                    "rescore": true,
                    "use_llm": true,
                    "provider": "codex",
                    "model": "gpt-5.4",
                    "reasoning_effort": "high",
                    "queued_at": "2026-12-07T15:20:00Z",
                    "started_at": "2026-12-07T15:20:01Z",
                    "finished_at": "2026-12-07T15:20:02Z",
                    "scored_count": 1,
                    "scored_task_ids": ["T008"],
                    "provider_used": "codex",
                    "expansion_queue": []
                }),
            ),
            ("POST", path) if path.ends_with("/score/preview") => ServerReply::Json(
                200,
                json!({
                    "preview_id": "s".repeat(43),
                    "title": "Score tasks in default",
                    "details": ["Scope: default"]
                }),
            ),
            ("POST", path) if path.ends_with("/score/confirm") => ServerReply::Json(
                202,
                json!({
                    "api_version": "2.0",
                    "job_id": "0123456789abcdef0123456789abcdef",
                    "repository_id": REPO_ID,
                    "state": "queued",
                    "prd_id": "default",
                    "all_prds": false,
                    "rescore": true,
                    "use_llm": true,
                    "provider": "codex",
                    "queued_at": "2026-12-07T15:20:00Z",
                    "scored_count": 0,
                    "scored_task_ids": [],
                    "expansion_queue": []
                }),
            ),
            ("POST", path) if path.ends_with("/plan/preview") => ServerReply::Json(
                200,
                json!({
                    "preview_id": "p".repeat(43),
                    "title": "Plan PRD default",
                    "details": ["Generate tasks"]
                }),
            ),
            ("POST", path) if path.ends_with("/plan/confirm") => ServerReply::Json(
                200,
                json!({
                    "ok": true,
                    "prd_id": "default",
                    "features": 2,
                    "tasks": 4,
                    "promoted_to_drafted": ["T010"],
                    "conflict_groups": 1,
                    "pruned_task_ids": [],
                    "pruned_feature_ids": [],
                    "warnings": [],
                    "warning_count": 0,
                    "llm_generated": 0
                }),
            ),
            ("POST", path) if path.ends_with("/review-tasks/preview") => ServerReply::Json(
                200,
                json!({
                    "preview_id": "v".repeat(43),
                    "title": "Promote drafted tasks to ready",
                    "details": ["Promote T010"]
                }),
            ),
            ("POST", path) if path.ends_with("/review-tasks/confirm") => ServerReply::Json(
                200,
                json!({
                    "ok": true,
                    "prd_id": "default",
                    "all_prds": false,
                    "promoted_to_reviewed": ["T010"],
                    "promoted_to_ready": ["T010"],
                    "blocked": [],
                    "prd_status_hint": "approved"
                }),
            ),
            ("POST", path) if path.ends_with("/prds/create/preview") => ServerReply::Json(
                200,
                json!({
                    "preview_id": "c".repeat(43),
                    "title": "Create PRD auth-v2",
                    "details": ["PRD id: auth-v2"]
                }),
            ),
            ("POST", path) if path.ends_with("/prds/create/confirm") => ServerReply::Json(
                200,
                json!({
                    "api_version": "2.0",
                    "repository_id": REPO_ID,
                    "prd_id": "auth-v2",
                    "title": "Auth V2",
                    "status": "draft",
                    "revision": 1,
                    "is_default": false,
                    "content_available": true,
                    "source_digest": "d".repeat(64),
                    "content_digest": "e".repeat(64),
                    "source_size_bytes": 10,
                    "markdown": "# Auth V2\n",
                    "decisions": [],
                    "counts_by_kind": {},
                    "parse_warnings": []
                }),
            ),
            ("POST", path) if path.ends_with("/bundles/create/preview") => ServerReply::Json(
                200,
                json!({
                    "preview_id": "b".repeat(43),
                    "title": "Create bundle B:002",
                    "details": ["Tasks: T008"]
                }),
            ),
            ("POST", path) if path.ends_with("/bundles/create/confirm") => ServerReply::Json(
                200,
                json!({
                    "ok": true,
                    "bundle": { "id": "B:002", "status": "planned" },
                    "execution_plan": { "id": "B:002", "task_ids": ["T008"] }
                }),
            ),
            ("POST", path) if path.ends_with("/bundles/B%3A002/checkpoint/preview") => ServerReply::Json(
                200,
                json!({
                    "preview_id": "k".repeat(43),
                    "title": "Checkpoint bundle B:002",
                    "details": ["Record delivery checkpoint"]
                }),
            ),
            ("POST", path) if path.ends_with("/bundles/B%3A002/checkpoint/confirm") => ServerReply::Json(
                200,
                json!({
                    "ok": true,
                    "bundle_id": "B:002",
                    "commit_sha": "deadbeef1234",
                    "pr_url": "https://example.test/pr/42",
                    "recorded_at": "2026-12-07T15:30:00Z",
                    "recorded_by": "codex",
                    "status": "checkpointed"
                }),
            ),
            _ => ServerReply::Json(
                404,
                json!({ "ok": false, "error": { "code": "not_found", "message": "Missing" } }),
            ),
        }
    })
    .await;

    let client = AnvilClient::new(
        AnvilClientConfig::local(&base_url).with_bearer_token("bearer-xyz"),
    )
    .unwrap();

    // POST before get_catalog must fail closed cleanly with CsrfMissing
    let no_csrf = client
        .revise_task(
            REPO_ID,
            "default",
            "T008",
            &TaskReviseRequestV2 {
                expected_revision: 1,
                expected_status: "ready".into(),
                expected_updated_at: "2026-12-07T15:00:00Z".into(),
                title: Some("Updated".into()),
                description: None,
                priority: None,
                acceptance_criteria: None,
                verification_commands: None,
                likely_files: None,
                note: None,
            },
        )
        .await;
    assert!(matches!(no_csrf, Err(AnvilClientError::CsrfMissing)));

    // Traversal / invalid identifier checks happen client-side before I/O
    assert!(matches!(
        client.get_repository_snapshot("bad-repo").await,
        Err(AnvilClientError::InvalidIdentifier { .. })
    ));
    assert!(matches!(
        client.get_prd_document(REPO_ID, "a..b").await,
        Err(AnvilClientError::InvalidIdentifier { .. })
    ));

    // Fetch catalog -> captures csrf_token
    let cat = client.get_catalog().await.unwrap();
    assert_eq!(cat.repositories[0].id, REPO_ID);
    assert_eq!(client.csrf_token().as_deref(), Some("csrf-tok-999"));

    // Bundles query builds clean encoded URL + snapshot/inspection/prd + bundle claim/execution
    let snap = client.get_repository_snapshot(REPO_ID).await.unwrap();
    assert_eq!(snap.task_revisions.get("default:T008"), Some(&1));
    let insp = client.get_task_inspection(REPO_ID, "default", "T008").await.unwrap();
    assert!(insp.editable);
    let prd = client.get_prd_document(REPO_ID, "default").await.unwrap();
    assert_eq!(prd.title, "Main PRD");

    let bundle_prev = client
        .preview_bundle_claim(REPO_ID, "B:001", &BundleClaimPreviewRequestV2::default())
        .await
        .unwrap();
    let bundle_out = client
        .confirm_bundle_claim(
            REPO_ID,
            "B:001",
            &BundleClaimConfirmRequestV2 {
                preview_id: bundle_prev.preview_id,
                confirmed: true,
            },
        )
        .await
        .unwrap();
    assert_eq!(bundle_out.bundle_id, "B:001");

    let exec_prev = client
        .preview_execution(
            REPO_ID,
            &ExecutionPreviewRequest {
                operation: ExecutionPreviewOperation::Run,
                prd_id: "default".into(),
                task_id: "T008".into(),
                task_version: "a".repeat(64),
                prior_inspection_id: None,
                options: None,
                wall_seconds: Some(300),
            },
        )
        .await
        .unwrap();
    let exec_out = client
        .confirm_execution(
            REPO_ID,
            &ExecutionConfirmation {
                preview_id: exec_prev.preview_id,
                confirmed: true,
            },
        )
        .await
        .unwrap();
    assert_eq!(exec_out.state, ExecutionRunState::Dispatched);

    let bundles = client.list_bundles(REPO_ID, Some("default"), Some("B001")).await.unwrap();
    assert!(!bundles.truncated);

    // Conflicts, merge-check, and claim/renew Preview -> Confirm
    let conflicts = client.get_conflicts(REPO_ID, Some("default")).await.unwrap();
    assert_eq!(conflicts.count, 1);
    assert_eq!(conflicts.active_claims.len(), 1);
    assert_eq!(conflicts.active_claims[0].renewal_count, 2);

    let mc = client.get_merge_check(REPO_ID, "default", "T008").await.unwrap();
    assert!(mc.ok);
    assert_eq!(mc.branch.as_deref(), Some("agent/t008"));

    let renew_prev = client
        .preview_claim_renew(
            REPO_ID,
            "default",
            "T008",
            &ClaimRenewPreviewRequestV2 {
                claim_id: Some("C11111111".into()),
                lease_minutes: Some(240.0),
            },
        )
        .await
        .unwrap();
    let renew_out = client
        .confirm_claim_renew(
            REPO_ID,
            "default",
            "T008",
            &ClaimRenewConfirmRequestV2 {
                preview_id: renew_prev.preview_id,
                confirmed: true,
            },
        )
        .await
        .unwrap();
    assert!(renew_out.renewed);
    assert_eq!(renew_out.renewal_count, 3);
    assert!(matches!(
        client.get_merge_check(REPO_ID, "default", "bad..task").await,
        Err(AnvilClientError::InvalidIdentifier { .. })
    ));

    // Score, Plan, ReviewTasks, PRD Create, Bundle Create & Bundle Checkpoint
    let score_jobs = client.get_score_jobs(REPO_ID).await.unwrap();
    assert_eq!(score_jobs.jobs.len(), 1);
    assert_eq!(score_jobs.jobs[0].expansion_queue[0].task_id, "T009");
    let score_job = client
        .get_score_job(REPO_ID, "0123456789abcdef0123456789abcdef")
        .await
        .unwrap();
    assert_eq!(score_job.state, ScoreJobStateV2::Succeeded);
    let score_prev = client
        .preview_score(
            REPO_ID,
            &ScorePreviewRequestV2 {
                prd_id: Some("default".into()),
                rescore: true,
                use_llm: true,
                provider: Some(LlmProviderNameV2::Codex),
                ..Default::default()
            },
        )
        .await
        .unwrap();
    let score_out = client
        .confirm_score(
            REPO_ID,
            &ScoreConfirmRequestV2 {
                preview_id: score_prev.preview_id,
                confirmed: true,
            },
        )
        .await
        .unwrap();
    assert_eq!(score_out.state, ScoreJobStateV2::Queued);

    let plan_prev = client
        .preview_plan(
            REPO_ID,
            &PlanPreviewRequestV2 {
                prd_id: Some("default".into()),
                ..Default::default()
            },
        )
        .await
        .unwrap();
    let plan_out = client
        .confirm_plan(
            REPO_ID,
            &PlanConfirmRequestV2 {
                preview_id: plan_prev.preview_id,
                confirmed: true,
            },
        )
        .await
        .unwrap();
    assert_eq!(plan_out.tasks, 4);

    let rt_prev = client
        .preview_review_tasks(
            REPO_ID,
            &ReviewTasksPreviewRequestV2 {
                prd_id: Some("default".into()),
                ..Default::default()
            },
        )
        .await
        .unwrap();
    let rt_out = client
        .confirm_review_tasks(
            REPO_ID,
            &ReviewTasksConfirmRequestV2 {
                preview_id: rt_prev.preview_id,
                confirmed: true,
            },
        )
        .await
        .unwrap();
    assert_eq!(rt_out.promoted_to_ready, vec!["T010"]);

    let prd_create_bad = client
        .preview_prd_create(
            REPO_ID,
            &PrdCreatePreviewRequestV2 {
                prd_id: "create".into(),
                title: None,
                summary: None,
                markdown: None,
            },
        )
        .await;
    assert!(matches!(
        prd_create_bad,
        Err(AnvilClientError::InvalidIdentifier { .. })
    ));

    let prd_create_prev = client
        .preview_prd_create(
            REPO_ID,
            &PrdCreatePreviewRequestV2 {
                prd_id: "auth-v2".into(),
                title: Some("Auth V2".into()),
                summary: None,
                markdown: None,
            },
        )
        .await
        .unwrap();
    let prd_created = client
        .confirm_prd_create(
            REPO_ID,
            &PrdCreateConfirmRequestV2 {
                preview_id: prd_create_prev.preview_id,
                confirmed: true,
            },
        )
        .await
        .unwrap();
    assert_eq!(prd_created.prd_id, "auth-v2");

    let bundle_create_prev = client
        .preview_bundle_create(
            REPO_ID,
            &BundleCreatePreviewRequestV2 {
                bundle_id: "B:002".into(),
                prd_id: "default".into(),
                task_ids: vec!["T008".into()],
                coordinator: Some("codex".into()),
                max_tasks: 12,
                max_serial_stages: 6,
                max_reviews: 3,
                max_rereviews: 1,
                required_angles: vec![],
            },
        )
        .await
        .unwrap();
    let bundle_created = client
        .confirm_bundle_create(
            REPO_ID,
            &BundleCreateConfirmRequestV2 {
                preview_id: bundle_create_prev.preview_id,
                confirmed: true,
            },
        )
        .await
        .unwrap();
    assert_eq!(bundle_created.bundle.get("id").and_then(|v| v.as_str()), Some("B:002"));

    let ckpt_prev = client
        .preview_bundle_checkpoint(
            REPO_ID,
            "B:002",
            &BundleCheckpointPreviewRequestV2 {
                bundle_id: Some("B:002".into()),
                commit_sha: Some("deadbeef1234".into()),
                pr_url: Some("https://example.test/pr/42".into()),
            },
        )
        .await
        .unwrap();
    let ckpt_out = client
        .confirm_bundle_checkpoint(
            REPO_ID,
            "B:002",
            &BundleCheckpointConfirmRequestV2 {
                preview_id: ckpt_prev.preview_id,
                confirmed: true,
            },
        )
        .await
        .unwrap();
    assert_eq!(ckpt_out.status, "checkpointed");

    // POST sends Origin, X-Anvil-CSRF, and Bearer token
    let revised = client
        .revise_task(
            REPO_ID,
            "default",
            "T008",
            &TaskReviseRequestV2 {
                expected_revision: 1,
                expected_status: "ready".into(),
                expected_updated_at: "2026-12-07T15:00:00Z".into(),
                title: Some("Updated".into()),
                description: None,
                priority: None,
                acceptance_criteria: None,
                verification_commands: None,
                likely_files: None,
                note: None,
            },
        )
        .await
        .unwrap();
    assert_eq!(revised.revision, 2);

    let inbox = client.get_inbox().await.unwrap();
    assert_eq!(inbox.summary.repositories_ok, 1);

    let host_diag = client.get_host_diagnostics().await.unwrap();
    assert_eq!(host_diag.host_label, "Primary Node");
    assert_eq!(host_diag.schema_version, 28);
    assert_eq!(host_diag.enrolled_repositories, 2);
    assert_eq!(host_diag.logs.len(), 1);
    assert_eq!(host_diag.logs[0].source, HostLogSourceV2::Controller);

    let settings = client.get_settings().await.unwrap();
    assert_eq!(settings.llm_provider, Some(LlmProviderNameV2::AgentSdk));
    let harnesses = client.get_harnesses().await.unwrap();
    assert_eq!(harnesses.harnesses[0].id, HarnessIdV2::AgentSdk);
    let sp = client
        .preview_settings_update(&SettingsUpdatePreviewRequestV2 {
            llm_provider: Some(LlmProviderNameV2::Agy),
            ..Default::default()
        })
        .await
        .unwrap();
    let so = client
        .confirm_settings_update(&SettingsConfirmRequestV2 {
            preview_id: sp.preview_id,
            confirmed: true,
        })
        .await
        .unwrap();
    assert_eq!(so.settings.llm_provider, Some(LlmProviderNameV2::Agy));

    // 409 outcome_unknown is surfaced explicitly on task T009, while 200 OK succeeds on T008
    let task_prev = client
        .preview_task_action(
            REPO_ID,
            "default",
            "T008",
            &TaskActionPreviewRequestV2 {
                action: TaskActionKind::Claim,
                task_version: "v".repeat(64),
                snapshot_digest: None,
            },
        )
        .await
        .unwrap();
    let task_out = client
        .confirm_task_action(
            REPO_ID,
            "default",
            "T008",
            &ActionConfirmation {
                preview_id: task_prev.preview_id,
                confirmed: true,
                reason: None,
                resolution: None,
                duplicate_of: None,
            },
        )
        .await
        .unwrap();
    assert!(matches!(
        task_out,
        ConfirmTaskActionOutcomeV2::Lock(TaskLockOutcomeV2 {
            action: TaskLockActionKind::Claim,
            ..
        })
    ));

    let err = client
        .confirm_task_action(
            REPO_ID,
            "default",
            "T009",
            &ActionConfirmation {
                preview_id: "p".repeat(43),
                confirmed: true,
                reason: None,
                resolution: None,
                duplicate_of: None,
            },
        )
        .await
        .unwrap_err();
    assert!(err.is_outcome_unknown());
    assert!(err.is_conflict());

    // Remaining routes: revise_prd, prd action preview/confirm, execution metadata preview/confirm
    let prd_revised = client
        .revise_prd(
            REPO_ID,
            "default",
            &PrdReviseRequestV2 {
                expected_revision: 1,
                expected_source_digest: None,
                markdown: "# Main PRD Revised".into(),
            },
        )
        .await
        .unwrap();
    assert_eq!(prd_revised.revision, 2);

    let prd_prev = client
        .preview_prd_action(
            REPO_ID,
            "default",
            &PrdActionPreviewRequestV2 {
                action: PrdActionKind::Approve,
                expected_revision: 2,
                expected_status: Some(PrdStatusFilter::Reviewed),
                decision_id: None,
                resolution: None,
                notes: None,
            },
        )
        .await
        .unwrap();
    let prd_conf = client
        .confirm_prd_action(
            REPO_ID,
            "default",
            &PrdActionConfirmRequestV2 {
                preview_id: prd_prev.preview_id,
                confirmed: true,
                notes: None,
                resolution: None,
            },
        )
        .await
        .unwrap();
    assert_eq!(prd_conf.status, "approved");

    let meta_prev = client
        .preview_execution_metadata(
            REPO_ID,
            &MetadataPreviewRequest {
                provider: Some("codex".into()),
                model: None,
            },
        )
        .await
        .unwrap();
    let meta_conf = client
        .confirm_execution_metadata(
            REPO_ID,
            &ExecutionConfirmation {
                preview_id: meta_prev.preview_id,
                confirmed: true,
            },
        )
        .await
        .unwrap();
    assert_eq!(meta_conf.state, ExecutionRunState::CapabilitiesReady);

    let reqs = recorded.lock().unwrap();
    let revise_req = reqs
        .iter()
        .find(|r| r.target.ends_with("/tasks/default/T008/revise"))
        .unwrap();
    assert_eq!(
        revise_req.headers.get("x-anvil-csrf").map(String::as_str),
        Some("csrf-tok-999")
    );
    assert_eq!(
        revise_req.headers.get("origin").map(String::as_str),
        Some(base_url.as_str())
    );
    assert_eq!(
        revise_req.headers.get("authorization").map(String::as_str),
        Some("Bearer bearer-xyz")
    );
    assert!(revise_req.body.contains("\"title\":\"Updated\""));
    assert!(!revise_req.body.contains("\"description\""));
}

#[tokio::test]
async fn rejects_redirects_and_oversized_responses() {
    let (base_url, _) = spawn_mock_server(|req, _| match req.target.as_str() {
        "/api/v2/inbox" => ServerReply::Redirect("https://evil.example.test/"),
        "/api/v2/catalog" => ServerReply::OversizedBody(MAX_RESPONSE_BYTES + 1),
        _ => ServerReply::Json(404, json!({})),
    })
    .await;

    let client = AnvilClient::new(AnvilClientConfig::local(&base_url)).unwrap();
    let redirect_err = client.get_inbox().await.unwrap_err();
    assert!(matches!(redirect_err, AnvilClientError::InvalidResponse(_)));

    let large_err = client.get_catalog().await.unwrap_err();
    assert!(matches!(
        large_err,
        AnvilClientError::ResponseTooLarge {
            limit
        } if limit == MAX_RESPONSE_BYTES
    ));
}

#[tokio::test]
async fn sse_frontier_subscriber_parses_events_and_reconnects_after_drop() {
    let (base_url, _) = spawn_mock_server(|req, idx| {
        if req.target == "/api/v2/events" {
            match idx {
                0 => ServerReply::Json(503, json!({ "ok": false, "error": { "code": "busy", "message": "wait" } })),
                1 => ServerReply::Sse(vec![
                    ": keep-alive\n\n",
                    "event: hello\r\ndata: {\"api_version\":\"2.0\",\"observed_at\":\"2026-12-07T14:59:00Z\",\"repositories\":[]}\r\n\r\n",
                    "event: frontier\r\ndata: {\"api_version\":\"2.0\",\r\ndata: \"observed_at\":\"2026-12-07T15:00:00Z\",\r\ndata: \"repositories\":[]}\r\n\n",
                ]),
                _ => ServerReply::SseStrings(vec![
                    "event: frontier\ndata: {\"observed_at\":\"2026-12-07T15:01:00Z\",\"repositories\":[]}\n\r\n".to_string(),
                    format!(
                        "event: score_job\ndata: {{\"api_version\":\"2.0\",\"job_id\":\"0123456789abcdef0123456789abcdef\",\"repository_id\":\"{REPO_ID}\",\"state\":\"succeeded\",\"prd_id\":\"default\",\"all_prds\":false,\"rescore\":false,\"use_llm\":false,\"queued_at\":\"2026-12-07T15:20:00Z\",\"scored_count\":1,\"scored_task_ids\":[\"T008\"],\"expansion_queue\":[]}}\n\n"
                    ),
                ]),
            }
        } else {
            ServerReply::Json(404, json!({}))
        }
    })
    .await;

    let client = AnvilClient::new(AnvilClientConfig::local(&base_url)).unwrap();
    let mut sub = spawn_frontier_subscriber(
        client,
        None,
        SseBackoffConfig {
            initial_delay: Duration::from_millis(15),
            max_delay: Duration::from_millis(50),
        },
    )
    .unwrap();

    // Non-2xx triggers reconnect attempt 1, then success emits Connected + Hello + Event
    assert!(matches!(
        sub.receiver.recv().await,
        Some(FrontierUpdate::Reconnecting { attempt: 1, .. })
    ));
    assert_eq!(sub.receiver.recv().await, Some(FrontierUpdate::Connected));
    match sub.receiver.recv().await {
        Some(FrontierUpdate::Hello(evt)) => {
            assert_eq!(evt.observed_at, "2026-12-07T14:59:00Z");
        }
        other => panic!("unexpected SSE hello message: {other:?}"),
    }
    match sub.receiver.recv().await {
        Some(FrontierUpdate::Event(evt)) => {
            assert_eq!(evt.observed_at, "2026-12-07T15:00:00Z");
        }
        other => panic!("unexpected SSE message: {other:?}"),
    }
    // After a successful Connected state, reconnect attempt resets back to 1
    assert!(matches!(
        sub.receiver.recv().await,
        Some(FrontierUpdate::Reconnecting { attempt: 1, .. })
    ));
    assert_eq!(sub.receiver.recv().await, Some(FrontierUpdate::Connected));
    match sub.receiver.recv().await {
        Some(FrontierUpdate::Event(evt)) => {
            assert_eq!(evt.observed_at, "2026-12-07T15:01:00Z");
        }
        other => panic!("unexpected second SSE event: {other:?}"),
    }
    match sub.receiver.recv().await {
        Some(FrontierUpdate::ScoreJob(job)) => {
            assert_eq!(job.state, ScoreJobStateV2::Succeeded);
            assert_eq!(job.scored_task_ids, vec!["T008"]);
        }
        other => panic!("unexpected SSE score_job event: {other:?}"),
    }

    sub.shutdown().await;
}

#[tokio::test]
async fn sse_enforces_buffer_limit_and_shuts_down_without_deadlock_when_full() {
    let huge_chunk = format!("data: {}\n\n", "x".repeat(1024 * 1024 + 64));
    let (base_url, _) = spawn_mock_server(move |req, idx| {
        if req.target == "/api/v2/events" {
            if idx == 0 {
                ServerReply::SseStrings(vec![huge_chunk.clone()])
            } else {
                let many = (0..70)
                    .map(|i| {
                        format!(
                            "event: frontier\ndata: {{\"observed_at\":\"2026-12-07T15:02:{i:02}Z\",\"repositories\":[]}}\n\n"
                        )
                    })
                    .collect();
                ServerReply::SseStrings(many)
            }
        } else {
            ServerReply::Json(404, json!({}))
        }
    })
    .await;

    let client = AnvilClient::new(AnvilClientConfig::local(&base_url)).unwrap();
    let mut sub = spawn_frontier_subscriber(
        client,
        None,
        SseBackoffConfig {
            initial_delay: Duration::from_millis(10),
            max_delay: Duration::from_millis(20),
        },
    )
    .unwrap();

    assert_eq!(sub.receiver.recv().await, Some(FrontierUpdate::Connected));
    assert!(matches!(
        sub.receiver.recv().await,
        Some(FrontierUpdate::Reconnecting { reason, .. }) if reason.contains("exceeded byte limit")
    ));
    assert_eq!(sub.receiver.recv().await, Some(FrontierUpdate::Connected));

    // Allow the background task to fill the 64-slot mpsc channel, then verify shutdown completes immediately
    tokio::time::sleep(Duration::from_millis(40)).await;
    tokio::time::timeout(Duration::from_secs(2), sub.shutdown())
        .await
        .expect("shutdown must not deadlock when channel is full");
}
