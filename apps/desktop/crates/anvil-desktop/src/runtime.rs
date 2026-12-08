//! Off-render-thread Tokio runtime bridge feeding GPUI `Entity<AppState>` via channels.

use crate::cas_modal::CasPreviewTarget;
use crate::editor::{DraftKey, DraftStore, PrdDraft, TaskDraft};
use anvil_client::{
    ActionConfirmation, AnvilClient, AnvilClientConfig, AnvilClientError,
    BundleCheckpointConfirmRequestV2, BundleCheckpointOutcomeV2,
    BundleCheckpointPreviewRequestV2, BundleCreateConfirmRequestV2, BundleCreateOutcomeV2,
    BundleCreatePreviewRequestV2, BundlesResponseV2, CatalogResponseV2, ClaimRenewConfirmRequestV2,
    ClaimRenewPreviewRequestV2, CloseResolution, ConfirmTaskActionOutcomeV2, ConflictsResponseV2,
    ExecutionConfirmation, ExecutionPreviewRequest, ExecutionStatusResponseV2,
    FrontierSubscription, FrontierUpdate, GlobalSettingsResponseV2, HarnessesResponseV2,
    HostDiagnosticsResponseV2, InboxResponseV2, MergeCheckResponseV2, MetadataPreviewRequest, PlanConfirmRequestV2,
    PlanPreviewRequestV2, PrdActionConfirmRequestV2, PrdActionPreviewRequestV2,
    PrdCreateConfirmRequestV2, PrdCreatePreviewRequestV2, PrdDocumentResponseV2,
    PrdReviseRequestV2, PreviewResponseV2, RepositorySnapshotResponseV2,
    ReviewTasksConfirmRequestV2, ReviewTasksPreviewRequestV2, ScoreConfirmRequestV2,
    ScoreJobListResponseV2, ScoreJobStateV2, ScoreJobStatusV2, ScorePreviewRequestV2,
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
    LoadScoreJobs {
        repository_id: String,
    },
    LoadHostDiagnostics,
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
    ScoreJobsLoaded(ScoreJobListResponseV2),
    ScoreJobUpdated(ScoreJobStatusV2),
    PrdCreated(PrdDocumentResponseV2),
    BundleCreated(Box<BundleCreateOutcomeV2>),
    BundleCheckpointed(BundleCheckpointOutcomeV2),
    Frontier(FrontierUpdate),
    HostSwitched {
        base_url: String,
    },
    HostSwitchFailed {
        base_url: String,
        message: String,
    },
    HostDiagnosticsLoaded(Box<HostDiagnosticsResponseV2>),
    HostDiagnosticsError(String),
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

                    let mut score_poll_task: Option<tokio::task::JoinHandle<()>> = None;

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
                                        if let Some(h) = score_poll_task.take() {
                                            h.abort();
                                        }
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
                                        &mut score_poll_task,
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
                                    if let FrontierUpdate::ScoreJob(ref job) = update
                                        && matches!(
                                            job.state,
                                            ScoreJobStateV2::Succeeded | ScoreJobStateV2::Failed
                                        )
                                        && let Some(h) = score_poll_task.take()
                                    {
                                        h.abort();
                                    }
                                    let should_refresh = matches!(
                                        update,
                                        FrontierUpdate::Hello(_) | FrontierUpdate::Event(_)
                                    ) || matches!(
                                        update,
                                        FrontierUpdate::ScoreJob(ref job)
                                            if job.state == ScoreJobStateV2::Succeeded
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
    score_poll_task: &mut Option<tokio::task::JoinHandle<()>>,
    shutdown: &mut watch::Receiver<bool>,
) -> bool {
    match cmd {
        RuntimeCommand::SwitchHost(_) => {}
        RuntimeCommand::Shutdown => {
            if let Some(h) = score_poll_task.take() {
                h.abort();
            }
            return true;
        }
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
                match client.get_host_diagnostics().await {
                    Ok(diag) => {
                        let _ = send_event(
                            events_tx,
                            RuntimeEvent::HostDiagnosticsLoaded(Box::new(diag)),
                            shutdown,
                        )
                        .await;
                    }
                    Err(err) => {
                        let _ = send_event(
                            events_tx,
                            RuntimeEvent::HostDiagnosticsError(err.to_string()),
                            shutdown,
                        )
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
        RuntimeCommand::LoadScoreJobs { repository_id } => {
            match client.get_score_jobs(&repository_id).await {
                Ok(list) => {
                    let _ = send_event(events_tx, RuntimeEvent::ScoreJobsLoaded(list), shutdown)
                        .await;
                }
                Err(err) => {
                    let _ =
                        send_event(events_tx, RuntimeEvent::Error(err.to_string()), shutdown).await;
                }
            }
        }
        RuntimeCommand::LoadHostDiagnostics => match client.get_host_diagnostics().await {
            Ok(diag) => {
                let _ = send_event(
                    events_tx,
                    RuntimeEvent::HostDiagnosticsLoaded(Box::new(diag)),
                    shutdown,
                )
                .await;
            }
            Err(err) => {
                let _ = send_event(
                    events_tx,
                    RuntimeEvent::HostDiagnosticsError(err.to_string()),
                    shutdown,
                )
                .await;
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
                active_task,
                draft_store,
                score_poll_task,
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
            dispatch_cas_preview(
                target,
                client.preview_claim_renew(&repository_id, &prd_id, &task_id, &req),
                events_tx,
                shutdown,
            )
            .await;
        }
        CasPreviewTarget::Score {
            repository_id,
            prd_id,
            all_prds,
            task_id,
            rescore,
            use_llm,
            provider,
            model,
            reasoning_effort,
        } => {
            let req = ScorePreviewRequestV2 {
                prd_id,
                all_prds,
                task_id,
                rescore,
                use_llm,
                provider,
                model,
                reasoning_effort,
            };
            dispatch_cas_preview(target, client.preview_score(&repository_id, &req), events_tx, shutdown)
                .await;
        }
        CasPreviewTarget::Plan {
            repository_id,
            prd_id,
            expected_prd_revision,
            expected_source_digest,
            use_llm,
            provider,
            model,
            reasoning_effort,
            propose_bundles,
        } => {
            let req = PlanPreviewRequestV2 {
                prd_id,
                expected_prd_revision,
                expected_source_digest,
                use_llm,
                no_llm: !use_llm,
                provider,
                model,
                reasoning_effort,
                prune_force: false,
                propose_bundles,
                acknowledge_bundle_limits: false,
            };
            dispatch_cas_preview(target, client.preview_plan(&repository_id, &req), events_tx, shutdown)
                .await;
        }
        CasPreviewTarget::ReviewTasks {
            repository_id,
            prd_id,
            all_prds,
            task_ids,
        } => {
            let req = ReviewTasksPreviewRequestV2 {
                prd_id,
                all_prds,
                task_ids,
            };
            dispatch_cas_preview(
                target,
                client.preview_review_tasks(&repository_id, &req),
                events_tx,
                shutdown,
            )
            .await;
        }
        CasPreviewTarget::PrdCreate {
            repository_id,
            prd_id,
            title,
            summary,
            markdown,
        } => {
            let req = PrdCreatePreviewRequestV2 {
                prd_id,
                title,
                summary,
                markdown,
            };
            dispatch_cas_preview(
                target,
                client.preview_prd_create(&repository_id, &req),
                events_tx,
                shutdown,
            )
            .await;
        }
        CasPreviewTarget::BundleCreate {
            repository_id,
            bundle_id,
            prd_id,
            task_ids,
            coordinator,
        } => {
            let req = BundleCreatePreviewRequestV2 {
                bundle_id,
                prd_id,
                task_ids,
                coordinator,
                max_tasks: 12,
                max_serial_stages: 6,
                max_reviews: 3,
                max_rereviews: 1,
                required_angles: Vec::new(),
            };
            dispatch_cas_preview(
                target,
                client.preview_bundle_create(&repository_id, &req),
                events_tx,
                shutdown,
            )
            .await;
        }
        CasPreviewTarget::BundleCheckpoint {
            repository_id,
            bundle_id,
            commit_sha,
            pr_url,
        } => {
            let req = BundleCheckpointPreviewRequestV2 {
                bundle_id: Some(bundle_id.clone()),
                commit_sha,
                pr_url,
            };
            dispatch_cas_preview(
                target,
                client.preview_bundle_checkpoint(&repository_id, &bundle_id, &req),
                events_tx,
                shutdown,
            )
            .await;
        }
    }
}

async fn dispatch_cas_preview(
    target: CasPreviewTarget,
    fut: impl std::future::Future<Output = Result<PreviewResponseV2, AnvilClientError>>,
    events_tx: &async_channel::Sender<RuntimeEvent>,
    shutdown: &mut watch::Receiver<bool>,
) {
    match fut.await {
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
    active_task: &Arc<Mutex<Option<String>>>,
    draft_store: &DraftStore,
    score_poll_task: &mut Option<tokio::task::JoinHandle<()>>,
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
        CasPreviewTarget::Score { repository_id, .. } => {
            let req = ScoreConfirmRequestV2 {
                preview_id: preview_id.clone(),
                confirmed: true,
            };
            match client.confirm_score(&repository_id, &req).await {
                Ok(status) => {
                    let job_id = status.job_id.clone();
                    let terminal = matches!(
                        status.state,
                        ScoreJobStateV2::Succeeded | ScoreJobStateV2::Failed
                    );
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::ScoreJobUpdated(status.clone()),
                        shutdown,
                    )
                    .await;
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionConfirmed {
                            target,
                            message: format!("Score job {} queued", &job_id[..job_id.len().min(8)]),
                        },
                        shutdown,
                    )
                    .await;
                    if let Some(prev) = score_poll_task.take() {
                        prev.abort();
                    }
                    if terminal {
                        if status.state == ScoreJobStateV2::Succeeded {
                            let req_prd = active_prd
                                .lock()
                                .map(|g| g.clone())
                                .unwrap_or_else(|_| "default".to_string());
                            let resolved = fetch_repo_bundle(
                                client,
                                events_tx,
                                &repository_id,
                                &req_prd,
                                active_prd,
                                draft_store,
                                shutdown,
                            )
                            .await;
                            if let (Some(rp), Some(tid)) = (
                                resolved,
                                active_task.lock().ok().and_then(|g| g.clone()),
                            ) {
                                fetch_task_inspection(
                                    client,
                                    events_tx,
                                    &repository_id,
                                    &rp,
                                    &tid,
                                    draft_store,
                                    shutdown,
                                )
                                .await;
                            }
                        }
                    } else {
                        let poll_client = client.clone();
                        let poll_tx = events_tx.clone();
                        let poll_active_prd = Arc::clone(active_prd);
                        let poll_active_task = Arc::clone(active_task);
                        let poll_draft_store = draft_store.clone();
                        let mut poll_shutdown = shutdown.clone();
                        let poll_repo = repository_id.clone();
                        *score_poll_task = Some(tokio::spawn(async move {
                            for attempt in 0..200 {
                                let delay_ms = if attempt < 4 { 40 } else { 150 };
                                tokio::select! {
                                    _ = tokio::time::sleep(std::time::Duration::from_millis(delay_ms)) => {}
                                    _ = poll_shutdown.changed() => break,
                                }
                                if *poll_shutdown.borrow() {
                                    break;
                                }
                                match poll_client.get_score_job(&poll_repo, &job_id).await {
                                    Ok(updated) => {
                                        let done = matches!(
                                            updated.state,
                                            ScoreJobStateV2::Succeeded | ScoreJobStateV2::Failed
                                        );
                                        let succeeded = updated.state == ScoreJobStateV2::Succeeded;
                                        if !send_event(
                                            &poll_tx,
                                            RuntimeEvent::ScoreJobUpdated(updated),
                                            &mut poll_shutdown,
                                        )
                                        .await
                                        {
                                            break;
                                        }
                                        if succeeded {
                                            let req_prd = poll_active_prd
                                                .lock()
                                                .map(|g| g.clone())
                                                .unwrap_or_else(|_| "default".to_string());
                                            let resolved = fetch_repo_bundle(
                                                &poll_client,
                                                &poll_tx,
                                                &poll_repo,
                                                &req_prd,
                                                &poll_active_prd,
                                                &poll_draft_store,
                                                &mut poll_shutdown,
                                            )
                                            .await;
                                            if let (Some(rp), Some(tid)) = (
                                                resolved,
                                                poll_active_task
                                                    .lock()
                                                    .ok()
                                                    .and_then(|g| g.clone()),
                                            ) {
                                                fetch_task_inspection(
                                                    &poll_client,
                                                    &poll_tx,
                                                    &poll_repo,
                                                    &rp,
                                                    &tid,
                                                    &poll_draft_store,
                                                    &mut poll_shutdown,
                                                )
                                                .await;
                                            }
                                            if let Ok(inbox) = poll_client.get_inbox().await {
                                                let _ = send_event(
                                                    &poll_tx,
                                                    RuntimeEvent::InboxLoaded(inbox),
                                                    &mut poll_shutdown,
                                                )
                                                .await;
                                            }
                                        }
                                        if done {
                                            break;
                                        }
                                    }
                                    Err(_) => break,
                                }
                            }
                        }));
                    }
                }
                Err(err) => {
                    emit_cas_confirm_error(target, preview_id, err, events_tx, shutdown).await;
                }
            }
        }
        CasPreviewTarget::Plan { repository_id, .. } => {
            let req = PlanConfirmRequestV2 {
                preview_id: preview_id.clone(),
                confirmed: true,
            };
            match client.confirm_plan(&repository_id, &req).await {
                Ok(outcome) => {
                    let msg = format!(
                        "Planned {}: {} feature(s), {} task(s)",
                        outcome.prd_id, outcome.features, outcome.tasks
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
                        &outcome.prd_id,
                        active_prd,
                        draft_store,
                        shutdown,
                    )
                    .await;
                    if let Ok(conflicts) = client
                        .get_conflicts(&repository_id, Some(&outcome.prd_id))
                        .await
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
                Err(err) => {
                    emit_cas_confirm_error(target, preview_id, err, events_tx, shutdown).await;
                }
            }
        }
        CasPreviewTarget::ReviewTasks {
            repository_id,
            prd_id,
            ..
        } => {
            let req = ReviewTasksConfirmRequestV2 {
                preview_id: preview_id.clone(),
                confirmed: true,
            };
            match client.confirm_review_tasks(&repository_id, &req).await {
                Ok(outcome) => {
                    let msg = format!(
                        "Promoted {} ready ({} reviewed, {} blocked)",
                        outcome.promoted_to_ready.len(),
                        outcome.promoted_to_reviewed.len(),
                        outcome.blocked.len()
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
                    let req_prd = prd_id.as_deref().unwrap_or("default");
                    fetch_repo_bundle(
                        client,
                        events_tx,
                        &repository_id,
                        req_prd,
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
                Err(err) => {
                    emit_cas_confirm_error(target, preview_id, err, events_tx, shutdown).await;
                }
            }
        }
        CasPreviewTarget::PrdCreate { repository_id, .. } => {
            let req = PrdCreateConfirmRequestV2 {
                preview_id: preview_id.clone(),
                confirmed: true,
            };
            match client.confirm_prd_create(&repository_id, &req).await {
                Ok(doc) => {
                    let created_prd = doc.prd_id.clone();
                    if let Ok(mut g) = active_prd.lock() {
                        *g = created_prd.clone();
                    }
                    if let Ok(mut g) = active_task.lock() {
                        *g = None;
                    }
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::PrdCreated(doc),
                        shutdown,
                    )
                    .await;
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionConfirmed {
                            target,
                            message: format!("Created PRD {created_prd}"),
                        },
                        shutdown,
                    )
                    .await;
                    fetch_repo_bundle(
                        client,
                        events_tx,
                        &repository_id,
                        &created_prd,
                        active_prd,
                        draft_store,
                        shutdown,
                    )
                    .await;
                }
                Err(err) => {
                    emit_cas_confirm_error(target, preview_id, err, events_tx, shutdown).await;
                }
            }
        }
        CasPreviewTarget::BundleCreate {
            repository_id,
            prd_id,
            ..
        } => {
            let req = BundleCreateConfirmRequestV2 {
                preview_id: preview_id.clone(),
                confirmed: true,
            };
            match client.confirm_bundle_create(&repository_id, &req).await {
                Ok(outcome) => {
                    let bid = outcome
                        .bundle
                        .get("id")
                        .and_then(|v| v.as_str())
                        .unwrap_or("bundle")
                        .to_string();
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::BundleCreated(Box::new(outcome)),
                        shutdown,
                    )
                    .await;
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionConfirmed {
                            target,
                            message: format!("Created bundle {bid}"),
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
                }
                Err(err) => {
                    emit_cas_confirm_error(target, preview_id, err, events_tx, shutdown).await;
                }
            }
        }
        CasPreviewTarget::BundleCheckpoint {
            repository_id,
            bundle_id,
            ..
        } => {
            let req = BundleCheckpointConfirmRequestV2 {
                preview_id: preview_id.clone(),
                confirmed: true,
            };
            match client
                .confirm_bundle_checkpoint(&repository_id, &bundle_id, &req)
                .await
            {
                Ok(outcome) => {
                    let msg = format!(
                        "Checkpointed bundle {} ({})",
                        outcome.bundle_id, outcome.status
                    );
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::BundleCheckpointed(outcome),
                        shutdown,
                    )
                    .await;
                    let _ = send_event(
                        events_tx,
                        RuntimeEvent::CasActionConfirmed {
                            target,
                            message: msg,
                        },
                        shutdown,
                    )
                    .await;
                    let req_prd = active_prd
                        .lock()
                        .map(|g| g.clone())
                        .unwrap_or_else(|_| "default".to_string());
                    fetch_repo_bundle(
                        client,
                        events_tx,
                        &repository_id,
                        &req_prd,
                        active_prd,
                        draft_store,
                        shutdown,
                    )
                    .await;
                }
                Err(err) => {
                    emit_cas_confirm_error(target, preview_id, err, events_tx, shutdown).await;
                }
            }
        }
    }
}

async fn emit_cas_confirm_error(
    target: CasPreviewTarget,
    preview_id: String,
    err: AnvilClientError,
    events_tx: &async_channel::Sender<RuntimeEvent>,
    shutdown: &mut watch::Receiver<bool>,
) {
    if err.is_outcome_unknown() {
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
    } else {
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
    match client.get_host_diagnostics().await {
        Ok(diag) => {
            let _ = send_event(
                events_tx,
                RuntimeEvent::HostDiagnosticsLoaded(Box::new(diag)),
                shutdown,
            )
            .await;
        }
        Err(err) => {
            let _ = send_event(
                events_tx,
                RuntimeEvent::HostDiagnosticsError(err.to_string()),
                shutdown,
            )
            .await;
        }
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
