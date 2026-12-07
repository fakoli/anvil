use anvil_client::types::*;
use anvil_client::{
    spawn_frontier_subscriber, AnvilClient, AnvilClientConfig, AnvilClientError, FrontierUpdate,
    SseBackoffConfig,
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
    Sse(Vec<&'static str>),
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
                ServerReply::Sse(chunks) => {
                    let head = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n";
                    let _ = socket.write_all(head.as_bytes()).await;
                    for chunk in chunks {
                        let _ = socket.write_all(chunk.as_bytes()).await;
                        let _ = socket.flush().await;
                        tokio::time::sleep(Duration::from_millis(10)).await;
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
            ("POST", path) if path.ends_with("/tasks/default/T008/confirm") => ServerReply::Json(
                409,
                json!({
                    "ok": false,
                    "error": {
                        "code": "outcome_unknown",
                        "message": "Refresh canonical state before retry."
                    }
                }),
            ),
            ("GET", "/api/v2/inbox") => ServerReply::Redirect("https://evil.example.test/"),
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

    // 409 outcome_unknown is surfaced explicitly
    let err = client
        .confirm_task_action(
            REPO_ID,
            "default",
            "T008",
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

    // Redirect must be refused (never followed)
    let redirect_err = client.get_inbox().await.unwrap_err();
    assert!(matches!(redirect_err, AnvilClientError::InvalidResponse(_)));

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
async fn sse_frontier_subscriber_parses_events_and_reconnects_after_drop() {
    let (base_url, _) = spawn_mock_server(|req, idx| {
        if req.target == "/api/v2/events" {
            if idx == 0 {
                ServerReply::Sse(vec![
                    ": keep-alive\n\n",
                    "event: frontier\r\ndata: {\"api_version\":\"2.0\",\r\ndata: \"observed_at\":\"2026-12-07T15:00:00Z\",\r\ndata: \"repositories\":[]}\r\n\r\n",
                ])
            } else {
                ServerReply::Sse(vec![
                    "event: frontier\ndata: {\"observed_at\":\"2026-12-07T15:01:00Z\",\"repositories\":[]}\n\n",
                ])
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

    assert_eq!(sub.receiver.recv().await, Some(FrontierUpdate::Connected));
    match sub.receiver.recv().await {
        Some(FrontierUpdate::Event(evt)) => {
            assert_eq!(evt.observed_at, "2026-12-07T15:00:00Z");
        }
        other => panic!("unexpected SSE message: {other:?}"),
    }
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

    sub.shutdown().await;
}
