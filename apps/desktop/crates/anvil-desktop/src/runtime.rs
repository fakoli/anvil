//! Off-render-thread Tokio runtime bridge feeding GPUI `Entity<AppState>` via channels.

use anvil_client::{
    AnvilClient, AnvilClientConfig, AnvilClientError, BundlesResponseV2, CatalogResponseV2,
    FrontierSubscription, FrontierUpdate, InboxResponseV2, PrdDocumentResponseV2,
    RepositorySnapshotResponseV2, SseBackoffConfig, spawn_frontier_subscriber,
};
use serde_json::Value;
use std::sync::{Arc, Mutex};
use tokio::sync::{mpsc, watch};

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

/// Owns the background Tokio runtime + SSE subscriber so the GPUI UI thread stays non-blocking.
pub struct AnvilRuntimeBridge {
    cmd_tx: mpsc::UnboundedSender<RuntimeCommand>,
    shutdown_tx: watch::Sender<bool>,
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
        let (shutdown_tx, mut shutdown_rx) = watch::channel(false);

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
                    let mut sse_sub = match spawn_frontier_subscriber(
                        client.clone(),
                        None,
                        SseBackoffConfig::default(),
                    ) {
                        Ok(sub) => Some(sub),
                        Err(err) => {
                            let _ = send_event(
                                &events_tx,
                                RuntimeEvent::Error(err.to_string()),
                                &mut shutdown_rx,
                            )
                            .await;
                            None
                        }
                    };

                    // Initial bootstrap load preemptable by shutdown signal.
                    {
                        let mut boot_shutdown = shutdown_rx.clone();
                        tokio::select! {
                            changed = shutdown_rx.changed() => {
                                if changed.is_err() || *shutdown_rx.borrow() {
                                    events_tx.close();
                                    if let Some(sub) = sse_sub.take() {
                                        sub.shutdown().await;
                                    }
                                    return;
                                }
                            }
                            _ = bootstrap_initial(&client, &events_tx, &active_repo, &active_prd, &mut boot_shutdown) => {}
                        }
                    }

                    loop {
                        if *shutdown_rx.borrow() {
                            break;
                        }

                        enum WorkerWakeup {
                            Cmd(Option<RuntimeCommand>),
                            Sse(Option<FrontierUpdate>),
                        }

                        let wakeup = tokio::select! {
                            changed = shutdown_rx.changed() => {
                                if changed.is_err() || *shutdown_rx.borrow() {
                                    break;
                                }
                                continue;
                            }
                            cmd = cmd_rx.recv() => WorkerWakeup::Cmd(cmd),
                            upd = recv_next_frontier(&mut sse_sub) => WorkerWakeup::Sse(upd),
                        };

                        let mut step_shutdown = shutdown_rx.clone();
                        let step_fut = async {
                            match wakeup {
                                WorkerWakeup::Cmd(None) => return true,
                                WorkerWakeup::Cmd(Some(cmd)) => {
                                    if handle_command(
                                        cmd,
                                        &client,
                                        &events_tx,
                                        &active_repo,
                                        &active_prd,
                                        &mut step_shutdown,
                                    )
                                    .await
                                    {
                                        return true;
                                    }
                                }
                                WorkerWakeup::Sse(None) => {
                                    sse_sub = None;
                                }
                                WorkerWakeup::Sse(Some(update)) => {
                                    let should_refresh = matches!(
                                        update,
                                        FrontierUpdate::Hello(_) | FrontierUpdate::Event(_)
                                    );
                                    if !send_event(
                                        &events_tx,
                                        RuntimeEvent::Frontier(update),
                                        &mut step_shutdown,
                                    )
                                    .await
                                    {
                                        return true;
                                    }
                                    if should_refresh {
                                        let repo =
                                            active_repo.lock().ok().and_then(|g| g.clone());
                                        let requested_prd = active_prd
                                            .lock()
                                            .map(|g| g.clone())
                                            .unwrap_or_else(|_| "default".to_string());
                                        match client.get_inbox().await {
                                            Ok(inbox) => {
                                                let _ = send_event(
                                                    &events_tx,
                                                    RuntimeEvent::InboxLoaded(inbox),
                                                    &mut step_shutdown,
                                                )
                                                .await;
                                            }
                                            Err(err) => {
                                                let _ = send_event(
                                                    &events_tx,
                                                    RuntimeEvent::Error(err.to_string()),
                                                    &mut step_shutdown,
                                                )
                                                .await;
                                            }
                                        }
                                        if let Some(repo_id) = repo {
                                            fetch_repo_bundle(
                                                &client,
                                                &events_tx,
                                                &repo_id,
                                                &requested_prd,
                                                &active_prd,
                                                &mut step_shutdown,
                                            )
                                            .await;
                                        }
                                    }
                                }
                            }
                            false
                        };

                        let should_break = tokio::select! {
                            changed = shutdown_rx.changed() => {
                                changed.is_err() || *shutdown_rx.borrow()
                            }
                            res = step_fut => res,
                        };
                        if should_break {
                            break;
                        }
                    }

                    events_tx.close();
                    if let Some(sub) = sse_sub.take() {
                        sub.shutdown().await;
                    }
                });
            })
            .map_err(|e| AnvilClientError::Sse(format!("failed spawning bridge thread: {e}")))?;

        Ok(Self {
            cmd_tx,
            shutdown_tx,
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

    fn initiate_shutdown(&self) {
        let _ = self.shutdown_tx.send(true);
        let _ = self.cmd_tx.send(RuntimeCommand::Shutdown);
        self.events_rx.close();
    }

    /// Graceful deterministic shutdown joining the background worker thread.
    pub fn shutdown(mut self) {
        self.initiate_shutdown();
        if let Some(handle) = self.worker_handle.take() {
            let _ = handle.join();
        }
    }
}

impl Drop for AnvilRuntimeBridge {
    fn drop(&mut self) {
        // Signal shutdown and close channel without blocking the GPUI UI thread in join().
        self.initiate_shutdown();
        let _ = self.worker_handle.take();
    }
}

async fn recv_next_frontier(sub: &mut Option<FrontierSubscription>) -> Option<FrontierUpdate> {
    match sub.as_mut() {
        Some(s) => s.receiver.recv().await,
        None => std::future::pending().await,
    }
}

async fn handle_command(
    cmd: RuntimeCommand,
    client: &AnvilClient,
    events_tx: &async_channel::Sender<RuntimeEvent>,
    active_repo: &Arc<Mutex<Option<String>>>,
    active_prd: &Arc<Mutex<String>>,
    shutdown: &mut watch::Receiver<bool>,
) -> bool {
    match cmd {
        RuntimeCommand::Shutdown => return true,
        RuntimeCommand::RefreshInbox => match client.get_inbox().await {
            Ok(inbox) => {
                let _ = send_event(events_tx, RuntimeEvent::InboxLoaded(inbox), shutdown).await;
            }
            Err(err) => {
                let _ = send_event(events_tx, RuntimeEvent::Error(err.to_string()), shutdown).await;
            }
        },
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
                fetch_repo_bundle(client, events_tx, &repo, &prd_id, active_prd, shutdown).await;
                match client.get_inbox().await {
                    Ok(inbox) => {
                        let _ = send_event(events_tx, RuntimeEvent::InboxLoaded(inbox), shutdown).await;
                    }
                    Err(err) => {
                        let _ = send_event(events_tx, RuntimeEvent::Error(err.to_string()), shutdown).await;
                    }
                }
            } else {
                bootstrap_initial(client, events_tx, active_repo, active_prd, shutdown).await;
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
            fetch_repo_bundle(
                client,
                events_tx,
                &repository_id,
                &prd_id,
                active_prd,
                shutdown,
            )
            .await;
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
                    let _ = send_event(events_tx, RuntimeEvent::PrdLoaded(doc), shutdown).await;
                }
                Err(err) => {
                    let _ = send_event(events_tx, RuntimeEvent::Error(err.to_string()), shutdown).await;
                }
            }
        }
        RuntimeCommand::LoadBundles {
            repository_id,
            prd_id,
        } => {
            match client
                .list_bundles(&repository_id, prd_id.as_deref(), None)
                .await
            {
                Ok(b) => {
                    let _ = send_event(events_tx, RuntimeEvent::BundlesLoaded(b), shutdown).await;
                }
                Err(err) => {
                    let _ = send_event(events_tx, RuntimeEvent::Error(err.to_string()), shutdown).await;
                }
            }
        }
    }
    false
}

async fn send_event(
    tx: &async_channel::Sender<RuntimeEvent>,
    ev: RuntimeEvent,
    shutdown: &mut watch::Receiver<bool>,
) -> bool {
    if *shutdown.borrow() {
        return false;
    }
    let send_fut = tx.send(ev);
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

async fn bootstrap_initial(
    client: &AnvilClient,
    events_tx: &async_channel::Sender<RuntimeEvent>,
    active_repo: &Arc<Mutex<Option<String>>>,
    active_prd: &Arc<Mutex<String>>,
    shutdown: &mut watch::Receiver<bool>,
) {
    match client.get_catalog().await {
        Ok(catalog) => {
            let selected = catalog.repositories.first().map(|r| r.id.clone());
            if let Ok(mut g) = active_repo.lock()
                && g.is_none()
            {
                *g = selected.clone();
            }
            let _ = send_event(events_tx, RuntimeEvent::CatalogLoaded(catalog), shutdown).await;
            let prd = active_prd
                .lock()
                .map(|g| g.clone())
                .unwrap_or_else(|_| "default".to_string());
            if let Some(repo_id) = active_repo.lock().ok().and_then(|g| g.clone()) {
                fetch_repo_bundle(client, events_tx, &repo_id, &prd, active_prd, shutdown).await;
            }
        }
        Err(err) => {
            let _ = send_event(events_tx, RuntimeEvent::Error(err.to_string()), shutdown).await;
        }
    }

    if let Ok(inbox) = client.get_inbox().await {
        let _ = send_event(events_tx, RuntimeEvent::InboxLoaded(inbox), shutdown).await;
    }
}

fn extract_prd_ids_from_snapshot(snap: &RepositorySnapshotResponseV2) -> Vec<String> {
    let Some(prds) = snap
        .snapshot
        .get("payload")
        .and_then(|p| p.get("prds"))
        .and_then(Value::as_array)
        .or_else(|| snap.snapshot.get("prds").and_then(Value::as_array))
    else {
        return Vec::new();
    };
    prds.iter()
        .filter_map(|item| {
            item.get("ref")
                .and_then(|r| r.get("prd_id"))
                .and_then(Value::as_str)
                .or_else(|| item.get("prd_id").and_then(Value::as_str))
                .or_else(|| item.get("id").and_then(Value::as_str))
                .map(ToString::to_string)
        })
        .collect()
}

async fn fetch_repo_bundle(
    client: &AnvilClient,
    events_tx: &async_channel::Sender<RuntimeEvent>,
    repo_id: &str,
    requested_prd: &str,
    active_prd: &Arc<Mutex<String>>,
    shutdown: &mut watch::Receiver<bool>,
) {
    let resolved_prd = match client.get_repository_snapshot(repo_id).await {
        Ok(snap) => {
            let prd_ids = extract_prd_ids_from_snapshot(&snap);
            let chosen = if prd_ids.is_empty() {
                None
            } else if prd_ids.iter().any(|p| p == requested_prd) {
                Some(requested_prd.to_string())
            } else if prd_ids.iter().any(|p| p == "default") {
                Some("default".to_string())
            } else {
                Some(prd_ids[0].clone())
            };
            if let Some(ref p) = chosen
                && let Ok(mut g) = active_prd.lock()
            {
                *g = p.clone();
            }
            let _ = send_event(events_tx, RuntimeEvent::SnapshotLoaded(snap), shutdown).await;
            chosen
        }
        Err(err) => {
            let _ = send_event(events_tx, RuntimeEvent::Error(err.to_string()), shutdown).await;
            Some(requested_prd.to_string())
        }
    };

    if let Some(prd_id) = resolved_prd.as_deref() {
        match client.get_prd_document(repo_id, prd_id).await {
            Ok(prd) => {
                let _ = send_event(events_tx, RuntimeEvent::PrdLoaded(prd), shutdown).await;
            }
            Err(err) => {
                let _ = send_event(events_tx, RuntimeEvent::Error(err.to_string()), shutdown).await;
            }
        }
    }

    match client
        .list_bundles(repo_id, resolved_prd.as_deref(), None)
        .await
    {
        Ok(bundles) => {
            let _ = send_event(events_tx, RuntimeEvent::BundlesLoaded(bundles), shutdown).await;
        }
        Err(err) => {
            let _ = send_event(events_tx, RuntimeEvent::Error(err.to_string()), shutdown).await;
        }
    }
}
