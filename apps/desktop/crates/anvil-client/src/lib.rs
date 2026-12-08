//! Typed HTTP API v2 client and SSE frontier subscriber for Anvil State.

pub mod error;
pub mod sse;
pub mod types;

pub use error::AnvilClientError;
pub use sse::{spawn_frontier_subscriber, FrontierSubscription, FrontierUpdate, SseBackoffConfig};
pub use types::*;

use reqwest::header::{HeaderMap, HeaderValue, ACCEPT, AUTHORIZATION, CONTENT_TYPE};
use reqwest::redirect::Policy;
use reqwest::{Method, Response};
use serde::de::DeserializeOwned;
use serde::Serialize;
use std::fmt;
use std::net::Ipv4Addr;
use std::sync::{Arc, RwLock};
use std::time::Duration;
use url::{Host, Url};

/// Maximum HTTP JSON response payload accepted by the desktop client (`18 MiB`).
pub const MAX_RESPONSE_BYTES: usize = 18 * 1024 * 1024;
const DEFAULT_TIMEOUT: Duration = Duration::from_secs(30);

/// Client configuration supporting local loopback (`127.0.0.1`) or Anvil Connect (`https://`).
#[derive(Clone, PartialEq, Eq)]
pub struct AnvilClientConfig {
    pub base_url: String,
    pub bearer_token: Option<String>,
    pub timeout: Duration,
}

impl AnvilClientConfig {
    pub fn local(base_url: impl Into<String>) -> Self {
        Self {
            base_url: base_url.into(),
            bearer_token: None,
            timeout: DEFAULT_TIMEOUT,
        }
    }

    pub fn with_bearer_token(mut self, token: impl Into<String>) -> Self {
        self.bearer_token = Some(token.into());
        self
    }

    pub fn with_timeout(mut self, timeout: Duration) -> Self {
        self.timeout = timeout;
        self
    }
}

impl fmt::Debug for AnvilClientConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("AnvilClientConfig")
            .field("base_url", &self.base_url)
            .field(
                "bearer_token",
                &self.bearer_token.as_ref().map(|_| "[REDACTED]"),
            )
            .field("timeout", &self.timeout)
            .finish()
    }
}

pub fn assert_valid_repo_id(repo_id: &str) -> Result<&str, AnvilClientError> {
    let valid = repo_id.len() == 24
        && repo_id
            .bytes()
            .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'));
    if !valid {
        return Err(AnvilClientError::InvalidIdentifier {
            field: "repository_id",
            value: repo_id.to_string(),
        });
    }
    Ok(repo_id)
}

pub fn assert_valid_prd_or_task_id<'a>(
    field: &'static str,
    value: &'a str,
) -> Result<&'a str, AnvilClientError> {
    let bytes = value.as_bytes();
    let valid = !bytes.is_empty()
        && bytes.len() <= 128
        && bytes[0].is_ascii_alphanumeric()
        && bytes[1..]
            .iter()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
        && !value.contains("..");
    if !valid {
        return Err(AnvilClientError::InvalidIdentifier {
            field,
            value: value.to_string(),
        });
    }
    Ok(value)
}

pub fn assert_valid_bundle_id(bundle_id: &str) -> Result<&str, AnvilClientError> {
    let bytes = bundle_id.as_bytes();
    let valid = !bytes.is_empty()
        && bytes.len() <= 128
        && bytes[0].is_ascii_alphanumeric()
        && bytes[1..]
            .iter()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b':' | b'-'))
        && !bundle_id.contains("..");
    if !valid {
        return Err(AnvilClientError::InvalidIdentifier {
            field: "bundle_id",
            value: bundle_id.to_string(),
        });
    }
    Ok(bundle_id)
}

pub fn validate_endpoint(raw_url: &str) -> Result<String, AnvilClientError> {
    let trimmed = raw_url.trim();
    if trimmed.is_empty()
        || trimmed
            .chars()
            .any(|c| c.is_whitespace() || c == '\\' || c.is_control())
    {
        return Err(AnvilClientError::InvalidEndpoint(
            "endpoint URL must be non-empty and free of whitespace, backslashes, or control chars"
                .to_string(),
        ));
    }
    let parsed = Url::parse(trimmed)
        .map_err(|e| AnvilClientError::InvalidEndpoint(format!("malformed URL: {e}")))?;

    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(AnvilClientError::InvalidEndpoint(
            "URL userinfo is not allowed".to_string(),
        ));
    }
    if parsed.query().is_some() || parsed.fragment().is_some() {
        return Err(AnvilClientError::InvalidEndpoint(
            "base_url must not contain query or fragment components".to_string(),
        ));
    }
    if parsed.path() != "/" && !parsed.path().is_empty() {
        return Err(AnvilClientError::InvalidEndpoint(
            "base_url must not contain a path prefix".to_string(),
        ));
    }
    if parsed.port() == Some(0) {
        return Err(AnvilClientError::InvalidEndpoint(
            "endpoint port 0 is not allowed".to_string(),
        ));
    }
    if let Some(host_str) = parsed.host_str() {
        let lower = host_str.trim_end_matches('.').to_ascii_lowercase();
        if lower == "localhost" || lower.ends_with(".localhost") {
            return Err(AnvilClientError::InvalidEndpoint(
                "localhost hostnames are not allowed; use http://127.0.0.1 for local loopback"
                    .to_string(),
            ));
        }
    }

    match parsed.scheme() {
        "http" => match parsed.host() {
            Some(Host::Ipv4(ip)) if ip == Ipv4Addr::new(127, 0, 0, 1) => {}
            _ => {
                return Err(AnvilClientError::InvalidEndpoint(
                    "plaintext http endpoints are restricted exclusively to 127.0.0.1".to_string(),
                ));
            }
        },
        "https" => {
            if parsed.host_str().unwrap_or("").is_empty() {
                return Err(AnvilClientError::InvalidEndpoint(
                    "https endpoint must specify a host".to_string(),
                ));
            }
        }
        other => {
            return Err(AnvilClientError::InvalidEndpoint(format!(
                "unsupported URL scheme {other:?}; expected http://127.0.0.1 or https://"
            )));
        }
    }

    let host_str = parsed
        .host_str()
        .ok_or_else(|| AnvilClientError::InvalidEndpoint("missing host".to_string()))?;
    let authority = match parsed.port() {
        Some(port) => format!("{host_str}:{port}"),
        None => host_str.to_string(),
    };
    let origin = format!("{}://{authority}", parsed.scheme());
    Ok(origin)
}

pub fn is_valid_header_token(token: &str) -> bool {
    !token.is_empty() && token.bytes().all(|b| b.is_ascii_graphic())
}

/// Async thread-safe API v2 client for local `anvil-web` or remote Anvil Connect daemons.
#[derive(Clone)]
pub struct AnvilClient {
    base_url: String,
    http: reqwest::Client,
    timeout: Duration,
    bearer_token: Option<String>,
    csrf_token: Arc<RwLock<Option<String>>>,
}

impl fmt::Debug for AnvilClient {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let has_csrf = self.csrf_token.read().map(|g| g.is_some()).unwrap_or(false);
        f.debug_struct("AnvilClient")
            .field("base_url", &self.base_url)
            .field("has_bearer_token", &self.bearer_token.is_some())
            .field("has_csrf_token", &has_csrf)
            .finish()
    }
}

impl AnvilClient {
    /// Construct a validated API v2 client with redirect rejection and rustls TLS.
    pub fn new(config: AnvilClientConfig) -> Result<Self, AnvilClientError> {
        let base_url = validate_endpoint(&config.base_url)?;
        if let Some(tok) = &config.bearer_token {
            if !is_valid_header_token(tok) {
                return Err(AnvilClientError::InvalidEndpoint(
                    "bearer_token must be non-empty printable ASCII".to_string(),
                ));
            }
        }
        let http = reqwest::Client::builder()
            .redirect(Policy::none())
            .connect_timeout(config.timeout)
            .build()?;
        Ok(Self {
            base_url,
            http,
            timeout: config.timeout,
            bearer_token: config.bearer_token,
            csrf_token: Arc::new(RwLock::new(None)),
        })
    }

    pub fn base_url(&self) -> &str {
        &self.base_url
    }

    pub fn csrf_token(&self) -> Option<String> {
        self.csrf_token.read().ok().and_then(|g| g.clone())
    }

    pub fn set_csrf_token(&self, token: Option<String>) {
        if let Ok(mut guard) = self.csrf_token.write() {
            *guard = token;
        }
    }

    /// Build full URL for `/api/v2/events` with optional validated `repository_id`.
    pub fn events_url(&self, repository_id: Option<&str>) -> Result<String, AnvilClientError> {
        match repository_id {
            Some(repo) => {
                assert_valid_repo_id(repo)?;
                Ok(format!("{}/api/v2/events?repository_id={repo}", self.base_url))
            }
            None => Ok(format!("{}/api/v2/events", self.base_url)),
        }
    }

    fn base_headers(&self, accept: &'static str) -> Result<HeaderMap, AnvilClientError> {
        let mut headers = HeaderMap::new();
        headers.insert(ACCEPT, HeaderValue::from_static(accept));
        headers.insert(
            "Origin",
            HeaderValue::from_str(&self.base_url)
                .map_err(|e| AnvilClientError::InvalidEndpoint(e.to_string()))?,
        );
        if let Some(bearer) = &self.bearer_token {
            headers.insert(
                AUTHORIZATION,
                HeaderValue::from_str(&format!("Bearer {bearer}"))
                    .map_err(|e| AnvilClientError::InvalidEndpoint(e.to_string()))?,
            );
        }
        Ok(headers)
    }

    /// Open a streaming SSE response without applying a finite total request deadline.
    pub(crate) async fn open_events_stream(
        &self,
        repository_id: Option<&str>,
    ) -> Result<Response, AnvilClientError> {
        let url = self.events_url(repository_id)?;
        let headers = self.base_headers("text/event-stream")?;
        Ok(self.http.get(url).headers(headers).send().await?)
    }

    async fn execute_json<TResp: DeserializeOwned>(
        &self,
        builder: reqwest::RequestBuilder,
    ) -> Result<TResp, AnvilClientError> {
        let mut response = builder.timeout(self.timeout).send().await?;
        let status = response.status();
        if status.is_redirection() {
            return Err(AnvilClientError::InvalidResponse(format!(
                "unexpected HTTP redirect {}",
                status.as_u16()
            )));
        }

        if let Some(content_len) = response.content_length() {
            if content_len > MAX_RESPONSE_BYTES as u64 {
                return Err(AnvilClientError::ResponseTooLarge {
                    limit: MAX_RESPONSE_BYTES,
                });
            }
        }

        let mut raw_bytes = Vec::new();
        while let Some(chunk) = response.chunk().await? {
            if raw_bytes.len().saturating_add(chunk.len()) > MAX_RESPONSE_BYTES {
                return Err(AnvilClientError::ResponseTooLarge {
                    limit: MAX_RESPONSE_BYTES,
                });
            }
            raw_bytes.extend_from_slice(&chunk);
        }

        if !status.is_success() {
            let raw_text = String::from_utf8_lossy(&raw_bytes).into_owned();
            if let Ok(env) = serde_json::from_slice::<ApiV2ErrorEnvelope>(&raw_bytes) {
                return Err(AnvilClientError::Api {
                    status: status.as_u16(),
                    code: env.error.code,
                    message: env.error.message,
                    raw_body: Some(raw_text),
                });
            }
            return Err(AnvilClientError::Api {
                status: status.as_u16(),
                code: format!("http_{}", status.as_u16()),
                message: format!("Workbench server returned HTTP {}.", status.as_u16()),
                raw_body: if raw_text.is_empty() {
                    None
                } else {
                    Some(raw_text)
                },
            });
        }

        Ok(serde_json::from_slice::<TResp>(&raw_bytes)?)
    }

    async fn get_json<TResp: DeserializeOwned>(
        &self,
        path: &str,
    ) -> Result<TResp, AnvilClientError> {
        let headers = self.base_headers("application/json")?;
        let builder = self
            .http
            .request(Method::GET, format!("{}{path}", self.base_url))
            .headers(headers);
        self.execute_json(builder).await
    }

    async fn post_json<TResp: DeserializeOwned, TBody: Serialize + ?Sized>(
        &self,
        path: &str,
        body: &TBody,
    ) -> Result<TResp, AnvilClientError> {
        let headers = self.base_headers("application/json")?;
        let csrf = self.csrf_token().ok_or(AnvilClientError::CsrfMissing)?;
        if !is_valid_header_token(&csrf) {
            return Err(AnvilClientError::CsrfMissing);
        }
        let csrf_hdr = HeaderValue::from_str(&csrf).map_err(|_| AnvilClientError::CsrfMissing)?;
        let builder = self
            .http
            .request(Method::POST, format!("{}{path}", self.base_url))
            .headers(headers)
            .header(CONTENT_TYPE, "application/json")
            .header("X-Anvil-CSRF", csrf_hdr)
            .json(body);
        self.execute_json(builder).await
    }

    // --- Read endpoints ---

    pub async fn get_hosts(&self) -> Result<HostDirectoryResponseV2, AnvilClientError> {
        self.get_json("/api/v2/hosts").await
    }

    pub async fn get_catalog(&self) -> Result<CatalogResponseV2, AnvilClientError> {
        let catalog: CatalogResponseV2 = self.get_json("/api/v2/catalog").await?;
        self.set_csrf_token(catalog.csrf_token.clone());
        Ok(catalog)
    }

    pub async fn get_inbox(&self) -> Result<InboxResponseV2, AnvilClientError> {
        self.get_json("/api/v2/inbox").await
    }

    pub async fn get_host_diagnostics(
        &self,
    ) -> Result<HostDiagnosticsResponseV2, AnvilClientError> {
        self.get_json("/api/v2/host").await
    }

    pub async fn get_repository_snapshot(
        &self,
        repository_id: &str,
    ) -> Result<RepositorySnapshotResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        self.get_json(&format!("/api/v2/repositories/{repo}/snapshot"))
            .await
    }

    pub async fn get_task_inspection(
        &self,
        repository_id: &str,
        prd_id: &str,
        task_id: &str,
    ) -> Result<TaskInspectionResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let prd = assert_valid_prd_or_task_id("prd_id", prd_id)?;
        let task = assert_valid_prd_or_task_id("task_id", task_id)?;
        self.get_json(&format!(
            "/api/v2/repositories/{repo}/tasks/{prd}/{task}/inspection"
        ))
        .await
    }

    pub async fn get_prd_document(
        &self,
        repository_id: &str,
        prd_id: &str,
    ) -> Result<PrdDocumentResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let prd = assert_valid_prd_or_task_id("prd_id", prd_id)?;
        self.get_json(&format!("/api/v2/repositories/{repo}/prds/{prd}"))
            .await
    }

    pub async fn list_bundles(
        &self,
        repository_id: &str,
        prd_id: Option<&str>,
        after_bundle_id: Option<&str>,
    ) -> Result<BundlesResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let query = {
            let mut qs = url::form_urlencoded::Serializer::new(String::new());
            if let Some(p) = prd_id {
                assert_valid_prd_or_task_id("prd_id", p)?;
                qs.append_pair("prd_id", p);
            }
            if let Some(b) = after_bundle_id {
                assert_valid_bundle_id(b)?;
                qs.append_pair("after_bundle_id", b);
            }
            qs.finish()
        };
        let path = if query.is_empty() {
            format!("/api/v2/repositories/{repo}/bundles")
        } else {
            format!("/api/v2/repositories/{repo}/bundles?{query}")
        };
        self.get_json(&path).await
    }

    // --- Write / CAS / Preview-Confirm endpoints ---

    pub async fn revise_task(
        &self,
        repository_id: &str,
        prd_id: &str,
        task_id: &str,
        body: &TaskReviseRequestV2,
    ) -> Result<TaskInspectionResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let prd = assert_valid_prd_or_task_id("prd_id", prd_id)?;
        let task = assert_valid_prd_or_task_id("task_id", task_id)?;
        self.post_json(
            &format!("/api/v2/repositories/{repo}/tasks/{prd}/{task}/revise"),
            body,
        )
        .await
    }

    pub async fn revise_prd(
        &self,
        repository_id: &str,
        prd_id: &str,
        body: &PrdReviseRequestV2,
    ) -> Result<PrdDocumentResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let prd = assert_valid_prd_or_task_id("prd_id", prd_id)?;
        self.post_json(&format!("/api/v2/repositories/{repo}/prds/{prd}/revise"), body)
            .await
    }

    pub async fn preview_task_action(
        &self,
        repository_id: &str,
        prd_id: &str,
        task_id: &str,
        body: &TaskActionPreviewRequestV2,
    ) -> Result<PreviewResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let prd = assert_valid_prd_or_task_id("prd_id", prd_id)?;
        let task = assert_valid_prd_or_task_id("task_id", task_id)?;
        self.post_json(
            &format!("/api/v2/repositories/{repo}/tasks/{prd}/{task}/preview"),
            body,
        )
        .await
    }

    pub async fn confirm_task_action(
        &self,
        repository_id: &str,
        prd_id: &str,
        task_id: &str,
        body: &ActionConfirmation,
    ) -> Result<ConfirmTaskActionOutcomeV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let prd = assert_valid_prd_or_task_id("prd_id", prd_id)?;
        let task = assert_valid_prd_or_task_id("task_id", task_id)?;
        self.post_json(
            &format!("/api/v2/repositories/{repo}/tasks/{prd}/{task}/confirm"),
            body,
        )
        .await
    }

    pub async fn preview_prd_action(
        &self,
        repository_id: &str,
        prd_id: &str,
        body: &PrdActionPreviewRequestV2,
    ) -> Result<PreviewResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let prd = assert_valid_prd_or_task_id("prd_id", prd_id)?;
        self.post_json(
            &format!("/api/v2/repositories/{repo}/prds/{prd}/actions/preview"),
            body,
        )
        .await
    }

    pub async fn confirm_prd_action(
        &self,
        repository_id: &str,
        prd_id: &str,
        body: &PrdActionConfirmRequestV2,
    ) -> Result<PrdDocumentResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let prd = assert_valid_prd_or_task_id("prd_id", prd_id)?;
        self.post_json(
            &format!("/api/v2/repositories/{repo}/prds/{prd}/actions/confirm"),
            body,
        )
        .await
    }

    pub async fn preview_bundle_claim(
        &self,
        repository_id: &str,
        bundle_id: &str,
        body: &BundleClaimPreviewRequestV2,
    ) -> Result<PreviewResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let bundle = assert_valid_bundle_id(bundle_id)?.replace(':', "%3A");
        self.post_json(
            &format!("/api/v2/repositories/{repo}/bundles/{bundle}/claim/preview"),
            body,
        )
        .await
    }

    pub async fn confirm_bundle_claim(
        &self,
        repository_id: &str,
        bundle_id: &str,
        body: &BundleClaimConfirmRequestV2,
    ) -> Result<BundleClaimOutcomeV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let bundle = assert_valid_bundle_id(bundle_id)?.replace(':', "%3A");
        self.post_json(
            &format!("/api/v2/repositories/{repo}/bundles/{bundle}/claim/confirm"),
            body,
        )
        .await
    }

    pub async fn preview_execution(
        &self,
        repository_id: &str,
        body: &ExecutionPreviewRequest,
    ) -> Result<ExecutionPreviewResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        self.post_json(&format!("/api/v2/repositories/{repo}/execution/preview"), body)
            .await
    }

    pub async fn confirm_execution(
        &self,
        repository_id: &str,
        body: &ExecutionConfirmation,
    ) -> Result<ExecutionStatusResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        self.post_json(&format!("/api/v2/repositories/{repo}/execution/confirm"), body)
            .await
    }

    pub async fn preview_execution_metadata(
        &self,
        repository_id: &str,
        body: &MetadataPreviewRequest,
    ) -> Result<ExecutionPreviewResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        self.post_json(
            &format!("/api/v2/repositories/{repo}/execution/metadata/preview"),
            body,
        )
        .await
    }

    pub async fn confirm_execution_metadata(
        &self,
        repository_id: &str,
        body: &ExecutionConfirmation,
    ) -> Result<ExecutionStatusResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        self.post_json(
            &format!("/api/v2/repositories/{repo}/execution/metadata/confirm"),
            body,
        )
        .await
    }

    pub async fn get_settings(&self) -> Result<GlobalSettingsResponseV2, AnvilClientError> {
        self.get_json("/api/v2/settings").await
    }

    pub async fn get_harnesses(&self) -> Result<HarnessesResponseV2, AnvilClientError> {
        self.get_json("/api/v2/harnesses").await
    }

    pub async fn preview_settings_update(
        &self,
        body: &SettingsUpdatePreviewRequestV2,
    ) -> Result<SettingsPreviewResponseV2, AnvilClientError> {
        self.post_json("/api/v2/settings/preview", body).await
    }

    pub async fn confirm_settings_update(
        &self,
        body: &SettingsConfirmRequestV2,
    ) -> Result<SettingsUpdateOutcomeV2, AnvilClientError> {
        self.post_json("/api/v2/settings/confirm", body).await
    }

    pub async fn get_conflicts(
        &self,
        repository_id: &str,
        prd_id: Option<&str>,
    ) -> Result<ConflictsResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let mut qs = url::form_urlencoded::Serializer::new(String::new());
        if let Some(p) = prd_id {
            assert_valid_prd_or_task_id("prd_id", p)?;
            qs.append_pair("prd_id", p);
        }
        let query = qs.finish();
        let path = if query.is_empty() {
            format!("/api/v2/repositories/{repo}/conflicts")
        } else {
            format!("/api/v2/repositories/{repo}/conflicts?{query}")
        };
        self.get_json(&path).await
    }

    pub async fn get_merge_check(
        &self,
        repository_id: &str,
        prd_id: &str,
        task_id: &str,
    ) -> Result<MergeCheckResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let prd = assert_valid_prd_or_task_id("prd_id", prd_id)?;
        let task = assert_valid_prd_or_task_id("task_id", task_id)?;
        self.get_json(&format!(
            "/api/v2/repositories/{repo}/tasks/{prd}/{task}/merge-check"
        ))
        .await
    }

    pub async fn preview_claim_renew(
        &self,
        repository_id: &str,
        prd_id: &str,
        task_id: &str,
        body: &ClaimRenewPreviewRequestV2,
    ) -> Result<PreviewResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let prd = assert_valid_prd_or_task_id("prd_id", prd_id)?;
        let task = assert_valid_prd_or_task_id("task_id", task_id)?;
        self.post_json(
            &format!("/api/v2/repositories/{repo}/tasks/{prd}/{task}/claim/renew/preview"),
            body,
        )
        .await
    }

    pub async fn confirm_claim_renew(
        &self,
        repository_id: &str,
        prd_id: &str,
        task_id: &str,
        body: &ClaimRenewConfirmRequestV2,
    ) -> Result<ClaimRenewOutcomeV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let prd = assert_valid_prd_or_task_id("prd_id", prd_id)?;
        let task = assert_valid_prd_or_task_id("task_id", task_id)?;
        self.post_json(
            &format!("/api/v2/repositories/{repo}/tasks/{prd}/{task}/claim/renew/confirm"),
            body,
        )
        .await
    }

    pub async fn get_score_jobs(
        &self,
        repository_id: &str,
    ) -> Result<ScoreJobListResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        self.get_json(&format!("/api/v2/repositories/{repo}/score/jobs"))
            .await
    }

    pub async fn get_score_job(
        &self,
        repository_id: &str,
        job_id: &str,
    ) -> Result<ScoreJobStatusV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let job = assert_valid_prd_or_task_id("job_id", job_id)?;
        self.get_json(&format!("/api/v2/repositories/{repo}/score/jobs/{job}"))
            .await
    }

    pub async fn preview_score(
        &self,
        repository_id: &str,
        body: &ScorePreviewRequestV2,
    ) -> Result<PreviewResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        self.post_json(&format!("/api/v2/repositories/{repo}/score/preview"), body)
            .await
    }

    pub async fn confirm_score(
        &self,
        repository_id: &str,
        body: &ScoreConfirmRequestV2,
    ) -> Result<ScoreJobStatusV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        self.post_json(&format!("/api/v2/repositories/{repo}/score/confirm"), body)
            .await
    }

    pub async fn preview_plan(
        &self,
        repository_id: &str,
        body: &PlanPreviewRequestV2,
    ) -> Result<PreviewResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        self.post_json(&format!("/api/v2/repositories/{repo}/plan/preview"), body)
            .await
    }

    pub async fn confirm_plan(
        &self,
        repository_id: &str,
        body: &PlanConfirmRequestV2,
    ) -> Result<PlanOutcomeV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        self.post_json(&format!("/api/v2/repositories/{repo}/plan/confirm"), body)
            .await
    }

    pub async fn preview_review_tasks(
        &self,
        repository_id: &str,
        body: &ReviewTasksPreviewRequestV2,
    ) -> Result<PreviewResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        self.post_json(
            &format!("/api/v2/repositories/{repo}/review-tasks/preview"),
            body,
        )
        .await
    }

    pub async fn confirm_review_tasks(
        &self,
        repository_id: &str,
        body: &ReviewTasksConfirmRequestV2,
    ) -> Result<ReviewTasksOutcomeV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        self.post_json(
            &format!("/api/v2/repositories/{repo}/review-tasks/confirm"),
            body,
        )
        .await
    }

    pub async fn preview_prd_create(
        &self,
        repository_id: &str,
        body: &PrdCreatePreviewRequestV2,
    ) -> Result<PreviewResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let prd = assert_valid_prd_or_task_id("prd_id", &body.prd_id)?;
        if matches!(prd.to_ascii_lowercase().as_str(), "create" | "prd") {
            return Err(AnvilClientError::InvalidIdentifier {
                field: "prd_id",
                value: body.prd_id.clone(),
            });
        }
        self.post_json(
            &format!("/api/v2/repositories/{repo}/prds/create/preview"),
            body,
        )
        .await
    }

    pub async fn confirm_prd_create(
        &self,
        repository_id: &str,
        body: &PrdCreateConfirmRequestV2,
    ) -> Result<PrdDocumentResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        self.post_json(
            &format!("/api/v2/repositories/{repo}/prds/create/confirm"),
            body,
        )
        .await
    }

    pub async fn preview_bundle_create(
        &self,
        repository_id: &str,
        body: &BundleCreatePreviewRequestV2,
    ) -> Result<PreviewResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        assert_valid_bundle_id(&body.bundle_id)?;
        assert_valid_prd_or_task_id("prd_id", &body.prd_id)?;
        self.post_json(
            &format!("/api/v2/repositories/{repo}/bundles/create/preview"),
            body,
        )
        .await
    }

    pub async fn confirm_bundle_create(
        &self,
        repository_id: &str,
        body: &BundleCreateConfirmRequestV2,
    ) -> Result<BundleCreateOutcomeV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        self.post_json(
            &format!("/api/v2/repositories/{repo}/bundles/create/confirm"),
            body,
        )
        .await
    }

    pub async fn preview_bundle_checkpoint(
        &self,
        repository_id: &str,
        bundle_id: &str,
        body: &BundleCheckpointPreviewRequestV2,
    ) -> Result<PreviewResponseV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let bundle = assert_valid_bundle_id(bundle_id)?.replace(':', "%3A");
        self.post_json(
            &format!("/api/v2/repositories/{repo}/bundles/{bundle}/checkpoint/preview"),
            body,
        )
        .await
    }

    pub async fn confirm_bundle_checkpoint(
        &self,
        repository_id: &str,
        bundle_id: &str,
        body: &BundleCheckpointConfirmRequestV2,
    ) -> Result<BundleCheckpointOutcomeV2, AnvilClientError> {
        let repo = assert_valid_repo_id(repository_id)?;
        let bundle = assert_valid_bundle_id(bundle_id)?.replace(':', "%3A");
        self.post_json(
            &format!("/api/v2/repositories/{repo}/bundles/{bundle}/checkpoint/confirm"),
            body,
        )
        .await
    }
}
