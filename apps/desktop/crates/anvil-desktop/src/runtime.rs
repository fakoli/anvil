//! Off-render-thread Tokio runtime bridge feeding GPUI `Entity<AppState>` via channels.

use crate::cas_modal::CasPreviewTarget;
use crate::editor::{DraftKey, DraftStore, PrdDraft, TaskDraft};
use anvil_client::{
    ActionConfirmation, AnvilClient, AnvilClientConfig, AnvilClientError, BundlesResponseV2,
    CatalogResponseV2, ClaimRenewConfirmRequestV2, ClaimRenewPreviewRequestV2, CloseResolution,
    ConfirmTaskActionOutcomeV2, ConflictsResponseV2, ExecutionConfirmation,
    ExecutionPreviewRequest, ExecutionStatusResponseV2, FrontierSubscription, FrontierUpdate,
    GlobalSettingsResponseV2, HarnessesResponseV2, InboxResponseV2, MergeCheckResponseV2,
    MetadataPreviewRequest, PrdActionConfirmRequestV2, PrdActionPreviewRequestV2,
    PrdDocumentResponseV2, PrdReviseRequestV2, PreviewResponseV2, RepositorySnapshotResponseV2,
    SettingsConfirmRequestV2, SettingsPreviewResponseV2, SettingsUpdateOutcomeV2,
    SettingsUpdatePreviewRequestV2, SseBackoffConfig, TaskActionPreviewRequestV2,
    TaskInspectionResponseV2, TaskReviseRequestV2, spawn_frontier_subscriber,
};
use serde_json::Value;
use std::sync::{Arc, Mutex};
use tokio::sync::{mpsc, watch};

#[derive(Debug, Clone)]
pub enum RuntimeCommand {
    RefreshAll {
        repository_id: Option<String>,
        prd_id: String,
        task_id: Option<String>,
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
    LoadConflicts {
        repository_id: String,
        prd_id: Option<String>,
    },
    LoadMergeCheck {
        repository_id: String,
        prd_id: String,
        task_id: String,
    },
    LoadTaskInspection {
        repository_id: String,
        prd_id: String,
        task_id: String,
    },
    SaveTaskDraft(TaskDraft),
    SavePrdDraft(PrdDraft),
    DiscardDraft(DraftKey),
    ReviseTask {
        repository_id: String,
        prd_id: String,
        task_id: String,
        request: TaskReviseRequestV2,
    },
    RevisePrd {
        repository_id: String,
        prd_id: String,
        request: PrdReviseRequestV2,
    },
    RequestCasPreview(CasPreviewTarget),
    ConfirmCas {
        target: CasPreviewTarget,
        preview_id: String,
        reason: Option<String>,
        resolution: Option<CloseResolution>,
        duplicate_of: Option<String>,
    },
    LoadSettings,
    PreviewSettingsUpdate(Box<SettingsUpdatePreviewRequestV2>),
    ConfirmSettingsUpdate {
        preview_id: String,
    },
    SwitchHost(AnvilClientConfig),
    Shutdown,
}

#[derive(Debug, Clone)]
pub enum RuntimeEvent {
    CatalogLoaded(CatalogResponseV2),
    InboxLoaded(InboxResponseV2),
    SnapshotLoaded(RepositorySnapshotResponseV2),
    PrdLoaded(PrdDocumentResponseV2),
    BundlesLoaded(BundlesResponseV2),
    ConflictsLoaded(ConflictsResponseV2),
    MergeCheckLoaded(MergeCheckResponseV2),
    TaskInspectionLoaded(TaskInspectionResponseV2),
    TaskDraftRestored(TaskDraft),
    PrdDraftRestored(PrdDraft),
    TaskRevised(TaskInspectionResponseV2),
    PrdRevised(PrdDocumentResponseV2),
    TaskRevisionConflict {
        repository_id: String,
        prd_id: String,
        task_id: String,
        message: String,
    },
    TaskRevisionFailed {
        repository_id: String,
        prd_id: String,
        task_id: String,
        message: String,
    },
    PrdRevisionConflict {
        repository_id: String,
        prd_id: String,
        message: String,
    },
    PrdRevisionFailed {
        repository_id: String,
        prd_id: String,
        message: String,
    },
    CasPreviewLoaded {
        target: CasPreviewTarget,
        preview: PreviewResponseV2,
    },
    CasExecutionPreviewLoaded {
        target: CasPreviewTarget,
        preview: anvil_client::ExecutionPreviewResponseV2,
    },
    CasActionConfirmed {
        target: CasPreviewTarget,
        message: String,
    },
    ExecutionStatusUpdated(ExecutionStatusResponseV2),
    CasOutcomeUnknown {
        preview_id: String,
        message: String,
    },
    CasActionError {
        target: Option<CasPreviewTarget>,
        preview_id: Option<String>,
        is_conflict: bool,
        message: String,
    },
    SettingsLoaded {
        settings: Box<GlobalSettingsResponseV2>,
        harnesses: HarnessesResponseV2,
    },
    SettingsPreviewLoaded(SettingsPreviewResponseV2),
    SettingsConfirmed {
        outcome: Box<SettingsUpdateOutcomeV2>,
        harnesses: Option<HarnessesResponseV2>,
    },
    SettingsError {
        is_conflict: bool,
        message: String,
    },
    Frontier(FrontierUpdate),
    HostSwitched {
        base_url: String,
    },
    HostSwitchFailed {
        base_url: String,
        message: String,
    },
    Error(String),
}

/// Owns the background Tokio runtime + SSE subscriber + `DraftStore` so GPUI stays non-blocking.
pub struct AnvilRuntimeBridge {
    cmd_tx: mpsc::UnboundedSender<RuntimeCommand>,
    shutdown_tx: watch::Sender<bool>,
    pub events_rx: async_channel::Receiver<RuntimeEvent>,
    worker_handle: Option<std::thread::JoinHandle<()>>,
    client_base_url: Arc<Mutex<String>>,
}

impl AnvilRuntimeBridge {
    pub fn start(config: AnvilClientConfig) -> Result<Self, AnvilClientError> {
        Self::start_with_drafts(config, DraftStore::new(DraftStore::default_os_dir()))
    }

    pub fn start_with_drafts(
        config: AnvilClientConfig,
        draft_store: DraftStore,
    ) -> Result<Self, AnvilClientError> {
        let mut client = AnvilClient::new(config)?;
        let client_base_url = Arc::new(Mutex::new(client.base_url().to_string()));
        let worker_base_url = Arc::clone(&client_base_url);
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
        let active_task: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(None));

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
                            _ = bootstrap_initial(
                                &client,
                                &events_tx,
                                &active_repo,
                                &active_prd,
                                &active_task,
                                &draft_store,
                                &mut boot_shutdown,
                            ) => {}
                        }
                    }

                    loop {
                        if *shutdown_rx.borrow() {
                            break;
                        }

                        enum WorkerWakeup {
                            Cmd(Option<Box<RuntimeCommand>>),
                            Sse(Option<FrontierUpdate>),
                        }

                        let wakeup = tokio::select! {
                            changed = shutdown_rx.changed() => {
                                if changed.is_err() || *shutdown_rx.borrow() {
                                    break;
                                }
                                continue;
                            }
                            cmd = cmd_rx.recv() => WorkerWakeup::Cmd(cmd.map(Box::new)),
                            upd = recv_next_frontier(&mut sse_sub) => WorkerWakeup::Sse(upd),
                        };

                        let mut step_shutdown = shutdown_rx.clone();
                        let step_fut = async {
                            match wakeup {
                                WorkerWakeup::Cmd(None) => return true,
                                WorkerWakeup::Cmd(Some(cmd)) => {
                                    if let RuntimeCommand::SwitchHost(new_config) = *cmd {
                                        if handle_switch_host(
                                            new_config,
                                            &mut client,
                                            &mut sse_sub,
                                            &events_tx,
                                            &active_repo,
                                            &active_prd,
                                            &active_task,
                                            &draft_store,
                                            &worker_base_url,
                                            &mut step_shutdown,
                                        )
                                        .await
                                        {
                                            return true;
                                        }
                                    } else if handle_command(
                                        *cmd,
                                        &client,
                                        &events_tx,
                                        &active_repo,
                                        &active_prd,
                                        &active_task,
                                        &draft_store,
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
                                        let task_id =
                                            active_task.lock().ok().and_then(|g| g.clone());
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
                                            let resolved = fetch_repo_bundle(
                                                &client,
                                                &events_tx,
                                                &repo_id,
                                                &requested_prd,
                                                &active_prd,
                                                &draft_store,
                                                &mut step_shutdown,
                                            )
                                            .await;
                                            if let (Some(prd_id), Some(tid)) =
                                                (resolved, task_id)
                                            {
                                                fetch_task_inspection(
                                                    &client,
                                                    &events_tx,
                                                    &repo_id,
                                                    &prd_id,
                                                    &tid,
                                                    &draft_store,
                                                    &mut step_shutdown,
                                                )
                                                .await;
                                            }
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

    pub fn base_url(&self) -> String {
        self.client_base_url
            .lock()
            .map(|g| g.clone())
            .unwrap_or_default()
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

#[allow(clippy::too_many_arguments)]
async fn handle_switch_host(
    new_config: AnvilClientConfig,
    client: &mut AnvilClient,
    sse_sub: &mut Option<FrontierSubscription>,
    events_tx: &async_channel::Sender<RuntimeEvent>,
    active_repo: &Arc<Mutex<Option<String>>>,
    active_prd: &Arc<Mutex<String>>,
    active_task: &Arc<Mutex<Option<String>>>,
    draft_store: &DraftStore,
    worker_base_url: &Arc<Mutex<String>>,
    shutdown: &mut watch::Receiver<bool>,
) -> bool {
    let attempted_url = new_config.base_url.clone();
    let new_client = match AnvilClient::new(new_config) {
        Ok(c) => c,
        Err(err) => {
            let _ = send_event(
                events_tx,
                RuntimeEvent::HostSwitchFailed {
                    base_url: attempted_url,
                    message: err.to_string(),
                },
                shutdown,
            )
            .await;
            return false;
        }
    };

    if let Some(sub) = sse_sub.take() {
        sub.shutdown().await;
    }

    *client = new_client;
    let new_base_url = client.base_url().to_string();
    if let Ok(mut g) = worker_base_url.lock() {
        *g = new_base_url.clone();
    }
    if let Ok(mut g) = active_repo.lock() {
        *g = None;
    }
    if let Ok(mut g) = active_prd.lock() {
        *g = "default".to_string();
    }
    if let Ok(mut g) = active_task.lock() {
        *g = None;
    }

    if !send_event(
        events_tx,
        RuntimeEvent::HostSwitched {
            base_url: new_base_url,
        },
        shutdown,
    )
    .await
    {
        return true;
    }

    *sse_sub = match spawn_frontier_subscriber(client.clone(), None, SseBackoffConfig::default()) {
        Ok(sub) => Some(sub),
        Err(err) => {
            let _ = send_event(events_tx, RuntimeEvent::Error(err.to_string()), shutdown).await;
            None
        }
    };

    bootstrap_initial(
        client,
        events_tx,
        active_repo,
        active_prd,
        active_task,
        draft_store,
        shutdown,
    )
    .await;
    false
}

#[allow(clippy::too_many_arguments)]
async fn handle_command(
    cmd: RuntimeCommand,
    client: &AnvilClient,
    events_tx: &async_channel::Sender<RuntimeEvent>,
    active_repo: &Arc<Mutex<Option<String>>>,
    active_prd: &Arc<Mutex<String>>,
    active_task: &Arc<Mutex<Option<String>>>,
    draft_store: &DraftStore,
    shutdown: &mut watch::Receiver<bool>,
) -> bool {
    match cmd {
        RuntimeCommand::SwitchHost(_) => {}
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
            task_id,
        } => {
            if let Ok(mut g) = active_prd.lock() {
                *g = prd_id.clone();
            }
            if let Ok(mut g) = active_task.lock() {
                *g = task_id.clone();
            }
            if let Some(repo) = repository_id {
                if let Ok(mut g) = active_repo.lock() {
                    *g = Some(repo.clone());
                }
                let resolved = fetch_repo_bundle(
                    client,
                    events_tx,
                    &repo,
                    &prd_id,
                    active_prd,
                    draft_store,
                    shutdown,
                )
                .await;
                if let (Some(resolved_prd), Some(tid)) = (resolved, task_id) {
                    fetch_task_inspection(
                        client,
                        events_tx,
                        &repo,
                        &resolved_prd,
                        &tid,
                        draft_store,
                        shutdown,
                    )
                    .await;
                }
                match client.get_inbox().await {
                    Ok(inbox) => {
                        let _ =
                            send_event(events_tx, RuntimeEvent::InboxLoaded(inbox), shutdown).await;
                    }
                    Err(err) => {
                        let _ = send_event(events_tx, RuntimeEvent::Error(err.to_string()), shutdown)
                            .await;
                    }
                }
            } else {
                bootstrap_initial(
                    client,
                    events_tx,
                    active_repo,
                    active_prd,
                    active_task,
                    draft_store,
                    shutdown,
                )
                .await;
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
            if let Ok(mut g) = active_task.lock() {
                *g = None;
            }
            fetch_repo_bundle(
                client,
                events_tx,
                &repository_id,
                &prd_id,
                active_prd,
                draft_store,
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
            if let Ok(mut g) = active_task.lock() {
                *g = None;
            }
            fetch_prd_document(client, events_tx, &repository_id, &prd_id, draft_store, shutdown)
                .await;
        }
        RuntimeCommand::LoadBundles {
            repository_id,
            prd_id,
        } => match client
            .list_bundles(&repository_id, prd_id.as_deref(), None)
            .await
        {
            Ok(b) => {
                let _ = send_event(events_tx, RuntimeEvent::BundlesLoaded(b), shutdown).await;
            }
            Err(err) => {
                let _ = send_event(events_tx, RuntimeEvent::Error(err.to_string()), shutdown).await;
            }
        },
        RuntimeCommand::LoadConflicts {
            repository_id,
            prd_id,
        } => match client.get_conflicts(&repository_id, prd_id.as_deref()).await {
            Ok(c) => {
                let _ = send_event(events_tx, RuntimeEvent::ConflictsLoaded(c), shutdown).await;
            }
            Err(err) => {
                let _ = send_event(events_tx, RuntimeEvent::Error(err.to_string()), shutdown).await;
            }
        },
        RuntimeCommand::LoadMergeCheck {
            repository_id,
            prd_id,
            task_id,
        } => match client
            .get_merge_check(&repository_id, &prd_id, &task_id)
            .await
        {
            Ok(mc) => {
                let _ = send_event(events_tx, RuntimeEvent::MergeCheckLoaded(mc), shutdown).await;
            }
            Err(err) => {
                let _ = send_event(events_tx, RuntimeEvent::Error(err.to_string()), shutdown).await;
            }
        },
        RuntimeCommand::LoadTaskInspection {
            repository_id,
            prd_id,
            task_id,
        } => {
            if let Ok(mut g) = active_repo.lock() {
                *g = Some(repository_id.clone());
            }
            if let Ok(mut g) = active_prd.lock() {
                *g = prd_id.clone();
            }
            if let Ok(mut g) = active_task.lock() {
                *g = Some(task_id.clone());
            }
            fetch_task_inspection(
                client,
                events_tx,
                &repository_id,
                &prd_id,
                &task_id,
                draft_store,
                shutdown,
            )
            .await;
        }
        RuntimeCommand::SaveTaskDraft(draft) => {
            if let Err(err) = draft_store.save_task_draft(&draft) {
                let _ = send_event(events_tx, RuntimeEvent::Error(err), shutdown).await;
            }
        }
        RuntimeCommand::SavePrdDraft(draft) => {
            if let Err(err) = draft_store.save_prd_draft(&draft) {
                let _ = send_event(events_tx, RuntimeEvent::Error(err), shutdown).await;
            }
        }
        RuntimeCommand::DiscardDraft(key) => {
            if let Err(err) = draft_store.delete(&key) {
                let _ = send_event(events_tx, RuntimeEvent::Error(err), shutdown).await;
            }
        }
        RuntimeCommand::ReviseTask {
            repository_id,
            prd_id,
            task_id,
            request,
        } => match client
            .revise_task(&repository_id, &prd_id, &task_id, &request)
            .await
        {
            Ok(insp) => {
                let _ = draft_store.delete(&DraftKey::Task {
                    repository_id: repository_id.clone(),
                    prd_id: prd_id.clone(),
                    task_id: task_id.clone(),
                });
                let _ = send_event(events_tx, RuntimeEvent::TaskRevised(insp), shutdown).await;
                if let Ok(snap) = client.get_repository_snapshot(&repository_id).await {
                    let _ = send_event(events_tx, RuntimeEvent::SnapshotLoaded(snap), shutdown)
                        .await;
                }
            }
            Err(err) if err.is_conflict() => {
                let _ = send_event(
                    events_tx,
                    RuntimeEvent::TaskRevisionConflict {
                        repository_id: repository_id.clone(),
                        prd_id: prd_id.clone(),
                        task_id: task_id.clone(),
                        message: err.to_string(),
                    },
                    shutdown,
                )
                .await;
                fetch_task_inspection(
                    client,
                    events_tx,
                    &repository_id,
                    &prd_id,
                    &task_id,
                    draft_store,
                    shutdown,
                )
                .await;
            }
            Err(err) => {
                let _ = send_event(
                    events_tx,
                    RuntimeEvent::TaskRevisionFailed {
                        repository_id,
                        prd_id,
                        task_id,
                        message: err.to_string(),
                    },
                    shutdown,
                )
                .await;
            }
        },
        RuntimeCommand::RevisePrd {
            repository_id,
            prd_id,
            request,
        } => match client.revise_prd(&repository_id, &prd_id, &request).await {
            Ok(doc) => {
                let _ = draft_store.delete(&DraftKey::Prd {
                    repository_id: repository_id.clone(),
                    prd_id: prd_id.clone(),
                });
                let _ = send_event(events_tx, RuntimeEvent::PrdRevised(doc), shutdown).await;
                if let Ok(snap) = client.get_repository_snapshot(&repository_id).await {
                    let _ = send_event(events_tx, RuntimeEvent::SnapshotLoaded(snap), shutdown)
                        .await;
                }
            }
            Err(err) if err.is_conflict() => {
                let _ = send_event(
                    events_tx,
                    RuntimeEvent::PrdRevisionConflict {
                        repository_id: repository_id.clone(),
                        prd_id: prd_id.clone(),
                        message: err.to_string(),
                    },
                    shutdown,
                )
                .await;
                fetch_prd_document(client, events_tx, &repository_id, &prd_id, draft_store, shutdown)
                    .await;
            }
            Err(err) => {
                let _ = send_event(
                    events_tx,
                    RuntimeEvent::PrdRevisionFailed {
                        repository_id,
                        prd_id,
                        message: err.to_string(),
                    },
                    shutdown,
                )
                .await;
            }
        },
        RuntimeCommand::RequestCasPreview(target) => {
            handle_cas_preview(target, client, events_tx, shutdown).await;
        }
        RuntimeCommand::ConfirmCas {
            target,
            preview_id,
            reason,
            resolution,
            duplicate_of,
        } => {
            handle_cas_confirm(
                target,
                preview_id,
                reason,
                resolution,
                duplicate_of,
                client,
                events_tx,
                active_prd,
                draft_store,
                shutdown,
            )
            .await;
        }
        RuntimeCommand::LoadSettings => {
            let (set_res, har_res) = tokio::join!(client.get_settings(), client.get_harnesses());
            match (set_res, har_res) {
                (Ok(settings), Ok(harnesses)) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::SettingsLoaded {
                            settings: Box::new(settings),
                            harnesses,
                        },
                        shutdown,
                    )
                    .await;
                }
                (Err(err), _) | (_, Err(err)) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::SettingsError {
                            is_conflict: err.is_conflict(),
                            message: err.to_string(),
                        },
                        shutdown,
                    )
                    .await;
                }
            }
        }
        RuntimeCommand::PreviewSettingsUpdate(req) => {
            match client.preview_settings_update(&req).await {
                Ok(preview) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::SettingsPreviewLoaded(preview),
                        shutdown,
                    )
                    .await;
                }
                Err(err) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::SettingsError {
                            is_conflict: err.is_conflict(),
                            message: err.to_string(),
                        },
                        shutdown,
                    )
                    .await;
                }
            }
        }
        RuntimeCommand::ConfirmSettingsUpdate { preview_id } => {
            let req = SettingsConfirmRequestV2 {
                preview_id,
                confirmed: true,
            };
            match client.confirm_settings_update(&req).await {
                Ok(outcome) => {
                    let harnesses = client.get_harnesses().await.ok();
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::SettingsConfirmed {
                            outcome: Box::new(outcome),
                            harnesses,
                        },
                        shutdown,
                    )
                    .await;
                }
                Err(err) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::SettingsError {
                            is_conflict: err.is_conflict(),
                            message: err.to_string(),
                        },
                        shutdown,
                    )
                    .await;
                }
            }
        }
    }
    false
}

async fn handle_cas_preview(
    target: CasPreviewTarget,
    client: &AnvilClient,
    events_tx: &async_channel::Sender<RuntimeEvent>,
    shutdown: &mut watch::Receiver<bool>,
) {
    match target.clone() {
        CasPreviewTarget::TaskAction {
            repository_id,
            prd_id,
            task_id,
            action,
            task_version,
        } => {
            let req = TaskActionPreviewRequestV2 {
                action,
                task_version,
                snapshot_digest: None,
            };
            match client
                .preview_task_action(&repository_id, &prd_id, &task_id, &req)
                .await
            {
                Ok(preview) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasPreviewLoaded { target, preview },
                        shutdown,
                    )
                    .await;
                }
                Err(err) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionError {
                            target: Some(target),
                            preview_id: None,
                            is_conflict: err.is_conflict(),
                            message: err.to_string(),
                        },
                        shutdown,
                    )
                    .await;
                }
            }
        }
        CasPreviewTarget::PrdAction {
            repository_id,
            prd_id,
            action,
            expected_revision,
            decision_id,
            resolution,
        } => {
            let req = PrdActionPreviewRequestV2 {
                action,
                expected_revision,
                expected_status: None,
                decision_id,
                resolution,
                notes: None,
            };
            match client
                .preview_prd_action(&repository_id, &prd_id, &req)
                .await
            {
                Ok(preview) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasPreviewLoaded { target, preview },
                        shutdown,
                    )
                    .await;
                }
                Err(err) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionError {
                            target: Some(target),
                            preview_id: None,
                            is_conflict: err.is_conflict(),
                            message: err.to_string(),
                        },
                        shutdown,
                    )
                    .await;
                }
            }
        }
        CasPreviewTarget::Execution {
            repository_id,
            prd_id,
            task_id,
            operation,
            task_version,
            prior_inspection_id,
        } => {
            let req = ExecutionPreviewRequest {
                operation,
                prd_id,
                task_id,
                task_version,
                prior_inspection_id,
                options: None,
                wall_seconds: None,
            };
            match client.preview_execution(&repository_id, &req).await {
                Ok(preview) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasExecutionPreviewLoaded { target, preview },
                        shutdown,
                    )
                    .await;
                }
                Err(err) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionError {
                            target: Some(target),
                            preview_id: None,
                            is_conflict: err.is_conflict(),
                            message: err.to_string(),
                        },
                        shutdown,
                    )
                    .await;
                }
            }
        }
        CasPreviewTarget::ExecutionMetadata { repository_id } => {
            let req = MetadataPreviewRequest {
                provider: None,
                model: None,
            };
            match client.preview_execution_metadata(&repository_id, &req).await {
                Ok(preview) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasExecutionPreviewLoaded { target, preview },
                        shutdown,
                    )
                    .await;
                }
                Err(err) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionError {
                            target: Some(target),
                            preview_id: None,
                            is_conflict: err.is_conflict(),
                            message: err.to_string(),
                        },
                        shutdown,
                    )
                    .await;
                }
            }
        }
        CasPreviewTarget::ClaimRenew {
            repository_id,
            prd_id,
            task_id,
            claim_id,
            lease_minutes,
        } => {
            let req = ClaimRenewPreviewRequestV2 {
                claim_id,
                lease_minutes: lease_minutes.map(|m| m as f64),
            };
            match client
                .preview_claim_renew(&repository_id, &prd_id, &task_id, &req)
                .await
            {
                Ok(preview) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasPreviewLoaded { target, preview },
                        shutdown,
                    )
                    .await;
                }
                Err(err) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionError {
                            target: Some(target),
                            preview_id: None,
                            is_conflict: err.is_conflict(),
                            message: err.to_string(),
                        },
                        shutdown,
                    )
                    .await;
                }
            }
        }
    }
}

#[allow(clippy::too_many_arguments)]
async fn handle_cas_confirm(
    target: CasPreviewTarget,
    preview_id: String,
    reason: Option<String>,
    resolution: Option<CloseResolution>,
    duplicate_of: Option<String>,
    client: &AnvilClient,
    events_tx: &async_channel::Sender<RuntimeEvent>,
    active_prd: &Arc<Mutex<String>>,
    draft_store: &DraftStore,
    shutdown: &mut watch::Receiver<bool>,
) {
    match target.clone() {
        CasPreviewTarget::TaskAction {
            repository_id,
            prd_id,
            task_id,
            ..
        } => {
            let req = ActionConfirmation {
                preview_id: preview_id.clone(),
                confirmed: true,
                reason,
                resolution,
                duplicate_of,
            };
            match client
                .confirm_task_action(&repository_id, &prd_id, &task_id, &req)
                .await
            {
                Ok(outcome) => {
                    let msg = match outcome {
                        ConfirmTaskActionOutcomeV2::Lock(lock) => {
                            format!("Task lock {:?} ok (claim {})", lock.action, lock.claim_id)
                        }
                        ConfirmTaskActionOutcomeV2::Action(_) => {
                            format!("Task {task_id} action confirmed")
                        }
                    };
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionConfirmed {
                            target,
                            message: msg,
                        },
                        shutdown,
                    )
                    .await;
                    fetch_repo_bundle(
                        client,
                        events_tx,
                        &repository_id,
                        &prd_id,
                        active_prd,
                        draft_store,
                        shutdown,
                    )
                    .await;
                    fetch_task_inspection(
                        client,
                        events_tx,
                        &repository_id,
                        &prd_id,
                        &task_id,
                        draft_store,
                        shutdown,
                    )
                    .await;
                    if let Ok(inbox) = client.get_inbox().await {
                        let _ =
                            send_event(events_tx, RuntimeEvent::InboxLoaded(inbox), shutdown).await;
                    }
                }
                Err(err) if err.is_outcome_unknown() => {
                    // Never auto-replay on outcome_unknown; surface and refresh read-only state.
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasOutcomeUnknown {
                            preview_id,
                            message: format!(
                                "HTTP 409 outcome_unknown: {err}. Canonical state refreshed; verify before acting."
                            ),
                        },
                        shutdown,
                    )
                    .await;
                    fetch_repo_bundle(
                        client,
                        events_tx,
                        &repository_id,
                        &prd_id,
                        active_prd,
                        draft_store,
                        shutdown,
                    )
                    .await;
                    fetch_task_inspection(
                        client,
                        events_tx,
                        &repository_id,
                        &prd_id,
                        &task_id,
                        draft_store,
                        shutdown,
                    )
                    .await;
                }
                Err(err) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionError {
                            target: Some(target),
                            preview_id: Some(preview_id),
                            is_conflict: err.is_conflict(),
                            message: err.to_string(),
                        },
                        shutdown,
                    )
                    .await;
                }
            }
        }
        CasPreviewTarget::PrdAction {
            repository_id,
            prd_id,
            resolution: preset_resolution,
            ..
        } => {
            let req = PrdActionConfirmRequestV2 {
                preview_id: preview_id.clone(),
                confirmed: true,
                notes: reason,
                resolution: preset_resolution,
            };
            match client
                .confirm_prd_action(&repository_id, &prd_id, &req)
                .await
            {
                Ok(doc) => {
                    let _ = send_event(events_tx, RuntimeEvent::PrdLoaded(doc), shutdown).await;
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionConfirmed {
                            target,
                            message: format!("PRD {prd_id} action confirmed"),
                        },
                        shutdown,
                    )
                    .await;
                    fetch_repo_bundle(
                        client,
                        events_tx,
                        &repository_id,
                        &prd_id,
                        active_prd,
                        draft_store,
                        shutdown,
                    )
                    .await;
                    if let Ok(inbox) = client.get_inbox().await {
                        let _ =
                            send_event(events_tx, RuntimeEvent::InboxLoaded(inbox), shutdown).await;
                    }
                }
                Err(err) if err.is_outcome_unknown() => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasOutcomeUnknown {
                            preview_id,
                            message: format!(
                                "HTTP 409 outcome_unknown: {err}. Refresh canonical PRD state before retrying."
                            ),
                        },
                        shutdown,
                    )
                    .await;
                    fetch_prd_document(
                        client,
                        events_tx,
                        &repository_id,
                        &prd_id,
                        draft_store,
                        shutdown,
                    )
                    .await;
                }
                Err(err) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionError {
                            target: Some(target),
                            preview_id: Some(preview_id),
                            is_conflict: err.is_conflict(),
                            message: err.to_string(),
                        },
                        shutdown,
                    )
                    .await;
                }
            }
        }
        CasPreviewTarget::Execution {
            repository_id, ..
        } => {
            let req = ExecutionConfirmation {
                preview_id: preview_id.clone(),
                confirmed: true,
            };
            match client.confirm_execution(&repository_id, &req).await {
                Ok(status) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::ExecutionStatusUpdated(status),
                        shutdown,
                    )
                    .await;
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionConfirmed {
                            target,
                            message: "Bounded execution dispatched".to_string(),
                        },
                        shutdown,
                    )
                    .await;
                }
                Err(err) if err.is_outcome_unknown() => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasOutcomeUnknown {
                            preview_id,
                            message: format!(
                                "HTTP 409 outcome_unknown: {err}. Refresh execution state before retrying."
                            ),
                        },
                        shutdown,
                    )
                    .await;
                }
                Err(err) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionError {
                            target: Some(target),
                            preview_id: Some(preview_id),
                            is_conflict: err.is_conflict(),
                            message: err.to_string(),
                        },
                        shutdown,
                    )
                    .await;
                }
            }
        }
        CasPreviewTarget::ExecutionMetadata { repository_id } => {
            let req = ExecutionConfirmation {
                preview_id: preview_id.clone(),
                confirmed: true,
            };
            match client
                .confirm_execution_metadata(&repository_id, &req)
                .await
            {
                Ok(status) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::ExecutionStatusUpdated(status),
                        shutdown,
                    )
                    .await;
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionConfirmed {
                            target,
                            message: "Execution capabilities refreshed".to_string(),
                        },
                        shutdown,
                    )
                    .await;
                }
                Err(err) if err.is_outcome_unknown() => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasOutcomeUnknown {
                            preview_id,
                            message: format!(
                                "HTTP 409 outcome_unknown: {err}. Refresh canonical state before retrying."
                            ),
                        },
                        shutdown,
                    )
                    .await;
                }
                Err(err) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionError {
                            target: Some(target),
                            preview_id: Some(preview_id),
                            is_conflict: err.is_conflict(),
                            message: err.to_string(),
                        },
                        shutdown,
                    )
                    .await;
                }
            }
        }
        CasPreviewTarget::ClaimRenew {
            repository_id,
            prd_id,
            task_id,
            ..
        } => {
            let req = ClaimRenewConfirmRequestV2 {
                preview_id: preview_id.clone(),
                confirmed: true,
            };
            match client
                .confirm_claim_renew(&repository_id, &prd_id, &task_id, &req)
                .await
            {
                Ok(outcome) => {
                    let msg = format!(
                        "Claim {} renewed ({}x · expires {})",
                        outcome.claim_id, outcome.renewal_count, outcome.lease_expires_at
                    );
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionConfirmed {
                            target,
                            message: msg,
                        },
                        shutdown,
                    )
                    .await;
                    fetch_repo_bundle(
                        client,
                        events_tx,
                        &repository_id,
                        &prd_id,
                        active_prd,
                        draft_store,
                        shutdown,
                    )
                    .await;
                    fetch_task_inspection(
                        client,
                        events_tx,
                        &repository_id,
                        &prd_id,
                        &task_id,
                        draft_store,
                        shutdown,
                    )
                    .await;
                    if let Ok(conflicts) = client.get_conflicts(&repository_id, Some(&prd_id)).await
                    {
                        let _ = send_event(
                            events_tx,
                            RuntimeEvent::ConflictsLoaded(conflicts),
                            shutdown,
                        )
                        .await;
                    }
                    if let Ok(inbox) = client.get_inbox().await {
                        let _ =
                            send_event(events_tx, RuntimeEvent::InboxLoaded(inbox), shutdown).await;
                    }
                }
                Err(err) if err.is_outcome_unknown() => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasOutcomeUnknown {
                            preview_id,
                            message: format!(
                                "HTTP 409 outcome_unknown: {err}. Refresh canonical state before retrying."
                            ),
                        },
                        shutdown,
                    )
                    .await;
                    fetch_repo_bundle(
                        client,
                        events_tx,
                        &repository_id,
                        &prd_id,
                        active_prd,
                        draft_store,
                        shutdown,
                    )
                    .await;
                    fetch_task_inspection(
                        client,
                        events_tx,
                        &repository_id,
                        &prd_id,
                        &task_id,
                        draft_store,
                        shutdown,
                    )
                    .await;
                }
                Err(err) => {
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionError {
                            target: Some(target),
                            preview_id: Some(preview_id),
                            is_conflict: err.is_conflict(),
                            message: err.to_string(),
                        },
                        shutdown,
                    )
                    .await;
                }
            }
        }
    }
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
    active_task: &Arc<Mutex<Option<String>>>,
    draft_store: &DraftStore,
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
                let resolved_prd = fetch_repo_bundle(
                    client,
                    events_tx,
                    &repo_id,
                    &prd,
                    active_prd,
                    draft_store,
                    shutdown,
                )
                .await;
                let task_id = active_task.lock().ok().and_then(|g| g.clone());
                if let (Some(pid), Some(tid)) = (resolved_prd, task_id) {
                    fetch_task_inspection(
                        client,
                        events_tx,
                        &repo_id,
                        &pid,
                        &tid,
                        draft_store,
                        shutdown,
                    )
                    .await;
                }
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

async fn fetch_prd_document(
    client: &AnvilClient,
    events_tx: &async_channel::Sender<RuntimeEvent>,
    repo_id: &str,
    prd_id: &str,
    draft_store: &DraftStore,
    shutdown: &mut watch::Receiver<bool>,
) {
    match client.get_prd_document(repo_id, prd_id).await {
        Ok(prd) => {
            let _ = send_event(events_tx, RuntimeEvent::PrdLoaded(prd), shutdown).await;
            if let Ok(Some(saved)) = draft_store.load_prd_draft(&DraftKey::Prd {
                repository_id: repo_id.to_string(),
                prd_id: prd_id.to_string(),
            }) {
                let _ = send_event(events_tx, RuntimeEvent::PrdDraftRestored(saved), shutdown).await;
            }
        }
        Err(err) => {
            let _ = send_event(events_tx, RuntimeEvent::Error(err.to_string()), shutdown).await;
        }
    }
}

async fn fetch_task_inspection(
    client: &AnvilClient,
    events_tx: &async_channel::Sender<RuntimeEvent>,
    repo_id: &str,
    prd_id: &str,
    task_id: &str,
    draft_store: &DraftStore,
    shutdown: &mut watch::Receiver<bool>,
) {
    match client.get_task_inspection(repo_id, prd_id, task_id).await {
        Ok(insp) => {
            let _ = send_event(
                events_tx,
                RuntimeEvent::TaskInspectionLoaded(insp),
                shutdown,
            )
            .await;
            if let Ok(Some(saved)) = draft_store.load_task_draft(&DraftKey::Task {
                repository_id: repo_id.to_string(),
                prd_id: prd_id.to_string(),
                task_id: task_id.to_string(),
            }) {
                let _ =
                    send_event(events_tx, RuntimeEvent::TaskDraftRestored(saved), shutdown).await;
            }
        }
        Err(err) => {
            let _ = send_event(events_tx, RuntimeEvent::Error(err.to_string()), shutdown).await;
        }
    }
}

async fn fetch_repo_bundle(
    client: &AnvilClient,
    events_tx: &async_channel::Sender<RuntimeEvent>,
    repo_id: &str,
    requested_prd: &str,
    active_prd: &Arc<Mutex<String>>,
    draft_store: &DraftStore,
    shutdown: &mut watch::Receiver<bool>,
) -> Option<String> {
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
        fetch_prd_document(client, events_tx, repo_id, prd_id, draft_store, shutdown).await;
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

    resolved_prd
}
