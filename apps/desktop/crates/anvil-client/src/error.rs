use thiserror::Error;

/// Error returned by [`crate::AnvilClient`] and SSE frontier streaming.
#[derive(Debug, Error)]
pub enum AnvilClientError {
    /// Non-2xx JSON error returned cleanly by the workbench server.
    #[error("{code} (HTTP {status}): {message}")]
    Api {
        status: u16,
        code: String,
        message: String,
        raw_body: Option<String>,
    },

    /// Client configuration rejected an unsafe or malformed base URL / token.
    #[error("invalid endpoint configuration: {0}")]
    InvalidEndpoint(String),

    /// Path or query identifier failed strict client-side validation.
    #[error("invalid {field} identifier: {value:?}")]
    InvalidIdentifier { field: &'static str, value: String },

    /// Mutation refused because no valid ASCII CSRF token has been loaded.
    #[error("csrf_missing: no valid CSRF token available (call get_catalog on a writable session)")]
    CsrfMissing,

    /// Response exceeded the configured byte ceiling.
    #[error("response exceeded byte limit ({limit} bytes)")]
    ResponseTooLarge { limit: usize },

    /// Malformed or unexpected response envelope from the workbench server.
    #[error("invalid server response: {0}")]
    InvalidResponse(String),

    /// HTTP transport failure.
    #[error("http transport error: {0}")]
    Http(#[from] reqwest::Error),

    /// JSON serialization or deserialization failure.
    #[error("json codec error: {0}")]
    Json(#[from] serde_json::Error),

    /// Server-Sent Events stream error.
    #[error("sse stream error: {0}")]
    Sse(String),
}

impl AnvilClientError {
    /// Returns `true` when the server returned `HTTP 409` with `code == "outcome_unknown"`.
    pub fn is_outcome_unknown(&self) -> bool {
        matches!(
            self,
            Self::Api {
                status: 409,
                code,
                ..
            } if code == "outcome_unknown"
        )
    }

    /// Returns `true` when the failure is any HTTP `409` conflict/stale-preview error.
    pub fn is_conflict(&self) -> bool {
        matches!(self, Self::Api { status: 409, .. })
    }
}
