use crate::error::AnvilClientError;
use crate::types::{FrontierEventV2, ScoreJobStatusV2};
use crate::AnvilClient;
use futures_util::StreamExt;
use std::time::Duration;
use tokio::sync::{mpsc, watch};

const MAX_SSE_BUFFER_BYTES: usize = 1024 * 1024;

/// Lifecycle update emitted by [`spawn_frontier_subscriber`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FrontierUpdate {
    /// SSE stream connected cleanly.
    Connected,
    /// Initial `hello` frontier snapshot emitted upon connecting.
    Hello(FrontierEventV2),
    /// Parsed `frontier` delta event payload from the server.
    Event(FrontierEventV2),
    /// Parsed `score_job` lifecycle event payload from the server.
    ScoreJob(Box<ScoreJobStatusV2>),
    /// Stream disconnected and is backing off before reconnecting.
    Reconnecting { attempt: u32, reason: String },
}

/// Configuration for SSE reconnection backoff.
#[derive(Debug, Clone, Copy)]
pub struct SseBackoffConfig {
    pub initial_delay: Duration,
    pub max_delay: Duration,
}

impl Default for SseBackoffConfig {
    fn default() -> Self {
        Self {
            initial_delay: Duration::from_secs(1),
            max_delay: Duration::from_secs(30),
        }
    }
}

/// Owns a background SSE subscriber task and cancels it when dropped or shut down.
pub struct FrontierSubscription {
    pub receiver: mpsc::Receiver<FrontierUpdate>,
    shutdown_tx: watch::Sender<bool>,
    task: Option<tokio::task::JoinHandle<()>>,
}

impl FrontierSubscription {
    /// Signal graceful shutdown and wait for the background task to stop.
    pub async fn shutdown(mut self) {
        let _ = self.shutdown_tx.send(true);
        self.receiver.close();
        if let Some(task) = self.task.take() {
            let _ = task.await;
        }
    }
}

impl Drop for FrontierSubscription {
    fn drop(&mut self) {
        let _ = self.shutdown_tx.send(true);
        if let Some(task) = self.task.take() {
            task.abort();
        }
    }
}

/// Parse one raw SSE block (without trailing separator) into `(event_name, data)`.
pub fn parse_sse_frame(block: &str) -> Result<Option<(String, String)>, AnvilClientError> {
    let mut event_name: Option<String> = None;
    let mut data_lines: Vec<&str> = Vec::new();

    for raw_line in block.split('\n') {
        let line = raw_line.strip_suffix('\r').unwrap_or(raw_line);
        if line.is_empty() || line.starts_with(':') {
            continue;
        }
        let (field, value) = line.split_once(':').unwrap_or((line, ""));
        let trimmed = value.strip_prefix(' ').unwrap_or(value);
        match field {
            "event" => {
                event_name = if trimmed.is_empty() {
                    None
                } else {
                    Some(trimmed.to_string())
                }
            }
            "data" => data_lines.push(trimmed),
            "id" | "retry" => {}
            _ => {}
        }
    }

    if data_lines.is_empty() {
        return Ok(None);
    }

    Ok(Some((
        event_name.unwrap_or_else(|| "message".to_string()),
        data_lines.join("\n"),
    )))
}

fn find_frame_delimiter(buf: &[u8]) -> Option<(usize, usize)> {
    let mut i = 0;
    while i + 1 < buf.len() {
        if buf[i] == b'\r' {
            if i + 3 < buf.len() && buf[i + 1..i + 4] == *b"\n\r\n" {
                return Some((i, 4));
            }
            if i + 2 < buf.len() && buf[i + 1..i + 3] == *b"\n\n" {
                return Some((i, 3));
            }
        } else if buf[i] == b'\n' {
            if buf[i + 1] == b'\n' {
                return Some((i, 2));
            }
            if i + 2 < buf.len() && buf[i + 1] == b'\r' && buf[i + 2] == b'\n' {
                return Some((i, 3));
            }
        }
        i += 1;
    }
    None
}

async fn send_update(
    updates: &mpsc::Sender<FrontierUpdate>,
    update: FrontierUpdate,
    shutdown: &mut watch::Receiver<bool>,
) -> bool {
    if *shutdown.borrow() {
        return false;
    }
    let send_fut = updates.send(update);
    tokio::pin!(send_fut);
    loop {
        tokio::select! {
            res = &mut send_fut => return res.is_ok(),
            changed = shutdown.changed() => {
                if changed.is_err() || *shutdown.borrow() {
                    return false;
                }
            }
        }
    }
}

async fn consume_sse_once(
    client: &AnvilClient,
    repository_id: Option<&str>,
    updates: &mpsc::Sender<FrontierUpdate>,
    shutdown: &mut watch::Receiver<bool>,
    connected: &mut bool,
) -> Result<(), AnvilClientError> {
    let response = loop {
        tokio::select! {
            changed = shutdown.changed() => {
                if changed.is_err() || *shutdown.borrow() {
                    return Ok(());
                }
            }
            res = client.open_events_stream(repository_id) => break res?,
        }
    };
    let status = response.status();
    if !status.is_success() {
        return Err(AnvilClientError::Sse(format!(
            "events endpoint returned HTTP {}",
            status.as_u16()
        )));
    }
    *connected = true;
    if !send_update(updates, FrontierUpdate::Connected, shutdown).await {
        return Ok(());
    }

    let mut stream = response.bytes_stream();
    let mut buffer: Vec<u8> = Vec::with_capacity(4096);

    loop {
        let next_chunk = tokio::select! {
            changed = shutdown.changed() => {
                if changed.is_err() || *shutdown.borrow() {
                    return Ok(());
                }
                continue;
            }
            chunk = stream.next() => chunk,
        };

        let Some(chunk_res) = next_chunk else {
            return Err(AnvilClientError::Sse("sse stream closed by server".to_string()));
        };
        let chunk = chunk_res?;
        if buffer.len().saturating_add(chunk.len()) > MAX_SSE_BUFFER_BYTES {
            return Err(AnvilClientError::ResponseTooLarge {
                limit: MAX_SSE_BUFFER_BYTES,
            });
        }
        buffer.extend_from_slice(&chunk);

        while let Some((end_idx, delim_len)) = find_frame_delimiter(&buffer) {
            let raw_frame = buffer.drain(..end_idx + delim_len).collect::<Vec<u8>>();
            let frame_slice = &raw_frame[..end_idx];
            let block = std::str::from_utf8(frame_slice)
                .map_err(|e| AnvilClientError::Sse(format!("invalid utf-8 in sse frame: {e}")))?;

            if let Some((event_name, data)) = parse_sse_frame(block)? {
                let update = match event_name.as_str() {
                    "hello" => Some(FrontierUpdate::Hello(serde_json::from_str(&data)?)),
                    "frontier" => Some(FrontierUpdate::Event(serde_json::from_str(&data)?)),
                    "score_job" => {
                        Some(FrontierUpdate::ScoreJob(Box::new(serde_json::from_str(&data)?)))
                    }
                    _ => None,
                };
                if let Some(upd) = update {
                    if !send_update(updates, upd, shutdown).await {
                        return Ok(());
                    }
                }
            }
        }
    }
}

/// Spawn a background Tokio SSE subscriber streaming `GET /api/v2/events`.
pub fn spawn_frontier_subscriber(
    client: AnvilClient,
    repository_id: Option<String>,
    backoff: SseBackoffConfig,
) -> Result<FrontierSubscription, AnvilClientError> {
    if let Some(repo) = &repository_id {
        crate::assert_valid_repo_id(repo)?;
    }

    let (updates_tx, updates_rx) = mpsc::channel(64);
    let (shutdown_tx, mut shutdown_rx) = watch::channel(false);

    let task = tokio::spawn(async move {
        let initial_delay = backoff.initial_delay.max(Duration::from_millis(5));
        let max_delay = backoff.max_delay.max(initial_delay);
        let mut attempt: u32 = 0;
        let mut delay = initial_delay;

        loop {
            if *shutdown_rx.borrow() {
                break;
            }
            let mut connected = false;
            match consume_sse_once(
                &client,
                repository_id.as_deref(),
                &updates_tx,
                &mut shutdown_rx,
                &mut connected,
            )
            .await
            {
                Ok(()) => break,
                Err(err) => {
                    if connected {
                        attempt = 0;
                        delay = initial_delay;
                    }
                    attempt = attempt.saturating_add(1);
                    if !send_update(
                        &updates_tx,
                        FrontierUpdate::Reconnecting {
                            attempt,
                            reason: err.to_string(),
                        },
                        &mut shutdown_rx,
                    )
                    .await
                    {
                        break;
                    }
                }
            }

            if *shutdown_rx.borrow() {
                break;
            }
            tokio::select! {
                changed = shutdown_rx.changed() => {
                    if changed.is_err() || *shutdown_rx.borrow() {
                        break;
                    }
                }
                _ = tokio::time::sleep(delay) => {}
            }
            delay = (delay.saturating_mul(2)).min(max_delay);
        }
    });

    Ok(FrontierSubscription {
        receiver: updates_rx,
        shutdown_tx,
        task: Some(task),
    })
}
