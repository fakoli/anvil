//! Off-render-thread Tokio runtime bridge feeding GPUI `Entity<AppState>` via channels.

use anvil_client::{
    AnvilClient, AnvilClientConfig, AnvilClientError, BundlesResponseV2, CatalogResponseV2,
    FrontierUpdate, InboxResponseV2, PrdDocumentResponseV2, RepositorySnapshotResponseV2,
    SseBackoffConfig, spawn_frontier_subscriber,
};
use std::sync::{Arc, Mutex};
use tokio::sync::mpsc;

#[derive(Debug, Clone)]
pub enum RuntimeCommand {
    RefreshAll {
        repository_id: Option<String>,
        prd_id: String,
    },
    RefreshInbox,
    SelectRepository {
        repository_id: String,
        prd_id: String,
    },
    LoadPrd {
        repository_id: String,
        prd_id: String,
    },
    LoadBundles {
        repository_id: String,
        prd_id: Option<String>,
    },
    Shutdown,
}

#[derive(Debug, Clone)]
pub enum RuntimeEvent {
    CatalogLoaded(CatalogResponseV2),
    InboxLoaded(InboxResponseV2),
    SnapshotLoaded(RepositorySnapshotResponseV2),
    PrdLoaded(PrdDocumentResponseV2),
    BundlesLoaded(BundlesResponseV2),
    Frontier(FrontierUpdate),
    Error(String),
}

/// Owns the background Tokio runtime + SSE subscriber so the GPUI UI thread stays 100% non-blocking.
pub struct AnvilRuntimeBridge {
    cmd_tx: mpsc::UnboundedSender<RuntimeCommand>,
    pub events_rx: async_channel::Receiver<RuntimeEvent>,
    worker_handle: Option<std::thread::JoinHandle<()>>,
    client_base_url: String,
}

impl AnvilRuntimeBridge {
    pub fn start(config: AnvilClientConfig) -> Result<Self, AnvilClientError> {
        let client = AnvilClient::new(config)?;
        let client_base_url = client.base_url().to_string();
        let (cmd_tx, mut cmd_rx) = mpsc::unbounded_channel::<RuntimeCommand>();
        let (events_tx, events_rx) = async_channel::bounded::<RuntimeEvent>(256);

        let rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .thread_name("anvil-client-io")
            .build()
            .map_err(|e| AnvilClientError::Sse(format!("failed starting tokio runtime: {e}")))?;

        let active_repo: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(None));
        let active_prd: Arc<Mutex<String>> = Arc::new(Mutex::new("default".to_string()));

        let worker_handle = std::thread::Builder::new()
            .name("anvil-runtime-bridge".to_string())
            .spawn(move || {
                rt.block_on(async move {
                    let sse_sub = match spawn_frontier_subscriber(
                        client.clone(),
                        None,
                        SseBackoffConfig::default(),
                    ) {
                        Ok(sub) => Some(sub),
                        Err(err) => {
                            let _ = events_tx.send(RuntimeEvent::Error(err.to_string())).await;
                            None
                        }
                    };

                    // Forward SSE updates and trigger lightweight refreshes without blocking UI.
                    let sse_task = if let Some(mut sub) = sse_sub {
                        let events_fwd = events_tx.clone();
                        let client_sse = client.clone();
                        let active_repo_sse = Arc::clone(&active_repo);
                        let active_prd_sse = Arc::clone(&active_prd);
                        Some(tokio::spawn(async move {
                            while let Some(update) = sub.receiver.recv().await {
                                let should_refresh = matches!(
                                    update,
                                    FrontierUpdate::Hello(_) | FrontierUpdate::Event(_)
                                );
                                if events_fwd.send(RuntimeEvent::Frontier(update)).await.is_err() {
                                    break;
                                }
                                if should_refresh {
                                    let repo = active_repo_sse.lock().ok().and_then(|g| g.clone());
                                    let prd = active_prd_sse
                                        .lock()
                                        .map(|g| g.clone())
                                        .unwrap_or_else(|_| "default".to_string());
                                    if let Ok(inbox) = client_sse.get_inbox().await {
                                        let _ = events_fwd.send(RuntimeEvent::InboxLoaded(inbox)).await;
                                    }
                                    if let Some(repo_id) = repo {
                                        if let Ok(snap) = client_sse.get_repository_snapshot(&repo_id).await {
                                            let _ = events_fwd
                                                .send(RuntimeEvent::SnapshotLoaded(snap))
                                                .await;
                                        }
                                        if let Ok(prd_doc) = client_sse.get_prd_document(&repo_id, &prd).await {
                                            let _ = events_fwd.send(RuntimeEvent::PrdLoaded(prd_doc)).await;
                                        }
                                    }
                                }
                            }
                            sub.shutdown().await;
                        }))
                    } else {
                        None
                    };

                    // Initial non-blocking bootstrap load.
                    bootstrap_initial(&client, &events_tx, &active_repo, &active_prd).await;

                    while let Some(cmd) = cmd_rx.recv().await {
                        match cmd {
                            RuntimeCommand::Shutdown => break,
                            RuntimeCommand::RefreshInbox => {
                                match client.get_inbox().await {
                                    Ok(inbox) => {
                                        let _ = events_tx.send(RuntimeEvent::InboxLoaded(inbox)).await;
                                    }
                                    Err(err) => {
                                        let _ = events_tx.send(RuntimeEvent::Error(err.to_string())).await;
                                    }
                                }
                            }
                            RuntimeCommand::RefreshAll {
                                repository_id,
                                prd_id,
                            } => {
                                if let Ok(mut g) = active_prd.lock() {
                                    *g = prd_id.clone();
                                }
                                if let Some(repo) = repository_id {
                                    if let Ok(mut g) = active_repo.lock() {
                                        *g = Some(repo.clone());
                                    }
                                    fetch_repo_bundle(&client, &events_tx, &repo, &prd_id).await;
                                } else {
                                    bootstrap_initial(&client, &events_tx, &active_repo, &active_prd).await;
                                }
                            }
                            RuntimeCommand::SelectRepository {
                                repository_id,
                                prd_id,
                            } => {
                                if let Ok(mut g) = active_repo.lock() {
                                    *g = Some(repository_id.clone());
                                }
                                if let Ok(mut g) = active_prd.lock() {
                                    *g = prd_id.clone();
                                }
                                fetch_repo_bundle(&client, &events_tx, &repository_id, &prd_id).await;
                            }
                            RuntimeCommand::LoadPrd {
                                repository_id,
                                prd_id,
                            } => {
                                if let Ok(mut g) = active_prd.lock() {
                                    *g = prd_id.clone();
                                }
                                match client.get_prd_document(&repository_id, &prd_id).await {
                                    Ok(doc) => {
                                        let _ = events_tx.send(RuntimeEvent::PrdLoaded(doc)).await;
                                    }
                                    Err(err) => {
                                        let _ = events_tx.send(RuntimeEvent::Error(err.to_string())).await;
                                    }
                                }
                            }
                            RuntimeCommand::LoadBundles {
                                repository_id,
                                prd_id,
                            } => {
                                match client.list_bundles(&repository_id, prd_id.as_deref(), None).await {
                                    Ok(b) => {
                                        let _ = events_tx.send(RuntimeEvent::BundlesLoaded(b)).await;
                                    }
                                    Err(err) => {
                                        let _ = events_tx.send(RuntimeEvent::Error(err.to_string())).await;
                                    }
                                }
                            }
                        }
                    }

                    events_tx.close();
                    if let Some(handle) = sse_task {
                        handle.abort();
                    }
                });
            })
            .map_err(|e| AnvilClientError::Sse(format!("failed spawning bridge thread: {e}")))?;

        Ok(Self {
            cmd_tx,
            events_rx,
            worker_handle: Some(worker_handle),
            client_base_url,
        })
    }

    pub fn base_url(&self) -> &str {
        &self.client_base_url
    }

    pub fn send(&self, cmd: RuntimeCommand) {
        let _ = self.cmd_tx.send(cmd);
    }

    pub fn shutdown(mut self) {
        let _ = self.cmd_tx.send(RuntimeCommand::Shutdown);
        if let Some(handle) = self.worker_handle.take() {
            let _ = handle.join();
        }
    }
}

impl Drop for AnvilRuntimeBridge {
    fn drop(&mut self) {
        let _ = self.cmd_tx.send(RuntimeCommand::Shutdown);
        if let Some(handle) = self.worker_handle.take() {
            let _ = handle.join();
        }
    }
}

async fn bootstrap_initial(
    client: &AnvilClient,
    events_tx: &async_channel::Sender<RuntimeEvent>,
    active_repo: &Arc<Mutex<Option<String>>>,
    active_prd: &Arc<Mutex<String>>,
) {
    match client.get_catalog().await {
        Ok(catalog) => {
            let selected = catalog.repositories.first().map(|r| r.id.clone());
            if let Ok(mut g) = active_repo.lock()
                && g.is_none()
            {
                *g = selected.clone();
            }
            let _ = events_tx.send(RuntimeEvent::CatalogLoaded(catalog)).await;
            let prd = active_prd
                .lock()
                .map(|g| g.clone())
                .unwrap_or_else(|_| "default".to_string());
            if let Some(repo_id) = active_repo.lock().ok().and_then(|g| g.clone()) {
                fetch_repo_bundle(client, events_tx, &repo_id, &prd).await;
            }
        }
        Err(err) => {
            let _ = events_tx.send(RuntimeEvent::Error(err.to_string())).await;
        }
    }

    if let Ok(inbox) = client.get_inbox().await {
        let _ = events_tx.send(RuntimeEvent::InboxLoaded(inbox)).await;
    }
}

async fn fetch_repo_bundle(
    client: &AnvilClient,
    events_tx: &async_channel::Sender<RuntimeEvent>,
    repo_id: &str,
    prd_id: &str,
) {
    match client.get_repository_snapshot(repo_id).await {
        Ok(snap) => {
            let _ = events_tx.send(RuntimeEvent::SnapshotLoaded(snap)).await;
        }
        Err(err) => {
            let _ = events_tx.send(RuntimeEvent::Error(err.to_string())).await;
        }
    }
    match client.get_prd_document(repo_id, prd_id).await {
        Ok(prd) => {
            let _ = events_tx.send(RuntimeEvent::PrdLoaded(prd)).await;
        }
        Err(err) => {
            let _ = events_tx.send(RuntimeEvent::Error(err.to_string())).await;
        }
    }
    match client.list_bundles(repo_id, Some(prd_id), None).await {
        Ok(bundles) => {
            let _ = events_tx.send(RuntimeEvent::BundlesLoaded(bundles)).await;
        }
        Err(err) => {
            let _ = events_tx.send(RuntimeEvent::Error(err.to_string())).await;
        }
    }
}
