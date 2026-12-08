//! Native GPUI desktop shell for Anvil State.

pub mod agentic_strip;
pub mod cas_modal;
pub mod editor;
pub mod hosts;
pub mod left_pane;
pub mod macos;
pub mod overseer;
pub mod rail;
pub mod review_cockpit;
pub mod runtime;
pub mod settings;
pub mod state;
pub mod theme;

use crate::agentic_strip::DraftProposal;
use crate::cas_modal::{CasModalFocusField, CasModalState, CasPreviewTarget, CasReadyModal};
use crate::editor::{DraftKey, EditorFocusField, RightPaneTab};
use crate::hosts::{HostModalField, HostProfileStore, HostSwitcherState};
use crate::macos::{NotificationDispatcher, PendingReviewMenuModel};
use crate::overseer::{
    BundleCheckpointField, BundleCreateField, PrdCreateField, ScoreScope,
    render_bundle_checkpoint_modal, render_bundle_create_modal, render_prd_create_modal,
    render_score_modal,
};
use crate::runtime::{AnvilRuntimeBridge, RuntimeCommand, RuntimeEvent};
use crate::settings::SettingsTextField;
use crate::state::{
    ActiveLens, AppState, LeaseHealth, LeftViewMode, PaletteAction, current_unix_secs,
    format_lease_ttl,
};
use crate::theme::{DesignSystem, ThemePalette};
use anvil_client::{
    AnvilClientConfig, ExecutionPreviewOperation, HostLogSourceV2, LlmProviderNameV2,
    LlmReasoningEffortV2, LlmTierNameV2, PrdActionKind, TaskActionKind,
};
use gpui::{
    AnyElement, App, AppContext, Bounds, Context, DispatchPhase, Entity, FocusHandle, Focusable,
    FontWeight, IntoElement, KeyBinding, KeyDownEvent, MouseButton, ParentElement, Render, Styled,
    TitlebarOptions, Window, WindowBounds, WindowOptions, actions, div, point, prelude::*, px,
    size,
};
use std::sync::Arc;

pub const WORKBENCH_KEY_CONTEXT: &str = "AnvilWorkbench";
pub const PALETTE_KEY_CONTEXT: &str = "AnvilPalette";
pub const EDITOR_KEY_CONTEXT: &str = "AnvilEditor";
pub const CAS_MODAL_KEY_CONTEXT: &str = "AnvilCasModal";
pub const SETTINGS_MODAL_KEY_CONTEXT: &str = "AnvilSettingsModal";
pub const HOST_MODAL_KEY_CONTEXT: &str = "AnvilHostModal";
pub const OVERSEER_MODAL_KEY_CONTEXT: &str = "AnvilOverseerModal";

actions!(
    anvil_desktop,
    [
        NextTask,
        PrevTask,
        TogglePalette,
        ClosePalette,
        PaletteUp,
        PaletteDown,
        PaletteConfirm,
        ToggleTheme,
        ToggleRail,
        ViewStages,
        ViewColumns,
        ViewGraph,
        RefreshState,
        OpenInbox,
        SaveDraft,
        ConfirmCas,
        ExitEditor,
        Quit
    ]
);

#[derive(Clone)]
pub struct DesktopLaunchConfig {
    pub base_url: String,
    pub bearer_token: Option<String>,
}

impl std::fmt::Debug for DesktopLaunchConfig {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("DesktopLaunchConfig")
            .field("base_url", &self.base_url)
            .field(
                "bearer_token",
                &self.bearer_token.as_ref().map(|_| "[REDACTED]"),
            )
            .finish()
    }
}

impl Default for DesktopLaunchConfig {
    fn default() -> Self {
        Self {
            base_url: "http://127.0.0.1:8780".to_string(),
            bearer_token: None,
        }
    }
}

impl DesktopLaunchConfig {
    pub fn to_client_config(&self) -> AnvilClientConfig {
        let mut cfg = AnvilClientConfig::local(&self.base_url);
        if let Some(tok) = &self.bearer_token {
            cfg = cfg.with_bearer_token(tok);
        }
        cfg
    }
}

pub struct WorkbenchShell {
    pub state: Entity<AppState>,
    bridge: Option<Arc<AnvilRuntimeBridge>>,
    notifier: NotificationDispatcher,
    host_store: Option<HostProfileStore>,
    focus_handle: FocusHandle,
}

impl WorkbenchShell {
    pub fn new(
        design: DesignSystem,
        bridge: Option<Arc<AnvilRuntimeBridge>>,
        cx: &mut Context<Self>,
    ) -> Self {
        Self::with_notifier(design, bridge, NotificationDispatcher::os_default(), cx)
    }

    pub fn with_notifier(
        design: DesignSystem,
        bridge: Option<Arc<AnvilRuntimeBridge>>,
        notifier: NotificationDispatcher,
        cx: &mut Context<Self>,
    ) -> Self {
        Self::with_notifier_and_host_store(design, bridge, notifier, None, None, cx)
    }

    pub fn with_notifier_and_host_store(
        design: DesignSystem,
        bridge: Option<Arc<AnvilRuntimeBridge>>,
        notifier: NotificationDispatcher,
        host_store: Option<HostProfileStore>,
        launch_token: Option<String>,
        cx: &mut Context<Self>,
    ) -> Self {
        let mut initial_state = AppState::new(design);
        let launch_url = bridge
            .as_ref()
            .map(|b| b.base_url())
            .unwrap_or_else(|| "http://127.0.0.1:8780".to_string());
        let loaded_file = match &host_store {
            Some(store) => match store.load() {
                Ok(file) => file,
                Err(err) => {
                    initial_state.last_error = Some(err);
                    None
                }
            },
            None => None,
        };
        initial_state.host_switcher =
            HostSwitcherState::from_file_and_launch(loaded_file, &launch_url, launch_token);

        let state = cx.new(|_| initial_state);
        let focus_handle = cx.focus_handle();

        if let Some(active_bridge) = bridge.clone() {
            let events_rx = active_bridge.events_rx.clone();
            cx.spawn(async move |weak_shell, cx| {
                while let Ok(event) = events_rx.recv().await {
                    let res = weak_shell.update(cx, |shell, cx| {
                        shell.handle_runtime_event(event, cx);
                    });
                    if res.is_err() {
                        break;
                    }
                }
            })
            .detach();
        }

        Self {
            state,
            bridge,
            notifier,
            host_store,
            focus_handle,
        }
    }

    /// Construct a `WorkbenchShell` wired to a real `AnvilRuntimeBridge` without spawning
    /// a background `async_channel` listener, enabling deterministic pumping in `#[gpui::test]`.
    pub fn with_bridge_manual_pump(
        design: DesignSystem,
        bridge: Arc<AnvilRuntimeBridge>,
        notifier: NotificationDispatcher,
        cx: &mut Context<Self>,
    ) -> Self {
        Self::with_bridge_and_host_store_manual_pump(design, bridge, notifier, None, cx)
    }

    pub fn with_bridge_and_host_store_manual_pump(
        design: DesignSystem,
        bridge: Arc<AnvilRuntimeBridge>,
        notifier: NotificationDispatcher,
        host_store: Option<HostProfileStore>,
        cx: &mut Context<Self>,
    ) -> Self {
        let mut initial_state = AppState::new(design);
        let launch_url = bridge.base_url();
        let loaded_file = match &host_store {
            Some(store) => match store.load() {
                Ok(file) => file,
                Err(err) => {
                    initial_state.last_error = Some(err);
                    None
                }
            },
            None => None,
        };
        initial_state.host_switcher =
            HostSwitcherState::from_file_and_launch(loaded_file, &launch_url, None);

        let state = cx.new(|_| initial_state);
        let focus_handle = cx.focus_handle();
        Self {
            state,
            bridge: Some(bridge),
            notifier,
            host_store,
            focus_handle,
        }
    }

    pub fn handle_runtime_event(&mut self, event: RuntimeEvent, cx: &mut Context<Self>) {
        let mut load_inspection_target: Option<(String, String, String)> = None;
        let mut inbox_menu_update: Option<PendingReviewMenuModel> = None;

        self.state.update(cx, |state, cx| {
            if state.pending_host_switch {
                match &event {
                    RuntimeEvent::HostSwitched { .. } | RuntimeEvent::HostSwitchFailed { .. } => {}
                    _ => return,
                }
            }
            match event {
                RuntimeEvent::CatalogLoaded(cat) => {
                    state.last_error = None;
                    state.apply_catalog(cat);
                }
                RuntimeEvent::InboxLoaded(inbox) => {
                    let _ = self.notifier.notify_unseen(&inbox);
                    inbox_menu_update = Some(PendingReviewMenuModel::from_inbox(&inbox));
                    state.inbox = Some(inbox);
                }
                RuntimeEvent::SnapshotLoaded(snap) => {
                    if state.selected_repo_id.as_deref() == Some(snap.repository.id.as_str()) {
                        state.last_error = None;
                        state.apply_snapshot(snap);
                        if !state.editing_prd
                            && let (Some(repo_id), Some(task_id)) =
                                (&state.selected_repo_id, &state.selected_task_id)
                        {
                            let already_loaded = state.active_inspection.as_ref().is_some_and(|i| {
                                &i.repository_id == repo_id
                                    && i.prd_id == state.selected_prd_id
                                    && &i.task_id == task_id
                            });
                            if !already_loaded {
                                load_inspection_target = Some((
                                    repo_id.clone(),
                                    state.selected_prd_id.clone(),
                                    task_id.clone(),
                                ));
                            }
                        }
                    }
                }
                RuntimeEvent::PrdLoaded(doc) => {
                    if state.selected_repo_id.as_deref() == Some(doc.repository_id.as_str())
                        && doc.prd_id == state.selected_prd_id
                    {
                        state.apply_prd_document(doc);
                    }
                }
                RuntimeEvent::PrdRevised(doc) => {
                    if state.selected_repo_id.as_deref() == Some(doc.repository_id.as_str())
                        && doc.prd_id == state.selected_prd_id
                    {
                        state.save_in_flight = false;
                        state.editor_conflict = None;
                        state.last_error = None;
                        state.prd_draft = None;
                        state.status_notice = Some(format!("PRD saved (v{})", doc.revision));
                        state.apply_prd_document(doc);
                    }
                }
                RuntimeEvent::BundlesLoaded(bundles) => {
                    if state.selected_repo_id.as_deref() == Some(bundles.repository_id.as_str())
                        && bundles
                            .prd_id
                            .as_deref()
                            .is_none_or(|p| p == state.selected_prd_id)
                    {
                        state.bundles = Some(bundles);
                    }
                }
                RuntimeEvent::ConflictsLoaded(conflicts) => {
                    if state.selected_repo_id.as_deref() == Some(conflicts.repository_id.as_str())
                    {
                        state.conflicts = Some(conflicts);
                    }
                }
                RuntimeEvent::MergeCheckLoaded(mc) => {
                    if state.selected_repo_id.as_deref() == Some(mc.repository_id.as_str())
                        && mc.prd_id == state.selected_prd_id
                        && state.selected_task_id.as_deref() == Some(mc.task_id.as_str())
                    {
                        state.merge_check = Some(mc);
                    }
                }
                RuntimeEvent::TaskInspectionLoaded(insp) => {
                    if state.selected_repo_id.as_deref() == Some(insp.repository_id.as_str())
                        && insp.prd_id == state.selected_prd_id
                        && state.selected_task_id.as_deref() == Some(insp.task_id.as_str())
                    {
                        state.apply_task_inspection(insp);
                    }
                }
                RuntimeEvent::TaskDraftRestored(draft) => {
                    state.apply_restored_task_draft(draft);
                }
                RuntimeEvent::PrdDraftRestored(draft) => {
                    state.apply_restored_prd_draft(draft);
                }
                RuntimeEvent::TaskRevised(insp) => {
                    if state.selected_repo_id.as_deref() == Some(insp.repository_id.as_str())
                        && insp.prd_id == state.selected_prd_id
                        && state.selected_task_id.as_deref() == Some(insp.task_id.as_str())
                    {
                        state.save_in_flight = false;
                        state.editor_conflict = None;
                        state.last_error = None;
                        state.task_draft = None;
                        state.status_notice =
                            Some(format!("Task {} saved (v{})", insp.task_id, insp.revision));
                        state.apply_task_inspection(insp);
                    }
                }
                RuntimeEvent::TaskRevisionConflict {
                    repository_id,
                    prd_id,
                    task_id,
                    message,
                } => {
                    if state.selected_repo_id.as_deref() == Some(repository_id.as_str())
                        && prd_id == state.selected_prd_id
                        && state.selected_task_id.as_deref() == Some(task_id.as_str())
                    {
                        state.save_in_flight = false;
                        state.editor_conflict = Some(message);
                    }
                }
                RuntimeEvent::TaskRevisionFailed {
                    repository_id,
                    prd_id,
                    task_id,
                    message,
                } => {
                    if state.selected_repo_id.as_deref() == Some(repository_id.as_str())
                        && prd_id == state.selected_prd_id
                        && state.selected_task_id.as_deref() == Some(task_id.as_str())
                    {
                        state.save_in_flight = false;
                    }
                    state.last_error = Some(message);
                }
                RuntimeEvent::PrdRevisionConflict {
                    repository_id,
                    prd_id,
                    message,
                } => {
                    if state.selected_repo_id.as_deref() == Some(repository_id.as_str())
                        && prd_id == state.selected_prd_id
                    {
                        state.save_in_flight = false;
                        state.editor_conflict = Some(message);
                    }
                }
                RuntimeEvent::PrdRevisionFailed {
                    repository_id,
                    prd_id,
                    message,
                } => {
                    if state.selected_repo_id.as_deref() == Some(repository_id.as_str())
                        && prd_id == state.selected_prd_id
                    {
                        state.save_in_flight = false;
                    }
                    state.last_error = Some(message);
                }
                RuntimeEvent::CasPreviewLoaded { target, preview } => {
                    let matches_pending = matches!(
                        &state.cas_modal,
                        Some(CasModalState::Loading { target: pending, .. }) if pending == &target
                    );
                    if matches_pending {
                        state.cas_modal = Some(CasModalState::Ready(Box::new(CasReadyModal {
                            target,
                            preview_id: preview.preview_id,
                            title: preview.title,
                            details: preview.details,
                            requires_confirmation: preview.requires_confirmation,
                            requires_reason: preview.requires_reason,
                            resolutions: preview.resolutions.unwrap_or_default(),
                            reason: String::new(),
                            selected_resolution: None,
                            duplicate_of: String::new(),
                            focus_field: CasModalFocusField::Reason,
                            submitting: false,
                            outcome_unknown_banner: None,
                            error_banner: None,
                        })));
                    }
                }
                RuntimeEvent::CasExecutionPreviewLoaded { target, preview } => {
                    let matches_pending = matches!(
                        &state.cas_modal,
                        Some(CasModalState::Loading { target: pending, .. }) if pending == &target
                    );
                    if matches_pending {
                        state.cas_modal = Some(CasModalState::Ready(Box::new(CasReadyModal {
                            target,
                            preview_id: preview.preview_id,
                            title: preview.title,
                            details: preview.details,
                            requires_confirmation: preview.requires_confirmation,
                            requires_reason: false,
                            resolutions: Vec::new(),
                            reason: String::new(),
                            selected_resolution: None,
                            duplicate_of: String::new(),
                            focus_field: CasModalFocusField::Reason,
                            submitting: false,
                            outcome_unknown_banner: None,
                            error_banner: None,
                        })));
                    }
                }
                RuntimeEvent::CasActionConfirmed { target, message } => {
                    state.cas_modal = None;
                    state.last_error = None;
                    state.status_notice = Some(message);
                    if let CasPreviewTarget::PrdAction {
                        repository_id,
                        prd_id,
                        action: PrdActionKind::ResolveDecision,
                        decision_id: Some(dec_id),
                        ..
                    } = target
                    {
                        state
                            .decision_inputs
                            .remove(&(repository_id, prd_id, dec_id.clone()));
                        if state.active_decision_id.as_deref() == Some(dec_id.as_str()) {
                            state.active_decision_id = None;
                        }
                    }
                }
                RuntimeEvent::ExecutionStatusUpdated(status) => {
                    if status.operation == anvil_client::ExecutionOperation::Metadata {
                        state.active_capabilities_status = Some(status);
                    } else {
                        state.active_execution_status = Some(status);
                    }
                    state.cas_modal = None;
                }
                RuntimeEvent::CasOutcomeUnknown { preview_id, message } => {
                    if let Some(CasModalState::Ready(ready)) = &mut state.cas_modal
                        && ready.preview_id == preview_id
                    {
                        ready.submitting = false;
                        ready.outcome_unknown_banner = Some(message.clone());
                    }
                    state.last_error = Some(message);
                }
                RuntimeEvent::CasActionError {
                    target,
                    preview_id,
                    is_conflict,
                    message,
                } => {
                    match &mut state.cas_modal {
                        Some(CasModalState::Ready(ready))
                            if preview_id.as_deref() == Some(ready.preview_id.as_str())
                                && target.as_ref().is_none_or(|t| t == &ready.target) =>
                        {
                            ready.submitting = false;
                            if is_conflict {
                                ready.outcome_unknown_banner = Some(message.clone());
                            } else {
                                ready.error_banner = Some(message.clone());
                            }
                        }
                        Some(CasModalState::Loading { target: pending, .. })
                            if preview_id.is_none()
                                && target.as_ref().is_none_or(|t| t == pending) =>
                        {
                            state.cas_modal = None;
                        }
                        _ => {}
                    }
                    state.last_error = Some(message);
                }
                RuntimeEvent::SettingsLoaded {
                    settings,
                    harnesses,
                } => {
                    state.settings.apply_loaded(*settings, harnesses);
                }
                RuntimeEvent::SettingsPreviewLoaded(preview) => {
                    state.settings.apply_preview(preview);
                }
                RuntimeEvent::SettingsConfirmed { outcome, harnesses } => {
                    state.settings.apply_confirmed(*outcome, harnesses);
                }
                RuntimeEvent::SettingsError {
                    is_conflict,
                    message,
                } => {
                    state.settings.apply_error(is_conflict, message);
                }
                RuntimeEvent::ScoreJobsLoaded(list) => {
                    if state.selected_repo_id.as_deref() == Some(list.repository_id.as_str()) {
                        state.active_score_job = list.jobs.first().cloned();
                        state.score_jobs = list.jobs;
                    }
                }
                RuntimeEvent::ScoreJobUpdated(job) => {
                    state.apply_score_job_status(job);
                }
                RuntimeEvent::PrdCreated(doc) => {
                    if state.selected_repo_id.as_deref() == Some(doc.repository_id.as_str()) {
                        state.active_lens = ActiveLens::Workspace;
                        state.selected_prd_id = doc.prd_id.clone();
                        state.selected_task_id = None;
                        state.active_inspection = None;
                        state.editing_prd = true;
                        state.right_tab = RightPaneTab::Document;
                        state.prd_create_modal.close();
                        state.apply_prd_document(doc);
                    }
                }
                RuntimeEvent::BundleCreated(outcome) => {
                    let bid = outcome
                        .bundle
                        .get("id")
                        .and_then(|v| v.as_str())
                        .unwrap_or("bundle");
                    state.bundle_create_modal.close();
                    state.active_lens = ActiveLens::Bundles;
                    state.status_notice = Some(format!("Bundle {bid} created"));
                }
                RuntimeEvent::BundleCheckpointed(outcome) => {
                    state.bundle_checkpoint_modal.close();
                    state.status_notice = Some(format!(
                        "Bundle {} checkpointed ({})",
                        outcome.bundle_id, outcome.status
                    ));
                }
                RuntimeEvent::Frontier(update) => {
                    state.apply_frontier_update(update);
                }
                RuntimeEvent::HostSwitched { base_url } => {
                    state.pending_host_switch = false;
                    state.reset_for_host_switch();
                    state.host_switcher.ensure_launch_host(&base_url, None);
                    inbox_menu_update = Some(PendingReviewMenuModel::default());
                }
                RuntimeEvent::HostSwitchFailed { base_url, message } => {
                    state.pending_host_switch = false;
                    state.last_error = Some(format!("Failed switching host to {base_url}: {message}"));
                }
                RuntimeEvent::HostDiagnosticsLoaded(diag) => {
                    state.host_diagnostics_loading = false;
                    state.host_diagnostics_error = None;
                    state.host_diagnostics = Some(*diag);
                }
                RuntimeEvent::HostDiagnosticsError(err) => {
                    state.host_diagnostics_loading = false;
                    state.host_diagnostics_error = Some(err);
                }
                RuntimeEvent::Error(err) => {
                    state.last_error = Some(err);
                }
            }
            cx.notify();
        });

        if let Some(menu_model) = inbox_menu_update {
            macos::sync_app_menus(cx, &menu_model);
        }
        if let (Some(bridge), Some((repository_id, prd_id, task_id))) =
            (&self.bridge, load_inspection_target)
        {
            bridge.send(RuntimeCommand::LoadTaskInspection {
                repository_id,
                prd_id,
                task_id,
            });
        }
        cx.notify();
    }

    pub fn switch_lens(&mut self, lens: ActiveLens, cx: &mut Context<Self>) {
        let (repo, prd, task) = self.state.update(cx, |s, cx| {
            s.active_lens = lens;
            if lens != ActiveLens::Workspace {
                s.board_expanded = false;
            }
            s.palette_open = false;
            s.editor_focus = None;
            s.active_decision_id = None;
            cx.notify();
            (
                s.selected_repo_id.clone(),
                s.selected_prd_id.clone(),
                s.selected_task_id.clone(),
            )
        });
        if let Some(bridge) = &self.bridge {
            match lens {
                ActiveLens::Inbox => bridge.send(RuntimeCommand::RefreshInbox),
                ActiveLens::Bundles => {
                    if let Some(repository_id) = repo {
                        bridge.send(RuntimeCommand::LoadBundles {
                            repository_id,
                            prd_id: Some(prd),
                        });
                    }
                }
                ActiveLens::Claims => {
                    if let Some(repository_id) = repo {
                        bridge.send(RuntimeCommand::LoadConflicts {
                            repository_id: repository_id.clone(),
                            prd_id: Some(prd.clone()),
                        });
                        if let Some(task_id) = task {
                            bridge.send(RuntimeCommand::LoadMergeCheck {
                                repository_id,
                                prd_id: prd,
                                task_id,
                            });
                        }
                    }
                }
                ActiveLens::Host => {
                    self.refresh_host_diagnostics(cx);
                }
                _ => {}
            }
        }
        cx.notify();
    }

    pub fn open_host_diagnostics(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.host_dropdown_open = false;
            s.palette_open = false;
            cx.notify();
        });
        self.switch_lens(ActiveLens::Host, cx);
    }

    pub fn refresh_host_diagnostics(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.host_diagnostics_loading = true;
            s.host_diagnostics_error = None;
            cx.notify();
        });
        if let Some(bridge) = &self.bridge {
            bridge.send(RuntimeCommand::LoadHostDiagnostics);
        }
        cx.notify();
    }

    pub fn set_host_log_filter(
        &mut self,
        filter: Option<HostLogSourceV2>,
        cx: &mut Context<Self>,
    ) {
        self.state.update(cx, |s, cx| {
            s.host_log_filter = filter;
            cx.notify();
        });
        cx.notify();
    }

    pub fn switch_view(&mut self, mode: LeftViewMode, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.active_lens = ActiveLens::Workspace;
            s.left_view = mode;
            if mode != LeftViewMode::Columns {
                s.board_expanded = false;
            }
            s.palette_open = false;
            cx.notify();
        });
        cx.notify();
    }

    pub fn toggle_board_expanded(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.toggle_board_expanded();
            s.palette_open = false;
            cx.notify();
        });
        cx.notify();
    }

    pub fn toggle_repo_dropdown(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.toggle_repo_dropdown();
            cx.notify();
        });
        cx.notify();
    }

    pub fn toggle_host_dropdown(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.toggle_host_dropdown();
            cx.notify();
        });
        cx.notify();
    }

    pub fn open_host_modal(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            if s.cas_modal.is_some() || s.settings.busy {
                return;
            }
            s.palette_open = false;
            s.repo_dropdown_open = false;
            s.host_dropdown_open = false;
            s.editor_focus = None;
            s.active_decision_id = None;
            s.host_switcher.modal.open();
            cx.notify();
        });
        cx.notify();
    }

    pub fn close_host_modal(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.host_switcher.modal.close();
            cx.notify();
        });
        cx.notify();
    }

    pub fn focus_host_field(&mut self, field: HostModalField, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            if s.host_switcher.modal.is_open {
                s.host_switcher.modal.active_field = Some(field);
                cx.notify();
            }
        });
        cx.notify();
    }

    fn persist_hosts_state(&self, s: &AppState) -> Result<(), String> {
        let Some(store) = &self.host_store else {
            return Ok(());
        };
        store.save(&s.host_switcher.to_hosts_file())
    }

    pub fn switch_to_host(&mut self, host_id: String, cx: &mut Context<Self>) {
        let cmd = self.state.update(cx, |s, cx| {
            s.host_dropdown_open = false;
            let Some(profile) = s
                .host_switcher
                .hosts
                .iter()
                .find(|h| h.id == host_id)
                .cloned()
            else {
                let err = format!("unknown host profile {host_id:?}");
                if s.host_switcher.modal.is_open {
                    s.host_switcher.modal.error_message = Some(err);
                } else {
                    s.last_error = Some(err);
                }
                cx.notify();
                return None;
            };
            let cfg = match profile.to_client_config() {
                Ok(c) => c,
                Err(err) => {
                    if s.host_switcher.modal.is_open {
                        s.host_switcher.modal.error_message = Some(err);
                    } else {
                        s.last_error = Some(err);
                    }
                    cx.notify();
                    return None;
                }
            };
            let prev_active = s.host_switcher.active_host_id.clone();
            s.host_switcher.active_host_id = Some(profile.id.clone());
            if let Err(err) = self.persist_hosts_state(s) {
                s.host_switcher.active_host_id = prev_active;
                if s.host_switcher.modal.is_open {
                    s.host_switcher.modal.error_message = Some(err);
                } else {
                    s.last_error = Some(err);
                }
                cx.notify();
                return None;
            }
            s.host_switcher.modal.close();
            s.reset_for_host_switch();
            s.pending_host_switch = true;
            cx.notify();
            Some(cfg)
        });
        if let Some(cfg) = cmd {
            macos::sync_app_menus(cx, &PendingReviewMenuModel::default());
            if let Some(bridge) = &self.bridge {
                bridge.send(RuntimeCommand::SwitchHost(cfg));
            }
        }
        cx.notify();
    }

    pub fn save_and_connect_host_modal(&mut self, cx: &mut Context<Self>) {
        let cmd = self.state.update(cx, |s, cx| {
            let profile = match s.host_switcher.add_profile_from_inputs() {
                Ok(p) => p,
                Err(err) => {
                    s.host_switcher.modal.error_message = Some(err);
                    cx.notify();
                    return None;
                }
            };
            let cfg = match profile.to_client_config() {
                Ok(c) => c,
                Err(err) => {
                    s.host_switcher.hosts.pop();
                    s.host_switcher.modal.error_message = Some(err);
                    cx.notify();
                    return None;
                }
            };
            let prev_active = s.host_switcher.active_host_id.clone();
            s.host_switcher.active_host_id = Some(profile.id.clone());
            if let Err(err) = self.persist_hosts_state(s) {
                s.host_switcher.hosts.pop();
                s.host_switcher.active_host_id = prev_active;
                s.host_switcher.modal.error_message = Some(err);
                cx.notify();
                return None;
            }
            s.host_switcher.modal.clear_inputs();
            s.host_switcher.modal.close();
            s.reset_for_host_switch();
            s.pending_host_switch = true;
            cx.notify();
            Some(cfg)
        });
        if let Some(cfg) = cmd {
            macos::sync_app_menus(cx, &PendingReviewMenuModel::default());
            if let Some(bridge) = &self.bridge {
                bridge.send(RuntimeCommand::SwitchHost(cfg));
            }
        }
        cx.notify();
    }

    pub fn remove_host_profile(&mut self, host_id: String, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            let snapshot_hosts = s.host_switcher.hosts.clone();
            if let Err(err) = s.host_switcher.remove_profile(&host_id) {
                s.host_switcher.modal.error_message = Some(err);
                cx.notify();
                return;
            }
            if let Err(err) = self.persist_hosts_state(s) {
                s.host_switcher.hosts = snapshot_hosts;
                s.host_switcher.modal.error_message = Some(err);
            }
            cx.notify();
        });
        cx.notify();
    }

    pub fn select_repo(&mut self, repository_id: String, cx: &mut Context<Self>) {
        let prd_id = self.state.update(cx, |s, cx| {
            s.repo_dropdown_open = false;
            if s.selected_repo_id.as_deref() != Some(repository_id.as_str()) {
                s.snapshot = None;
                s.active_prd = None;
                s.bundles = None;
                s.conflicts = None;
                s.merge_check = None;
                s.active_inspection = None;
                s.task_draft = None;
                s.prd_draft = None;
                s.editor_focus = None;
                s.editor_conflict = None;
                s.save_in_flight = false;
                s.cas_modal = None;
                s.draft_proposal = None;
                s.active_execution_status = None;
                s.active_capabilities_status = None;
                s.active_decision_id = None;
                s.selected_task_id = None;
                s.last_error = None;
                s.status_notice = None;
                s.editing_prd = false;
                s.selected_prd_id = "default".to_string();
                s.score_jobs.clear();
                s.active_score_job = None;
                s.score_modal.close();
                s.prd_create_modal.close();
                s.bundle_create_modal.close();
                s.bundle_checkpoint_modal.close();
            }
            s.selected_repo_id = Some(repository_id.clone());
            s.active_lens = ActiveLens::Workspace;
            s.palette_open = false;
            cx.notify();
            s.selected_prd_id.clone()
        });
        if let Some(bridge) = &self.bridge {
            bridge.send(RuntimeCommand::SelectRepository {
                repository_id,
                prd_id,
            });
        }
        cx.notify();
    }

    pub fn select_prd(&mut self, prd_id: String, cx: &mut Context<Self>) {
        let (repo, selected_task) = self.state.update(cx, |s, cx| {
            if s.selected_prd_id != prd_id {
                s.active_prd = None;
                s.bundles = None;
                s.conflicts = None;
                s.merge_check = None;
                s.active_inspection = None;
                s.task_draft = None;
                s.prd_draft = None;
                s.editor_focus = None;
                s.editor_conflict = None;
                s.save_in_flight = false;
                s.cas_modal = None;
                s.draft_proposal = None;
                s.active_execution_status = None;
                s.active_capabilities_status = None;
                s.active_decision_id = None;
                s.last_error = None;
                s.status_notice = None;
            }
            s.selected_prd_id = prd_id.clone();
            s.editing_prd = false;
            let tasks = s.tasks_for_active_prd();
            let preferred = s.ordered_visible_task_ids();
            s.selected_task_id = preferred
                .into_iter()
                .next()
                .or_else(|| tasks.first().map(|t| t.task_id.clone()));
            cx.notify();
            (s.selected_repo_id.clone(), s.selected_task_id.clone())
        });
        if let (Some(bridge), Some(repository_id)) = (&self.bridge, repo) {
            bridge.send(RuntimeCommand::LoadPrd {
                repository_id: repository_id.clone(),
                prd_id: prd_id.clone(),
            });
            if let Some(task_id) = selected_task {
                bridge.send(RuntimeCommand::LoadTaskInspection {
                    repository_id,
                    prd_id,
                    task_id,
                });
            }
        }
        cx.notify();
    }

    pub fn select_task(&mut self, task_id: String, cx: &mut Context<Self>) {
        let (repo, prd_id) = self.state.update(cx, |s, cx| {
            if s.selected_task_id.as_deref() != Some(task_id.as_str()) {
                s.active_inspection = None;
                s.merge_check = None;
                s.task_draft = None;
                s.editor_focus = None;
                s.editor_conflict = None;
                s.save_in_flight = false;
                s.cas_modal = None;
                s.draft_proposal = None;
                s.active_execution_status = None;
                s.active_capabilities_status = None;
                s.active_decision_id = None;
                s.last_error = None;
                s.status_notice = None;
            }
            s.selected_task_id = Some(task_id.clone());
            s.editing_prd = false;
            s.palette_open = false;
            cx.notify();
            (s.selected_repo_id.clone(), s.selected_prd_id.clone())
        });
        if let (Some(bridge), Some(repository_id)) = (&self.bridge, repo) {
            bridge.send(RuntimeCommand::LoadTaskInspection {
                repository_id,
                prd_id,
                task_id,
            });
        }
        cx.notify();
    }

    pub fn open_inbox_task(
        &mut self,
        repository_id: String,
        prd_id: String,
        task_id: String,
        cx: &mut Context<Self>,
    ) {
        self.state.update(cx, |s, cx| {
            if s.selected_repo_id.as_deref() != Some(repository_id.as_str()) {
                s.snapshot = None;
                s.active_prd = None;
                s.bundles = None;
                s.conflicts = None;
                s.merge_check = None;
                s.active_capabilities_status = None;
            } else if s.selected_prd_id != prd_id {
                s.active_prd = None;
                s.bundles = None;
                s.conflicts = None;
                s.merge_check = None;
            }
            s.active_inspection = None;
            s.merge_check = None;
            s.task_draft = None;
            s.editor_focus = None;
            s.editor_conflict = None;
            s.save_in_flight = false;
            s.cas_modal = None;
            s.draft_proposal = None;
            s.active_execution_status = None;
            s.active_decision_id = None;
            s.last_error = None;
            s.status_notice = None;
            s.selected_repo_id = Some(repository_id.clone());
            s.selected_prd_id = prd_id.clone();
            s.selected_task_id = Some(task_id.clone());
            s.active_lens = ActiveLens::Workspace;
            s.editing_prd = false;
            cx.notify();
        });
        if let Some(bridge) = &self.bridge {
            bridge.send(RuntimeCommand::SelectRepository {
                repository_id: repository_id.clone(),
                prd_id: prd_id.clone(),
            });
            bridge.send(RuntimeCommand::LoadTaskInspection {
                repository_id,
                prd_id,
                task_id,
            });
        }
        cx.notify();
    }

    pub fn open_inbox_decision(
        &mut self,
        repository_id: String,
        prd_id: String,
        cx: &mut Context<Self>,
    ) {
        self.state.update(cx, |s, cx| {
            if s.selected_repo_id.as_deref() != Some(repository_id.as_str()) {
                s.snapshot = None;
                s.active_prd = None;
                s.bundles = None;
                s.conflicts = None;
                s.merge_check = None;
                s.selected_task_id = None;
                s.active_capabilities_status = None;
            } else if s.selected_prd_id != prd_id {
                s.active_prd = None;
                s.bundles = None;
                s.conflicts = None;
                s.merge_check = None;
                s.selected_task_id = None;
            }
            s.active_inspection = None;
            s.task_draft = None;
            s.prd_draft = None;
            s.editor_focus = None;
            s.editor_conflict = None;
            s.save_in_flight = false;
            s.cas_modal = None;
            s.draft_proposal = None;
            s.active_execution_status = None;
            s.active_decision_id = None;
            s.last_error = None;
            s.status_notice = None;
            s.selected_repo_id = Some(repository_id.clone());
            s.selected_prd_id = prd_id.clone();
            s.active_lens = ActiveLens::Workspace;
            s.editing_prd = true;
            s.right_tab = RightPaneTab::ReviewEvidence;
            cx.notify();
        });
        if let Some(bridge) = &self.bridge {
            bridge.send(RuntimeCommand::SelectRepository {
                repository_id,
                prd_id,
            });
        }
        cx.notify();
    }

    pub fn toggle_stage(&mut self, stage: String, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.toggle_stage(&stage);
            cx.notify();
        });
        cx.notify();
    }

    pub fn open_prd_editor(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.editing_prd = true;
            s.board_expanded = false;
            s.right_tab = RightPaneTab::Document;
            s.palette_open = false;
            s.editor_conflict = None;
            s.active_decision_id = None;
            if s.prd_draft.is_none()
                && let Some(doc) = &s.active_prd
            {
                s.prd_draft = Some(crate::editor::PrdDraft::from_document(doc));
            }
            s.editor_focus = if s.prd_draft.is_some() && s.active_prd_editable() {
                Some(EditorFocusField::PrdMarkdown)
            } else {
                None
            };
            cx.notify();
        });
        cx.notify();
    }

    pub fn set_right_tab(&mut self, tab: RightPaneTab, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.right_tab = tab;
            s.editor_focus = None;
            s.active_decision_id = None;
            cx.notify();
        });
        cx.notify();
    }

    pub fn set_editor_focus(&mut self, field: Option<EditorFocusField>, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            let editable = match field {
                Some(EditorFocusField::PrdMarkdown) => s.active_prd_editable(),
                Some(_) => s.active_task_editable(),
                None => true,
            };
            if editable {
                s.editor_focus = field;
                s.active_decision_id = None;
                cx.notify();
            }
        });
        cx.notify();
    }

    pub fn focus_decision_input(&mut self, decision_id: String, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.active_decision_id = Some(decision_id);
            s.editor_focus = None;
            cx.notify();
        });
        cx.notify();
    }

    pub fn cycle_task_priority(&mut self, cx: &mut Context<Self>) {
        let draft = self.state.update(cx, |s, cx| {
            if !s.active_task_editable() {
                return None;
            }
            if let Some(d) = &mut s.task_draft {
                d.cycle_priority();
                cx.notify();
                Some(d.clone())
            } else {
                None
            }
        });
        if let (Some(bridge), Some(d)) = (&self.bridge, draft) {
            bridge.send(RuntimeCommand::SaveTaskDraft(d));
        }
        cx.notify();
    }

    pub fn save_active_draft(&mut self, cx: &mut Context<Self>) {
        let cmd = self.state.update(cx, |s, cx| {
            if s.palette_open
                || s.cas_modal.is_some()
                || s.settings.is_open
                || s.host_switcher.modal.is_open
                || s.save_in_flight
            {
                return None;
            }
            if s.editing_prd {
                if !s.active_prd_editable() {
                    return None;
                }
                let d = s.prd_draft.as_ref()?;
                if !d.dirty {
                    return None;
                }
                if d.markdown.trim().is_empty() {
                    s.last_error = Some("PRD markdown cannot be empty.".to_string());
                    cx.notify();
                    return None;
                }
                s.save_in_flight = true;
                cx.notify();
                Some(RuntimeCommand::RevisePrd {
                    repository_id: d.repository_id.clone(),
                    prd_id: d.prd_id.clone(),
                    request: d.build_revise_request(),
                })
            } else {
                if !s.active_task_editable() {
                    return None;
                }
                let d = s.task_draft.as_ref()?;
                if !d.dirty {
                    return None;
                }
                if d.title.trim().is_empty() {
                    s.last_error = Some("Task title cannot be empty.".to_string());
                    cx.notify();
                    return None;
                }
                s.save_in_flight = true;
                let request = d.build_revise_request(s.active_inspection.as_ref());
                cx.notify();
                Some(RuntimeCommand::ReviseTask {
                    repository_id: d.repository_id.clone(),
                    prd_id: d.prd_id.clone(),
                    task_id: d.task_id.clone(),
                    request,
                })
            }
        });
        if let (Some(bridge), Some(revise_cmd)) = (&self.bridge, cmd) {
            bridge.send(revise_cmd);
        }
        cx.notify();
    }

    pub fn rebase_active_draft(&mut self, cx: &mut Context<Self>) {
        let updated = self.state.update(cx, |s, cx| {
            s.editor_conflict = None;
            if s.editing_prd {
                if let (Some(d), Some(doc)) = (&mut s.prd_draft, &s.active_prd) {
                    d.rebase_onto_document(doc);
                    cx.notify();
                    return (None, Some(d.clone()));
                }
            } else if let (Some(d), Some(insp)) = (&mut s.task_draft, &s.active_inspection) {
                d.rebase_onto_inspection(insp);
                cx.notify();
                return (Some(d.clone()), None);
            }
            (None, None)
        });
        if let Some(bridge) = &self.bridge {
            if let Some(td) = updated.0 {
                bridge.send(RuntimeCommand::SaveTaskDraft(td));
            }
            if let Some(pd) = updated.1 {
                bridge.send(RuntimeCommand::SavePrdDraft(pd));
            }
        }
        cx.notify();
    }

    pub fn discard_active_draft(&mut self, cx: &mut Context<Self>) {
        let key = self.state.update(cx, |s, cx| {
            s.editor_conflict = None;
            s.draft_proposal = None;
            let k = if s.editing_prd {
                let k = s.prd_draft.as_ref().map(|d| DraftKey::Prd {
                    repository_id: d.repository_id.clone(),
                    prd_id: d.prd_id.clone(),
                });
                s.prd_draft = s.active_prd.as_ref().map(crate::editor::PrdDraft::from_document);
                k
            } else {
                let k = s.task_draft.as_ref().map(|d| DraftKey::Task {
                    repository_id: d.repository_id.clone(),
                    prd_id: d.prd_id.clone(),
                    task_id: d.task_id.clone(),
                });
                s.task_draft = s
                    .active_inspection
                    .as_ref()
                    .map(crate::editor::TaskDraft::from_inspection);
                k
            };
            cx.notify();
            k
        });
        if let (Some(bridge), Some(draft_key)) = (&self.bridge, key) {
            bridge.send(RuntimeCommand::DiscardDraft(draft_key));
        }
        cx.notify();
    }

    pub fn propose_draft_refinement(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            if !s.active_task_editable() {
                return;
            }
            if let Some(d) = &s.task_draft {
                s.draft_proposal = Some(DraftProposal::build_for_draft(d));
                cx.notify();
            }
        });
        cx.notify();
    }

    pub fn apply_draft_proposal(&mut self, cx: &mut Context<Self>) {
        let updated = self.state.update(cx, |s, cx| {
            if !s.active_task_editable() {
                return None;
            }
            if let (Some(proposal), Some(draft)) = (&mut s.draft_proposal, &mut s.task_draft)
                && !proposal.applied
            {
                proposal.apply_to_draft(draft);
                cx.notify();
                Some(draft.clone())
            } else {
                None
            }
        });
        if let (Some(bridge), Some(d)) = (&self.bridge, updated) {
            bridge.send(RuntimeCommand::SaveTaskDraft(d));
        }
        cx.notify();
    }

    pub fn dismiss_draft_proposal(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.draft_proposal = None;
            cx.notify();
        });
        cx.notify();
    }

    pub fn open_task_action_preview(&mut self, action: TaskActionKind, cx: &mut Context<Self>) {
        let target = self.state.update(cx, |s, cx| {
            let repo_id = s.selected_repo_id.clone()?;
            let prd_id = s.selected_prd_id.clone();
            let task_id = s.selected_task_id.clone()?;
            let Some(task_version) = s.snapshot.as_ref().and_then(|snap| {
                snap.workflow
                    .get("versions")
                    .and_then(|v| v.get(format!("{prd_id}:{task_id}").as_str()))
                    .and_then(|v| v.as_str())
                    .map(ToString::to_string)
            }) else {
                s.last_error = Some(format!(
                    "Task {task_id} has no workflow version token; refresh and retry."
                ));
                cx.notify();
                return None;
            };
            let tgt = CasPreviewTarget::TaskAction {
                repository_id: repo_id,
                prd_id,
                task_id,
                action,
                task_version,
            };
            s.cas_modal = Some(CasModalState::Loading {
                target: tgt.clone(),
                label: format!("Task {:?}", action),
            });
            cx.notify();
            Some(tgt)
        });
        if let (Some(bridge), Some(tgt)) = (&self.bridge, target) {
            bridge.send(RuntimeCommand::RequestCasPreview(tgt));
        }
        cx.notify();
    }

    pub fn open_claim_renew_preview(&mut self, cx: &mut Context<Self>) {
        let info = self.state.read_with(cx, |s, _| {
            let prd_id = s.selected_prd_id.clone();
            let task_id = s.selected_task_id.clone()?;
            let claim_id = s
                .active_inspection
                .as_ref()
                .and_then(|i| i.claim_telemetry.as_ref())
                .map(|t| t.claim_id.clone());
            Some((prd_id, task_id, claim_id))
        });
        if let Some((prd_id, task_id, claim_id)) = info {
            self.open_claim_renew_preview_for(prd_id, task_id, claim_id, cx);
        }
    }

    pub fn open_claim_renew_preview_for(
        &mut self,
        prd_id: String,
        task_id: String,
        claim_id: Option<String>,
        cx: &mut Context<Self>,
    ) {
        let target = self.state.update(cx, |s, cx| {
            let repo_id = s.selected_repo_id.clone()?;
            let tgt = CasPreviewTarget::ClaimRenew {
                repository_id: repo_id,
                prd_id,
                task_id: task_id.clone(),
                claim_id,
                lease_minutes: None,
            };
            s.cas_modal = Some(CasModalState::Loading {
                target: tgt.clone(),
                label: format!("Renew Claim ({task_id})"),
            });
            cx.notify();
            Some(tgt)
        });
        if let (Some(bridge), Some(tgt)) = (&self.bridge, target) {
            bridge.send(RuntimeCommand::RequestCasPreview(tgt));
        }
        cx.notify();
    }

    pub fn load_merge_check(&mut self, cx: &mut Context<Self>) {
        let info = self.state.read_with(cx, |s, _| {
            let prd_id = s.selected_prd_id.clone();
            let task_id = s.selected_task_id.clone()?;
            Some((prd_id, task_id))
        });
        if let Some((prd_id, task_id)) = info {
            self.load_merge_check_for(prd_id, task_id, cx);
        }
    }

    pub fn load_merge_check_for(
        &mut self,
        prd_id: String,
        task_id: String,
        cx: &mut Context<Self>,
    ) {
        let repo_id = self.state.update(cx, |s, cx| {
            if s.selected_prd_id != prd_id || s.selected_task_id.as_deref() != Some(task_id.as_str())
            {
                s.selected_prd_id = prd_id.clone();
                s.selected_task_id = Some(task_id.clone());
                s.active_inspection = None;
                s.merge_check = None;
            }
            cx.notify();
            s.selected_repo_id.clone()
        });
        if let (Some(bridge), Some(repository_id)) = (&self.bridge, repo_id) {
            bridge.send(RuntimeCommand::LoadTaskInspection {
                repository_id: repository_id.clone(),
                prd_id: prd_id.clone(),
                task_id: task_id.clone(),
            });
            bridge.send(RuntimeCommand::LoadMergeCheck {
                repository_id,
                prd_id,
                task_id,
            });
        }
        cx.notify();
    }

    pub fn select_claim_task(
        &mut self,
        prd_id: String,
        task_id: String,
        cx: &mut Context<Self>,
    ) {
        let repo_id = self.state.update(cx, |s, cx| {
            if s.selected_prd_id != prd_id {
                s.active_prd = None;
                s.bundles = None;
            }
            s.selected_prd_id = prd_id.clone();
            s.selected_task_id = Some(task_id.clone());
            s.active_inspection = None;
            s.merge_check = None;
            s.task_draft = None;
            s.editing_prd = false;
            s.active_lens = ActiveLens::Workspace;
            s.right_tab = RightPaneTab::ReviewEvidence;
            cx.notify();
            s.selected_repo_id.clone()
        });
        if let (Some(bridge), Some(repository_id)) = (&self.bridge, repo_id) {
            bridge.send(RuntimeCommand::LoadPrd {
                repository_id: repository_id.clone(),
                prd_id: prd_id.clone(),
            });
            bridge.send(RuntimeCommand::LoadTaskInspection {
                repository_id: repository_id.clone(),
                prd_id: prd_id.clone(),
                task_id: task_id.clone(),
            });
            bridge.send(RuntimeCommand::LoadMergeCheck {
                repository_id,
                prd_id,
                task_id,
            });
        }
        cx.notify();
    }

    pub fn open_prd_action_preview(
        &mut self,
        action: PrdActionKind,
        decision_id: Option<String>,
        cx: &mut Context<Self>,
    ) {
        let target = self.state.update(cx, |s, cx| {
            let repo_id = s.selected_repo_id.clone()?;
            let prd = s.active_prd.as_ref()?;
            let resolution = decision_id
                .as_deref()
                .map(|id| s.decision_input(&repo_id, &prd.prd_id, id).trim().to_string())
                .filter(|r| !r.is_empty());
            if matches!(action, PrdActionKind::ResolveDecision) && resolution.is_none() {
                s.last_error = Some("Enter a decision resolution before previewing.".to_string());
                cx.notify();
                return None;
            }
            let tgt = CasPreviewTarget::PrdAction {
                repository_id: repo_id,
                prd_id: prd.prd_id.clone(),
                action,
                expected_revision: prd.revision,
                decision_id,
                resolution,
            };
            s.cas_modal = Some(CasModalState::Loading {
                target: tgt.clone(),
                label: format!("PRD {:?}", action),
            });
            cx.notify();
            Some(tgt)
        });
        if let (Some(bridge), Some(tgt)) = (&self.bridge, target) {
            bridge.send(RuntimeCommand::RequestCasPreview(tgt));
        }
        cx.notify();
    }

    pub fn open_execution_preview(
        &mut self,
        operation: ExecutionPreviewOperation,
        cx: &mut Context<Self>,
    ) {
        let target = self.state.update(cx, |s, cx| {
            let repo_id = s.selected_repo_id.clone()?;
            let prd_id = s.selected_prd_id.clone();
            let task_id = s.selected_task_id.clone()?;
            let Some(task_version) = s.snapshot.as_ref().and_then(|snap| {
                snap.workflow
                    .get("versions")
                    .and_then(|v| v.get(format!("{prd_id}:{task_id}").as_str()))
                    .and_then(|v| v.as_str())
                    .map(ToString::to_string)
            }) else {
                s.last_error = Some(format!(
                    "Task {task_id} has no workflow version token; refresh and retry."
                ));
                cx.notify();
                return None;
            };
            let prior_inspection_id = match operation {
                ExecutionPreviewOperation::Continue => {
                    let stored_task_id = if prd_id == "default" {
                        task_id.clone()
                    } else {
                        format!("{prd_id}:{task_id}")
                    };
                    let prior = s.active_execution_status.as_ref().filter(|st| {
                        (st.task_id.as_deref() == Some(task_id.as_str())
                            || st.task_id.as_deref() == Some(stored_task_id.as_str()))
                            && st.continuation.state == anvil_client::ContinuationState::RequiresPreview
                    });
                    let Some(st) = prior else {
                        s.last_error = Some(
                            "No continuable prior execution inspection is available for this task."
                                .to_string(),
                        );
                        cx.notify();
                        return None;
                    };
                    Some(st.inspection_id.clone())
                }
                ExecutionPreviewOperation::Run => None,
            };
            let tgt = CasPreviewTarget::Execution {
                repository_id: repo_id,
                prd_id,
                task_id,
                operation,
                task_version,
                prior_inspection_id,
            };
            s.cas_modal = Some(CasModalState::Loading {
                target: tgt.clone(),
                label: format!("Execution {:?}", operation),
            });
            cx.notify();
            Some(tgt)
        });
        if let (Some(bridge), Some(tgt)) = (&self.bridge, target) {
            bridge.send(RuntimeCommand::RequestCasPreview(tgt));
        }
        cx.notify();
    }

    pub fn open_execution_metadata_preview(&mut self, cx: &mut Context<Self>) {
        let target = self.state.update(cx, |s, cx| {
            let repo_id = s.selected_repo_id.clone()?;
            let tgt = CasPreviewTarget::ExecutionMetadata {
                repository_id: repo_id,
            };
            s.cas_modal = Some(CasModalState::Loading {
                target: tgt.clone(),
                label: "Execution Metadata".to_string(),
            });
            cx.notify();
            Some(tgt)
        });
        if let (Some(bridge), Some(tgt)) = (&self.bridge, target) {
            bridge.send(RuntimeCommand::RequestCasPreview(tgt));
        }
        cx.notify();
    }

    pub fn select_cas_resolution(&mut self, res_id: &str, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            if let Some(CasModalState::Ready(ready)) = &mut s.cas_modal
                && !ready.submitting
                && ready.outcome_unknown_banner.is_none()
            {
                ready.select_resolution_id(res_id);
                ready.error_banner = None;
                cx.notify();
            }
        });
        cx.notify();
    }

    pub fn focus_cas_field(&mut self, field: CasModalFocusField, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            if let Some(CasModalState::Ready(ready)) = &mut s.cas_modal
                && !ready.submitting
                && ready.outcome_unknown_banner.is_none()
            {
                ready.focus_field = field;
                cx.notify();
            }
        });
        cx.notify();
    }

    pub fn confirm_cas_modal(&mut self, cx: &mut Context<Self>) {
        let cmd = self.state.update(cx, |s, cx| {
            let Some(CasModalState::Ready(ready)) = &mut s.cas_modal else {
                return None;
            };
            if let Some(err) = ready.validation_error() {
                ready.error_banner = Some(err.to_string());
                cx.notify();
                return None;
            }
            if ready.submitting {
                return None;
            }
            ready.submitting = true;
            ready.error_banner = None;
            let cmd = RuntimeCommand::ConfirmCas {
                target: ready.target.clone(),
                preview_id: ready.preview_id.clone(),
                reason: Some(ready.reason.trim().to_string()).filter(|r| !r.is_empty()),
                resolution: ready.selected_resolution,
                duplicate_of: if ready.needs_duplicate_of() {
                    Some(ready.duplicate_of.trim().to_string()).filter(|d| !d.is_empty())
                } else {
                    None
                },
            };
            cx.notify();
            Some(cmd)
        });
        if let (Some(bridge), Some(confirm_cmd)) = (&self.bridge, cmd) {
            bridge.send(confirm_cmd);
        }
        cx.notify();
    }

    pub fn close_cas_modal(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            if matches!(&s.cas_modal, Some(CasModalState::Ready(ready)) if ready.submitting) {
                return;
            }
            s.cas_modal = None;
            s.active_decision_id = None;
            cx.notify();
        });
        cx.notify();
    }

    pub fn open_settings_modal(&mut self, cx: &mut Context<Self>) {
        let should_load = self.state.update(cx, |s, cx| {
            if s.cas_modal.is_some() || s.settings.busy || s.host_switcher.modal.is_open {
                return false;
            }
            s.palette_open = false;
            s.repo_dropdown_open = false;
            s.host_dropdown_open = false;
            s.editor_focus = None;
            s.active_decision_id = None;
            s.settings.open();
            cx.notify();
            true
        });
        if should_load && let Some(bridge) = &self.bridge {
            bridge.send(RuntimeCommand::LoadSettings);
        }
        cx.notify();
    }

    pub fn close_settings_modal(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.settings.close();
            cx.notify();
        });
        cx.notify();
    }

    pub fn set_settings_provider(
        &mut self,
        provider: LlmProviderNameV2,
        cx: &mut Context<Self>,
    ) {
        self.state.update(cx, |s, cx| {
            if s.settings.busy || !s.settings.is_writable() {
                return;
            }
            let allow_api = s.settings.draft.as_ref().is_some_and(|d| d.llm_allow_api);
            if crate::settings::is_api_token_provider(provider) && !allow_api {
                return;
            }
            if let Some(draft) = &mut s.settings.draft {
                draft.llm_provider = Some(provider);
                s.settings.mark_dirty();
                cx.notify();
            }
        });
        cx.notify();
    }

    pub fn toggle_settings_allow_api(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            if s.settings.busy || !s.settings.is_writable() {
                return;
            }
            if let Some(draft) = &mut s.settings.draft {
                draft.llm_allow_api = !draft.llm_allow_api;
                s.settings.mark_dirty();
                cx.notify();
            }
        });
        cx.notify();
    }

    pub fn set_settings_tier(&mut self, tier: Option<LlmTierNameV2>, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            if s.settings.busy || !s.settings.is_writable() {
                return;
            }
            if let Some(draft) = &mut s.settings.draft {
                draft.llm_tier = tier;
                s.settings.mark_dirty();
                cx.notify();
            }
        });
        cx.notify();
    }

    pub fn set_settings_effort(
        &mut self,
        effort: LlmReasoningEffortV2,
        cx: &mut Context<Self>,
    ) {
        self.state.update(cx, |s, cx| {
            if s.settings.busy || !s.settings.is_writable() {
                return;
            }
            if let Some(draft) = &mut s.settings.draft {
                draft.llm_reasoning_effort = effort;
                s.settings.mark_dirty();
                cx.notify();
            }
        });
        cx.notify();
    }

    pub fn toggle_settings_auto_expand(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            if s.settings.busy || !s.settings.is_writable() {
                return;
            }
            if let Some(draft) = &mut s.settings.draft {
                draft.auto_expand = !draft.auto_expand;
                s.settings.mark_dirty();
                cx.notify();
            }
        });
        cx.notify();
    }

    pub fn set_settings_auto_expand_threshold(
        &mut self,
        threshold: u64,
        cx: &mut Context<Self>,
    ) {
        self.state.update(cx, |s, cx| {
            if s.settings.busy || !s.settings.is_writable() {
                return;
            }
            if let Some(draft) = &mut s.settings.draft {
                draft.auto_expand_threshold = threshold.clamp(1, 5);
                s.settings.mark_dirty();
                cx.notify();
            }
        });
        cx.notify();
    }

    pub fn set_settings_score_ceiling(&mut self, ceiling: Option<u64>, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            if s.settings.busy || !s.settings.is_writable() {
                return;
            }
            if let Some(draft) = &mut s.settings.draft {
                draft.score_ceiling = ceiling.map(|c| c.clamp(1, 5));
                s.settings.mark_dirty();
                cx.notify();
            }
        });
        cx.notify();
    }

    pub fn focus_settings_field(&mut self, field: SettingsTextField, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            if s.settings.busy || !s.settings.is_writable() {
                return;
            }
            s.settings.active_text_field = Some(field);
            cx.notify();
        });
        cx.notify();
    }

    pub fn discard_settings_preview(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            if s.settings.busy {
                return;
            }
            s.settings.pending_preview = None;
            s.settings.error_message = None;
            cx.notify();
        });
        cx.notify();
    }

    pub fn preview_settings_update(&mut self, cx: &mut Context<Self>) {
        let req = self.state.update(cx, |s, cx| {
            if s.settings.busy || !s.settings.is_writable() {
                return None;
            }
            if s.settings.is_api_provider_blocked() {
                s.settings.error_message =
                    Some("Enable llm_allow_api before selecting an API-token provider.".to_string());
                cx.notify();
                return None;
            }
            let (Some(server), Some(draft)) = (&s.settings.settings, &s.settings.draft) else {
                return None;
            };
            let req = draft.build_preview_request(server)?;
            s.settings.busy = true;
            s.settings.conflict_detected = false;
            s.settings.error_message = None;
            s.settings.status_message = None;
            cx.notify();
            Some(req)
        });
        if let (Some(bridge), Some(preview_req)) = (&self.bridge, req) {
            bridge.send(RuntimeCommand::PreviewSettingsUpdate(Box::new(preview_req)));
        }
        cx.notify();
    }

    pub fn confirm_settings_update(&mut self, cx: &mut Context<Self>) {
        let preview_id = self.state.update(cx, |s, cx| {
            if s.settings.busy || !s.settings.is_writable() || s.settings.conflict_detected {
                return None;
            }
            let preview_id = s.settings.pending_preview.as_ref()?.preview_id.clone();
            s.settings.busy = true;
            s.settings.error_message = None;
            s.settings.status_message = None;
            cx.notify();
            Some(preview_id)
        });
        if let (Some(bridge), Some(id)) = (&self.bridge, preview_id) {
            bridge.send(RuntimeCommand::ConfirmSettingsUpdate { preview_id: id });
        }
        cx.notify();
    }

    pub fn open_score_modal(&mut self, cx: &mut Context<Self>) {
        let (repo_id, should_load_settings) = self.state.update(cx, |s, cx| {
            if s.cas_modal.is_some()
                || s.settings.is_open
                || s.host_switcher.modal.is_open
                || s.prd_create_modal.is_open
                || s.bundle_create_modal.is_open
                || s.bundle_checkpoint_modal.is_open
            {
                return (None, false);
            }
            s.palette_open = false;
            s.repo_dropdown_open = false;
            s.host_dropdown_open = false;
            s.score_modal.open(s.selected_task_id.is_some());
            cx.notify();
            (s.selected_repo_id.clone(), s.settings.harnesses.is_none())
        });
        if let Some(bridge) = &self.bridge {
            if should_load_settings {
                bridge.send(RuntimeCommand::LoadSettings);
            }
            if let Some(repository_id) = repo_id {
                bridge.send(RuntimeCommand::LoadScoreJobs { repository_id });
            }
        }
        cx.notify();
    }

    pub fn close_score_modal(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.score_modal.close();
            cx.notify();
        });
        cx.notify();
    }

    pub fn set_score_scope(&mut self, scope: ScoreScope, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.score_modal.scope = scope;
            s.score_modal.error_banner = None;
            cx.notify();
        });
        cx.notify();
    }

    pub fn toggle_score_rescore(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.score_modal.rescore = !s.score_modal.rescore;
            s.score_modal.error_banner = None;
            cx.notify();
        });
        cx.notify();
    }

    pub fn set_score_mode(
        &mut self,
        use_llm: bool,
        provider: Option<LlmProviderNameV2>,
        cx: &mut Context<Self>,
    ) {
        self.state.update(cx, |s, cx| {
            s.score_modal.use_llm = use_llm;
            s.score_modal.provider = provider;
            s.score_modal.focus_model = false;
            s.score_modal.error_banner = None;
            cx.notify();
        });
        cx.notify();
    }

    pub fn focus_score_model(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.score_modal.focus_model = true;
            cx.notify();
        });
        cx.notify();
    }

    pub fn set_score_effort(
        &mut self,
        effort: Option<LlmReasoningEffortV2>,
        cx: &mut Context<Self>,
    ) {
        self.state.update(cx, |s, cx| {
            s.score_modal.reasoning_effort = effort;
            s.score_modal.error_banner = None;
            cx.notify();
        });
        cx.notify();
    }

    pub fn request_score_preview(&mut self, cx: &mut Context<Self>) {
        let target = self.state.update(cx, |s, cx| match s.score_modal.build_target(s) {
            Ok(tgt) => {
                s.score_modal.close();
                s.cas_modal = Some(CasModalState::Loading {
                    target: tgt.clone(),
                    label: "Score Tasks".to_string(),
                });
                cx.notify();
                Some(tgt)
            }
            Err(err) => {
                s.score_modal.error_banner = Some(err);
                cx.notify();
                None
            }
        });
        if let (Some(bridge), Some(tgt)) = (&self.bridge, target) {
            bridge.send(RuntimeCommand::RequestCasPreview(tgt));
        }
        cx.notify();
    }

    pub fn request_plan_preview(&mut self, cx: &mut Context<Self>) {
        let target = self.state.update(cx, |s, cx| {
            let repo_id = s.selected_repo_id.clone()?;
            let expected_rev = s
                .active_prd
                .as_ref()
                .filter(|p| p.prd_id == s.selected_prd_id)
                .map(|p| p.revision);
            let expected_digest = s
                .active_prd
                .as_ref()
                .filter(|p| p.prd_id == s.selected_prd_id)
                .and_then(|p| p.source_digest.clone());
            let tgt = CasPreviewTarget::Plan {
                repository_id: repo_id,
                prd_id: Some(s.selected_prd_id.clone()),
                expected_prd_revision: expected_rev,
                expected_source_digest: expected_digest,
                use_llm: false,
                provider: None,
                model: None,
                reasoning_effort: None,
                propose_bundles: false,
            };
            s.cas_modal = Some(CasModalState::Loading {
                target: tgt.clone(),
                label: format!("Plan PRD {}", s.selected_prd_id),
            });
            cx.notify();
            Some(tgt)
        });
        if let (Some(bridge), Some(tgt)) = (&self.bridge, target) {
            bridge.send(RuntimeCommand::RequestCasPreview(tgt));
        }
        cx.notify();
    }

    pub fn request_review_tasks_preview(&mut self, cx: &mut Context<Self>) {
        let target = self.state.update(cx, |s, cx| {
            let repo_id = s.selected_repo_id.clone()?;
            let tgt = CasPreviewTarget::ReviewTasks {
                repository_id: repo_id,
                prd_id: Some(s.selected_prd_id.clone()),
                all_prds: false,
                task_ids: None,
            };
            s.cas_modal = Some(CasModalState::Loading {
                target: tgt.clone(),
                label: format!("Promote Ready Tasks ({})", s.selected_prd_id),
            });
            cx.notify();
            Some(tgt)
        });
        if let (Some(bridge), Some(tgt)) = (&self.bridge, target) {
            bridge.send(RuntimeCommand::RequestCasPreview(tgt));
        }
        cx.notify();
    }

    pub fn open_prd_create_modal(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            if s.cas_modal.is_some()
                || s.settings.is_open
                || s.host_switcher.modal.is_open
                || s.score_modal.is_open
                || s.bundle_create_modal.is_open
                || s.bundle_checkpoint_modal.is_open
            {
                return;
            }
            s.palette_open = false;
            s.prd_create_modal.open();
            cx.notify();
        });
        cx.notify();
    }

    pub fn close_prd_create_modal(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.prd_create_modal.close();
            cx.notify();
        });
        cx.notify();
    }

    pub fn focus_prd_create_field(&mut self, field: PrdCreateField, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.prd_create_modal.focused_field = field;
            cx.notify();
        });
        cx.notify();
    }

    pub fn request_prd_create_preview(&mut self, cx: &mut Context<Self>) {
        let target = self.state.update(cx, |s, cx| {
            let Some(repo_id) = s.selected_repo_id.clone() else {
                s.prd_create_modal.error_banner =
                    Some("Select a repository before creating a PRD.".to_string());
                cx.notify();
                return None;
            };
            match s.prd_create_modal.build_target(&repo_id) {
                Ok(tgt) => {
                    s.prd_create_modal.close();
                    s.cas_modal = Some(CasModalState::Loading {
                        target: tgt.clone(),
                        label: "Create PRD".to_string(),
                    });
                    cx.notify();
                    Some(tgt)
                }
                Err(err) => {
                    s.prd_create_modal.error_banner = Some(err);
                    cx.notify();
                    None
                }
            }
        });
        if let (Some(bridge), Some(tgt)) = (&self.bridge, target) {
            bridge.send(RuntimeCommand::RequestCasPreview(tgt));
        }
        cx.notify();
    }

    pub fn open_bundle_create_modal(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            if s.cas_modal.is_some()
                || s.settings.is_open
                || s.host_switcher.modal.is_open
                || s.score_modal.is_open
                || s.prd_create_modal.is_open
                || s.bundle_checkpoint_modal.is_open
            {
                return;
            }
            s.palette_open = false;
            let next_num = s.bundles.as_ref().map(|b| b.plans.len() + 1).unwrap_or(1);
            let default_id = format!("B:{next_num:03}");
            let ready_ids: Vec<String> = s
                .tasks_for_active_prd()
                .into_iter()
                .filter(|t| t.status == "ready")
                .map(|t| t.task_id)
                .collect();
            s.bundle_create_modal.open(default_id, ready_ids);
            cx.notify();
        });
        cx.notify();
    }

    pub fn close_bundle_create_modal(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.bundle_create_modal.close();
            cx.notify();
        });
        cx.notify();
    }

    pub fn focus_bundle_create_field(
        &mut self,
        field: BundleCreateField,
        cx: &mut Context<Self>,
    ) {
        self.state.update(cx, |s, cx| {
            s.bundle_create_modal.focused_field = field;
            cx.notify();
        });
        cx.notify();
    }

    pub fn toggle_bundle_create_task(&mut self, task_id: String, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.bundle_create_modal.toggle_task(&task_id);
            cx.notify();
        });
        cx.notify();
    }

    pub fn request_bundle_create_preview(&mut self, cx: &mut Context<Self>) {
        let target = self.state.update(cx, |s, cx| {
            let Some(repo_id) = s.selected_repo_id.clone() else {
                s.bundle_create_modal.error_banner =
                    Some("Select a repository before creating a bundle.".to_string());
                cx.notify();
                return None;
            };
            match s
                .bundle_create_modal
                .build_target(&repo_id, &s.selected_prd_id)
            {
                Ok(tgt) => {
                    s.bundle_create_modal.close();
                    s.cas_modal = Some(CasModalState::Loading {
                        target: tgt.clone(),
                        label: "Create Bundle".to_string(),
                    });
                    cx.notify();
                    Some(tgt)
                }
                Err(err) => {
                    s.bundle_create_modal.error_banner = Some(err);
                    cx.notify();
                    None
                }
            }
        });
        if let (Some(bridge), Some(tgt)) = (&self.bridge, target) {
            bridge.send(RuntimeCommand::RequestCasPreview(tgt));
        }
        cx.notify();
    }

    pub fn open_bundle_checkpoint_modal(&mut self, bundle_id: String, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            if s.cas_modal.is_some()
                || s.settings.is_open
                || s.host_switcher.modal.is_open
                || s.score_modal.is_open
                || s.prd_create_modal.is_open
                || s.bundle_create_modal.is_open
            {
                return;
            }
            s.palette_open = false;
            s.bundle_checkpoint_modal.open(bundle_id);
            cx.notify();
        });
        cx.notify();
    }

    pub fn close_bundle_checkpoint_modal(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.bundle_checkpoint_modal.close();
            cx.notify();
        });
        cx.notify();
    }

    pub fn focus_bundle_checkpoint_field(
        &mut self,
        field: BundleCheckpointField,
        cx: &mut Context<Self>,
    ) {
        self.state.update(cx, |s, cx| {
            s.bundle_checkpoint_modal.focused_field = field;
            cx.notify();
        });
        cx.notify();
    }

    pub fn request_bundle_checkpoint_preview(&mut self, cx: &mut Context<Self>) {
        let target = self.state.update(cx, |s, cx| {
            let Some(repo_id) = s.selected_repo_id.clone() else {
                s.bundle_checkpoint_modal.error_banner =
                    Some("Select a repository before checkpointing a bundle.".to_string());
                cx.notify();
                return None;
            };
            match s.bundle_checkpoint_modal.build_target(&repo_id) {
                Ok(tgt) => {
                    s.bundle_checkpoint_modal.close();
                    s.cas_modal = Some(CasModalState::Loading {
                        target: tgt.clone(),
                        label: "Checkpoint Bundle".to_string(),
                    });
                    cx.notify();
                    Some(tgt)
                }
                Err(err) => {
                    s.bundle_checkpoint_modal.error_banner = Some(err);
                    cx.notify();
                    None
                }
            }
        });
        if let (Some(bridge), Some(tgt)) = (&self.bridge, target) {
            bridge.send(RuntimeCommand::RequestCasPreview(tgt));
        }
        cx.notify();
    }

    pub fn toggle_theme(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.toggle_theme();
            cx.notify();
        });
        cx.notify();
    }

    pub fn toggle_rail(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.toggle_rail();
            cx.notify();
        });
        cx.notify();
    }

    pub fn toggle_palette(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            if s.cas_modal.is_some()
                || s.settings.is_open
                || s.host_switcher.modal.is_open
                || s.score_modal.is_open
                || s.prd_create_modal.is_open
                || s.bundle_create_modal.is_open
                || s.bundle_checkpoint_modal.is_open
            {
                return;
            }
            s.toggle_palette();
            cx.notify();
        });
        cx.notify();
    }

    pub fn close_palette(&mut self, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.palette_open = false;
            cx.notify();
        });
        cx.notify();
    }

    pub fn move_palette(&mut self, delta: isize, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.move_palette_selection(delta);
            cx.notify();
        });
        cx.notify();
    }

    pub fn confirm_palette(&mut self, cx: &mut Context<Self>) {
        let action = self.state.read_with(cx, |s, _| s.selected_palette_action());
        if let Some(act) = action {
            self.execute_palette_action(act, cx);
        } else {
            self.close_palette(cx);
        }
    }

    pub fn handle_key_down(&mut self, ev: &KeyDownEvent, cx: &mut Context<Self>) {
        let mods = &ev.keystroke.modifiers;
        if mods.control || mods.platform || mods.alt || mods.function {
            return;
        }
        let is_backspace = ev.keystroke.key == "backspace";
        let is_enter = ev.keystroke.key == "enter";
        let raw_text = ev
            .keystroke
            .key_char
            .as_deref()
            .unwrap_or(ev.keystroke.key.as_str());
        let mut chars = raw_text.chars();
        let typed_char = match (chars.next(), chars.next()) {
            (Some(ch), None) if !ch.is_control() => Some(ch),
            _ => None,
        };

        let mut save_task_draft = None;
        let mut save_prd_draft = None;
        let handled = self.state.update(cx, |s, cx| {
            if s.palette_open {
                if is_backspace {
                    s.pop_palette_char();
                    cx.notify();
                    return true;
                }
                if let Some(ch) = typed_char {
                    s.push_palette_char(ch);
                    cx.notify();
                    return true;
                }
                return false;
            }

            if let Some(modal) = &mut s.cas_modal {
                if let CasModalState::Ready(ready) = modal
                    && !ready.submitting
                    && ready.outcome_unknown_banner.is_none()
                {
                    let target_dup = ready.needs_duplicate_of()
                        && (ready.focus_field == CasModalFocusField::DuplicateOf
                            || !ready.requires_reason);
                    if target_dup {
                        if is_backspace {
                            ready.duplicate_of.pop();
                            ready.error_banner = None;
                            cx.notify();
                            return true;
                        }
                        if let Some(ch) = typed_char {
                            ready.duplicate_of.push(ch);
                            ready.error_banner = None;
                            cx.notify();
                            return true;
                        }
                    } else if ready.requires_reason {
                        if is_backspace {
                            ready.reason.pop();
                            ready.error_banner = None;
                            cx.notify();
                            return true;
                        }
                        if let Some(ch) = typed_char {
                            ready.reason.push(ch);
                            ready.error_banner = None;
                            cx.notify();
                            return true;
                        }
                    }
                }
                return false;
            }

            if s.settings.is_open {
                if is_backspace {
                    if s.settings.pop_char() {
                        cx.notify();
                        return true;
                    }
                    return false;
                }
                if let Some(ch) = typed_char
                    && s.settings.push_char(ch)
                {
                    cx.notify();
                    return true;
                }
                return false;
            }

            if s.host_switcher.modal.is_open {
                if is_backspace {
                    if s.host_switcher.modal.pop_char() {
                        cx.notify();
                        return true;
                    }
                    return false;
                }
                if let Some(ch) = typed_char
                    && s.host_switcher.modal.push_char(ch)
                {
                    cx.notify();
                    return true;
                }
                return false;
            }

            if s.score_modal.is_open {
                if is_backspace {
                    if s.score_modal.pop_char() {
                        cx.notify();
                        return true;
                    }
                    return false;
                }
                if let Some(ch) = typed_char
                    && s.score_modal.push_char(ch)
                {
                    cx.notify();
                    return true;
                }
                return false;
            }

            if s.prd_create_modal.is_open {
                if is_backspace {
                    if s.prd_create_modal.pop_char() {
                        cx.notify();
                        return true;
                    }
                    return false;
                }
                if let Some(ch) = typed_char
                    && s.prd_create_modal.push_char(ch)
                {
                    cx.notify();
                    return true;
                }
                return false;
            }

            if s.bundle_create_modal.is_open {
                if is_backspace {
                    if s.bundle_create_modal.pop_char() {
                        cx.notify();
                        return true;
                    }
                    return false;
                }
                if let Some(ch) = typed_char
                    && s.bundle_create_modal.push_char(ch)
                {
                    cx.notify();
                    return true;
                }
                return false;
            }

            if s.bundle_checkpoint_modal.is_open {
                if is_backspace {
                    if s.bundle_checkpoint_modal.pop_char() {
                        cx.notify();
                        return true;
                    }
                    return false;
                }
                if let Some(ch) = typed_char
                    && s.bundle_checkpoint_modal.push_char(ch)
                {
                    cx.notify();
                    return true;
                }
                return false;
            }

            if let Some(dec_id) = s.active_decision_id.clone() {
                let repo_id = s.selected_repo_id.clone().unwrap_or_default();
                let prd_id = s.selected_prd_id.clone();
                let entry = s.decision_inputs.entry((repo_id, prd_id, dec_id)).or_default();
                if is_backspace {
                    entry.pop();
                    cx.notify();
                    return true;
                }
                if let Some(ch) = typed_char {
                    entry.push(ch);
                    cx.notify();
                    return true;
                }
                return false;
            }

            if let Some(field) = s.editor_focus {
                if field == EditorFocusField::PrdMarkdown {
                    if !s.active_prd_editable() {
                        return false;
                    }
                    if let Some(prd_draft) = &mut s.prd_draft {
                        let prev = prd_draft.clone();
                        if is_backspace {
                            prd_draft.backspace();
                        } else if is_enter {
                            prd_draft.append_char('\n');
                        } else if let Some(ch) = typed_char {
                            prd_draft.append_char(ch);
                        } else {
                            return false;
                        }
                        if *prd_draft != prev {
                            save_prd_draft = Some(prd_draft.clone());
                            cx.notify();
                        }
                        return true;
                    }
                } else {
                    if !s.active_task_editable() {
                        return false;
                    }
                    if let Some(task_draft) = &mut s.task_draft {
                        let prev = task_draft.clone();
                        if is_backspace {
                            task_draft.backspace(field);
                        } else if is_enter
                            && matches!(
                                field,
                                EditorFocusField::TaskDescription
                                    | EditorFocusField::TaskCriteria
                                    | EditorFocusField::TaskVerification
                                    | EditorFocusField::TaskFiles
                                    | EditorFocusField::TaskNote
                            )
                        {
                            task_draft.append_char(field, '\n');
                        } else if let Some(ch) = typed_char {
                            task_draft.append_char(field, ch);
                        } else {
                            return false;
                        }
                        if *task_draft != prev {
                            save_task_draft = Some(task_draft.clone());
                            cx.notify();
                        }
                        return true;
                    }
                }
            }
            false
        });

        if let Some(bridge) = &self.bridge {
            if let Some(td) = save_task_draft {
                bridge.send(RuntimeCommand::SaveTaskDraft(td));
            }
            if let Some(pd) = save_prd_draft {
                bridge.send(RuntimeCommand::SavePrdDraft(pd));
            }
        }
        if handled {
            cx.notify();
        }
    }

    pub fn refresh_state(&mut self, cx: &mut Context<Self>) {
        let (repository_id, prd_id, task_id, lens) = self.state.read_with(cx, |s, _| {
            (
                s.selected_repo_id.clone(),
                s.selected_prd_id.clone(),
                s.selected_task_id.clone(),
                s.active_lens,
            )
        });
        if let Some(bridge) = &self.bridge {
            if lens == ActiveLens::Claims
                && let Some(repo_id) = repository_id.clone()
            {
                bridge.send(RuntimeCommand::LoadConflicts {
                    repository_id: repo_id,
                    prd_id: Some(prd_id.clone()),
                });
            }
            bridge.send(RuntimeCommand::RefreshAll {
                repository_id,
                prd_id,
                task_id,
            });
        }
    }

    pub fn execute_palette_action(&mut self, action: PaletteAction, cx: &mut Context<Self>) {
        match action {
            PaletteAction::SwitchLens(lens) => self.switch_lens(lens, cx),
            PaletteAction::SwitchView(view) => self.switch_view(view, cx),
            PaletteAction::ToggleBoardExpanded => self.toggle_board_expanded(cx),
            PaletteAction::ToggleTheme => self.toggle_theme(cx),
            PaletteAction::ToggleRail => self.toggle_rail(cx),
            PaletteAction::SelectRepository(repo) => self.select_repo(repo, cx),
            PaletteAction::SelectTask(task) => self.select_task(task, cx),
            PaletteAction::OpenPrdEditor => self.open_prd_editor(cx),
            PaletteAction::OpenSettings => self.open_settings_modal(cx),
            PaletteAction::OpenHostManager => self.open_host_modal(cx),
            PaletteAction::OpenHostDiagnostics => self.open_host_diagnostics(cx),
            PaletteAction::OpenScorePanel => self.open_score_modal(cx),
            PaletteAction::OpenCreatePrd => self.open_prd_create_modal(cx),
            PaletteAction::PreviewPlan => self.request_plan_preview(cx),
            PaletteAction::PreviewPromoteReady => self.request_review_tasks_preview(cx),
            PaletteAction::OpenCreateBundle => self.open_bundle_create_modal(cx),
            PaletteAction::SwitchHost(host_id) => self.switch_to_host(host_id, cx),
        }
    }
}

impl Focusable for WorkbenchShell {
    fn focus_handle(&self, _cx: &App) -> FocusHandle {
        self.focus_handle.clone()
    }
}

impl Render for WorkbenchShell {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let state = self.state.read(cx).clone();
        let palette = state.active_palette();
        let titlebar_height = state.design.layout.titlebar_height;
        let split_pct = state.split_percent;
        let viewport_width: f32 = window.viewport_size().width.into();
        let rail_w = if state.rail_collapsed {
            0.0
        } else {
            state.design.layout.rail_width
        };

        let workspace_w = (viewport_width - rail_w - 5.0).max(0.0);
        let min_left = state.design.layout.left_pane_min_width;
        let max_left = (workspace_w - state.design.layout.right_pane_min_width).max(min_left);
        let left_width = (workspace_w * (split_pct / 100.0)).clamp(min_left, max_left);

        let rail_elem = if !state.rail_collapsed {
            Some(rail::render_rail(&state, palette, cx))
        } else {
            None
        };
        let left_elem = left_pane::render_left_pane(&state, palette, cx);
        let right_elem = render_right_pane(&state, palette, cx);
        let palette_overlay = if state.palette_open {
            Some(left_pane::render_command_palette(&state, palette, cx))
        } else {
            None
        };
        let cas_overlay = cas_modal::render_cas_modal(&state, palette, cx);
        let settings_overlay = settings::render_settings_modal(&state, palette, cx);
        let host_overlay = hosts::render_host_modal(&state, palette, cx);
        let score_overlay = render_score_modal(&state, palette, cx);
        let prd_create_overlay = render_prd_create_modal(&state, palette, cx);
        let bundle_create_overlay = render_bundle_create_modal(&state, palette, cx);
        let bundle_checkpoint_overlay = render_bundle_checkpoint_modal(&state, palette, cx);
        let active_host_badge = state
            .host_switcher
            .active_profile()
            .map(|h| h.label.clone())
            .unwrap_or_else(|| "Local Controller".to_string());

        let titlebar = div()
            .id("workbench-titlebar")
            .h(px(titlebar_height))
            .w_full()
            .flex()
            .items_center()
            .justify_between()
            .px(px(16.0))
            .pl(px(80.0))
            .bg(palette.bg_rail)
            .border_b_1()
            .border_color(palette.border_subtle)
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap(px(8.0))
                    .child(
                        div()
                            .id("titlebar-rail-toggle")
                            .px(px(6.0))
                            .py(px(2.0))
                            .rounded(px(palette.radius_px))
                            .border_1()
                            .border_color(palette.border_subtle)
                            .bg(palette.bg_card)
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_secondary)
                            .cursor_pointer()
                            .on_mouse_down(
                                MouseButton::Left,
                                cx.listener(|shell, _, _, cx| shell.toggle_rail(cx)),
                            )
                            .child(if state.rail_collapsed { "Show Rail" } else { "Rail" }),
                    )
                    .child(
                        div()
                            .text_size(px(state.design.typography.base))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(palette.ink_primary)
                            .child("Anvil Workbench"),
                    )
                    .child(
                        div()
                            .id("titlebar-host-badge")
                            .px(px(6.0))
                            .py(px(2.0))
                            .rounded(px(palette.radius_px))
                            .border_1()
                            .border_color(palette.border_subtle)
                            .bg(palette.bg_card)
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_secondary)
                            .cursor_pointer()
                            .on_mouse_down(
                                MouseButton::Left,
                                cx.listener(|shell, _, _, cx| shell.open_host_modal(cx)),
                            )
                            .child(active_host_badge),
                    ),
            )
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap(px(8.0))
                    .child(
                        div()
                            .id("titlebar-palette-btn")
                            .px(px(8.0))
                            .py(px(3.0))
                            .rounded(px(palette.radius_px))
                            .border_1()
                            .border_color(palette.border_subtle)
                            .bg(palette.bg_card)
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_secondary)
                            .cursor_pointer()
                            .on_mouse_down(
                                MouseButton::Left,
                                cx.listener(|shell, _, _, cx| shell.toggle_palette(cx)),
                            )
                            .child("Cmd+K"),
                    ),
            );

        let mut split_container = div().flex_1().flex().flex_row().h_full().overflow_hidden();
        if let Some(rail) = rail_elem {
            split_container = split_container.child(rail);
        }

        let shell_move = cx.entity().clone();
        let shell_up = cx.entity().clone();
        let divider = div()
            .id("workbench-split-divider")
            .w(px(5.0))
            .flex_shrink_0()
            .h_full()
            .bg(palette.border_subtle)
            .cursor_col_resize()
            .on_mouse_down(
                MouseButton::Left,
                cx.listener(|shell, _, _, cx| {
                    shell.state.update(cx, |s, _| s.is_dragging_split = true);
                }),
            )
            .on_mouse_move_all(move |ev, phase, _hitbox, window, app| {
                if phase != DispatchPhase::Bubble || !shell_move.read(app).state.read(app).is_dragging_split {
                    return;
                }
                let vp_width: f32 = window.viewport_size().width.into();
                let px_x: f32 = ev.position.x.into();
                shell_move.update(app, |shell, cx| {
                    shell.state.update(cx, |s, cx| {
                        let rw = if s.rail_collapsed {
                            0.0
                        } else {
                            s.design.layout.rail_width
                        };
                        s.set_split_from_pointer(px_x, rw, (vp_width - rw - 5.0).max(1.0));
                        cx.notify();
                    });
                    cx.notify();
                });
            })
            .on_mouse_up_all(move |ev, phase, _hitbox, _window, app| {
                if phase == DispatchPhase::Capture
                    && ev.button == MouseButton::Left
                    && shell_up.read(app).state.read(app).is_dragging_split
                {
                    shell_up.update(app, |shell, cx| {
                        shell.state.update(cx, |s, _| s.is_dragging_split = false);
                    });
                }
            });

        let hide_right = state.active_lens == ActiveLens::Workspace
            && state.left_view == LeftViewMode::Columns
            && state.board_expanded;
        if hide_right {
            split_container = split_container
                .child(div().flex_1().min_w_0().h_full().overflow_hidden().child(left_elem));
        } else {
            split_container = split_container
                .child(div().w(px(left_width)).flex_shrink_0().h_full().child(left_elem))
                .child(divider)
                .child(div().flex_1().min_w_0().h_full().overflow_hidden().child(right_elem));
        }

        let key_ctx = if state.palette_open {
            PALETTE_KEY_CONTEXT
        } else if state.cas_modal.is_some() {
            CAS_MODAL_KEY_CONTEXT
        } else if state.settings.is_open {
            SETTINGS_MODAL_KEY_CONTEXT
        } else if state.host_switcher.modal.is_open {
            HOST_MODAL_KEY_CONTEXT
        } else if state.score_modal.is_open
            || state.prd_create_modal.is_open
            || state.bundle_create_modal.is_open
            || state.bundle_checkpoint_modal.is_open
        {
            OVERSEER_MODAL_KEY_CONTEXT
        } else if state.editor_focus.is_some() || state.active_decision_id.is_some() {
            EDITOR_KEY_CONTEXT
        } else {
            WORKBENCH_KEY_CONTEXT
        };

        let mut shell_div = div()
            .id("workbench-root")
            .size_full()
            .relative()
            .flex()
            .flex_col()
            .bg(palette.bg_app)
            .text_color(palette.ink_primary)
            .track_focus(&self.focus_handle)
            .key_context(key_ctx)
            .on_key_down(cx.listener(|shell, ev: &KeyDownEvent, _, cx| {
                shell.handle_key_down(ev, cx);
            }))
            .on_action(cx.listener(|shell, _: &NextTask, _, cx| {
                let target = shell.state.update(cx, |s, cx| {
                    if !s.is_any_modal_open()
                        && s.editor_focus.is_none()
                        && s.active_decision_id.is_none()
                    {
                        let prev = s.selected_task_id.clone();
                        let next = s.select_next_task();
                        if next != prev {
                            s.active_inspection = None;
                            s.merge_check = None;
                            s.task_draft = None;
                            s.editor_conflict = None;
                            s.save_in_flight = false;
                            s.cas_modal = None;
                            s.draft_proposal = None;
                            s.active_execution_status = None;
                            s.last_error = None;
                            s.status_notice = None;
                            cx.notify();
                            if let (Some(repo_id), Some(tid)) = (&s.selected_repo_id, next) {
                                return Some((repo_id.clone(), s.selected_prd_id.clone(), tid));
                            }
                        }
                        cx.notify();
                    }
                    None
                });
                if let (Some(bridge), Some((repository_id, prd_id, task_id))) =
                    (&shell.bridge, target)
                {
                    bridge.send(RuntimeCommand::LoadTaskInspection {
                        repository_id,
                        prd_id,
                        task_id,
                    });
                }
                cx.notify();
            }))
            .on_action(cx.listener(|shell, _: &PrevTask, _, cx| {
                let target = shell.state.update(cx, |s, cx| {
                    if !s.is_any_modal_open()
                        && s.editor_focus.is_none()
                        && s.active_decision_id.is_none()
                    {
                        let prev = s.selected_task_id.clone();
                        let next = s.select_prev_task();
                        if next != prev {
                            s.active_inspection = None;
                            s.merge_check = None;
                            s.task_draft = None;
                            s.editor_conflict = None;
                            s.save_in_flight = false;
                            s.cas_modal = None;
                            s.draft_proposal = None;
                            s.active_execution_status = None;
                            s.last_error = None;
                            s.status_notice = None;
                            cx.notify();
                            if let (Some(repo_id), Some(tid)) = (&s.selected_repo_id, next) {
                                return Some((repo_id.clone(), s.selected_prd_id.clone(), tid));
                            }
                        }
                        cx.notify();
                    }
                    None
                });
                if let (Some(bridge), Some((repository_id, prd_id, task_id))) =
                    (&shell.bridge, target)
                {
                    bridge.send(RuntimeCommand::LoadTaskInspection {
                        repository_id,
                        prd_id,
                        task_id,
                    });
                }
                cx.notify();
            }))
            .on_action(cx.listener(|shell, _: &TogglePalette, _, cx| {
                shell.toggle_palette(cx);
            }))
            .on_action(cx.listener(|shell, _: &ClosePalette, _, cx| {
                shell.close_palette(cx);
            }))
            .on_action(cx.listener(|shell, _: &PaletteUp, _, cx| {
                if shell.state.read(cx).palette_open {
                    shell.move_palette(-1, cx);
                }
            }))
            .on_action(cx.listener(|shell, _: &PaletteDown, _, cx| {
                if shell.state.read(cx).palette_open {
                    shell.move_palette(1, cx);
                }
            }))
            .on_action(cx.listener(|shell, _: &PaletteConfirm, _, cx| {
                if shell.state.read(cx).palette_open {
                    shell.confirm_palette(cx);
                }
            }))
            .on_action(cx.listener(|shell, _: &SaveDraft, _, cx| {
                shell.save_active_draft(cx);
            }))
            .on_action(cx.listener(|shell, _: &ConfirmCas, _, cx| {
                if shell.state.read(cx).cas_modal.is_some() {
                    shell.confirm_cas_modal(cx);
                }
            }))
            .on_action(cx.listener(|shell, _: &ExitEditor, _, cx| {
                shell.state.update(cx, |s, cx| {
                    if let Some(modal) = &s.cas_modal {
                        if matches!(modal, CasModalState::Ready(ready) if ready.submitting) {
                            return;
                        }
                        s.cas_modal = None;
                        s.active_decision_id = None;
                    } else if s.settings.is_open {
                        s.settings.close();
                    } else if s.host_switcher.modal.is_open {
                        s.host_switcher.modal.close();
                    } else if s.score_modal.is_open {
                        s.score_modal.close();
                    } else if s.prd_create_modal.is_open {
                        s.prd_create_modal.close();
                    } else if s.bundle_create_modal.is_open {
                        s.bundle_create_modal.close();
                    } else if s.bundle_checkpoint_modal.is_open {
                        s.bundle_checkpoint_modal.close();
                    } else if s.editor_focus.is_some() || s.active_decision_id.is_some() {
                        s.editor_focus = None;
                        s.active_decision_id = None;
                    } else if s.host_dropdown_open {
                        s.host_dropdown_open = false;
                    } else if s.repo_dropdown_open {
                        s.repo_dropdown_open = false;
                    } else if s.board_expanded {
                        s.board_expanded = false;
                    }
                    cx.notify();
                });
                cx.notify();
            }))
            .on_action(cx.listener(|shell, _: &OpenInbox, _, cx| {
                shell.switch_lens(ActiveLens::Inbox, cx);
            }))
            .on_action(cx.listener(|shell, _: &ToggleTheme, _, cx| {
                shell.toggle_theme(cx);
            }))
            .on_action(cx.listener(|shell, _: &ToggleRail, _, cx| {
                shell.toggle_rail(cx);
            }))
            .on_action(cx.listener(|shell, _: &ViewStages, _, cx| {
                let s = shell.state.read(cx);
                if !s.is_any_modal_open()
                    && s.editor_focus.is_none()
                    && s.active_decision_id.is_none()
                {
                    shell.switch_view(LeftViewMode::Stages, cx);
                }
            }))
            .on_action(cx.listener(|shell, _: &ViewColumns, _, cx| {
                let s = shell.state.read(cx);
                if !s.is_any_modal_open()
                    && s.editor_focus.is_none()
                    && s.active_decision_id.is_none()
                {
                    shell.switch_view(LeftViewMode::Columns, cx);
                }
            }))
            .on_action(cx.listener(|shell, _: &ViewGraph, _, cx| {
                let s = shell.state.read(cx);
                if !s.is_any_modal_open()
                    && s.editor_focus.is_none()
                    && s.active_decision_id.is_none()
                {
                    shell.switch_view(LeftViewMode::Graph, cx);
                }
            }))
            .on_action(cx.listener(|shell, _: &RefreshState, _, cx| {
                shell.refresh_state(cx);
            }))
            .on_action(cx.listener(|_, _: &Quit, _, cx| {
                cx.quit();
            }))
            .child(titlebar)
            .child(split_container);

        if let Some(overlay) = palette_overlay {
            shell_div = shell_div.child(overlay);
        }
        if let Some(settings) = settings_overlay {
            shell_div = shell_div.child(settings);
        }
        if let Some(host_modal) = host_overlay {
            shell_div = shell_div.child(host_modal);
        }
        if let Some(score) = score_overlay {
            shell_div = shell_div.child(score);
        }
        if let Some(prd_create) = prd_create_overlay {
            shell_div = shell_div.child(prd_create);
        }
        if let Some(bundle_create) = bundle_create_overlay {
            shell_div = shell_div.child(bundle_create);
        }
        if let Some(bundle_ckpt) = bundle_checkpoint_overlay {
            shell_div = shell_div.child(bundle_ckpt);
        }
        if let Some(cas) = cas_overlay {
            shell_div = shell_div.child(cas);
        }

        shell_div
    }
}

pub fn legal_task_actions(state: &AppState) -> Vec<(String, TaskActionKind, bool)> {
    let workflow_enabled = state
        .catalog
        .as_ref()
        .map(|c| c.workflow.enabled)
        .unwrap_or(false);
    if !workflow_enabled {
        return Vec::new();
    }
    let Some(insp) = &state.active_inspection else {
        return Vec::new();
    };
    insp.actions
        .iter()
        .filter_map(|entry| {
            let id = entry.get("id").and_then(|v| v.as_str())?;
            let (kind, fallback) = match id {
                "claim" => (TaskActionKind::Claim, "Claim"),
                "release" => (TaskActionKind::Release, "Release"),
                "ready" => (TaskActionKind::Ready, "Ready"),
                "backlog" => (TaskActionKind::Backlog, "Move to Backlog"),
                "start" => (TaskActionKind::Start, "Start"),
                "block" => (TaskActionKind::Block, "Block"),
                "resume" => (TaskActionKind::Resume, "Resume"),
                "approve" => (TaskActionKind::Approve, "Approve"),
                "reject" => (TaskActionKind::Reject, "Reject"),
                "close" => (TaskActionKind::Close, "Close"),
                _ => return None,
            };
            let label = entry
                .get("label")
                .and_then(|v| v.as_str())
                .unwrap_or(fallback)
                .to_string();
            let is_primary = matches!(
                kind,
                TaskActionKind::Approve | TaskActionKind::Start | TaskActionKind::Ready
            );
            Some((label, kind, is_primary))
        })
        .collect()
}

fn render_right_pane(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let heading = if state.editing_prd {
        format!("PRD Word Processor · {}", state.selected_prd_id)
    } else if let Some(task_id) = &state.selected_task_id {
        format!("Task · {task_id}")
    } else {
        "Select a task or PRD".to_string()
    };

    let tab_specs: Vec<(RightPaneTab, String)> = if state.editing_prd {
        let dec_count = state
            .active_prd
            .as_ref()
            .map(|p| p.decisions.len())
            .unwrap_or(0);
        vec![
            (RightPaneTab::Document, "Document".to_string()),
            (RightPaneTab::ReviewEvidence, format!("Decisions ({dec_count})")),
        ]
    } else {
        vec![
            (RightPaneTab::Document, RightPaneTab::Document.label().to_string()),
            (
                RightPaneTab::ReviewEvidence,
                RightPaneTab::ReviewEvidence.label().to_string(),
            ),
            (
                RightPaneTab::VersionsActivity,
                RightPaneTab::VersionsActivity.label().to_string(),
            ),
        ]
    };

    let mut tabs = div().flex().items_center().gap(px(4.0));
    for (idx, (tab, tab_label)) in tab_specs.into_iter().enumerate() {
        let active = state.right_tab == tab;
        tabs = tabs.child(
            div()
                .id(("right-tab", idx))
                .px(px(8.0))
                .py(px(3.0))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(if active {
                    palette.accent
                } else {
                    palette.border_subtle
                })
                .bg(if active {
                    palette.accent_soft
                } else {
                    palette.bg_card
                })
                .text_size(px(state.design.typography.xs))
                .font_weight(if active {
                    FontWeight::SEMIBOLD
                } else {
                    FontWeight::NORMAL
                })
                .text_color(palette.ink_primary)
                .cursor_pointer()
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(move |shell, _, _, cx| shell.set_right_tab(tab, cx)),
                )
                .child(tab_label),
        );
    }

    let workflow_enabled = state
        .catalog
        .as_ref()
        .map(|c| c.workflow.enabled)
        .unwrap_or(false);
    let mut action_bar = div().flex().flex_wrap().items_center().gap(px(4.0));
    if state.editing_prd {
        if workflow_enabled {
            for (idx, (label, kind)) in [
                ("Review PRD", PrdActionKind::Review),
                ("Approve PRD", PrdActionKind::Approve),
            ]
            .into_iter()
            .enumerate()
            {
                action_bar = action_bar.child(
                    div()
                        .id(("prd-wf-action", idx))
                        .px(px(8.0))
                        .py(px(3.0))
                        .rounded(px(palette.radius_px))
                        .border_1()
                        .border_color(palette.border_subtle)
                        .bg(palette.bg_card)
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_primary)
                        .cursor_pointer()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(move |shell, _, _, cx| {
                                shell.open_prd_action_preview(kind, None, cx);
                            }),
                        )
                        .child(label),
                );
            }
        }
        if let Some(tel) = state
            .active_inspection
            .as_ref()
            .and_then(|i| i.claim_telemetry.as_ref())
        {
            let now = current_unix_secs();
            let ttl = format_lease_ttl(&tel.lease_expires_at, now);
            let (ttl_fg, ttl_bg) = match ttl.health {
                LeaseHealth::Healthy => (palette.status_pass, palette.status_pass_bg),
                LeaseHealth::ExpiringSoon => (palette.status_warn, palette.status_warn_bg),
                LeaseHealth::Expired => (palette.status_danger, palette.status_danger_bg),
            };
            action_bar = action_bar
                .child(
                    div()
                        .px(px(6.0))
                        .py(px(2.0))
                        .rounded(px(999.0))
                        .bg(ttl_bg)
                        .text_size(px(state.design.typography.xs))
                        .text_color(ttl_fg)
                        .child(format!(
                            "{} · {} · {}x",
                            tel.claimed_by, ttl.label, tel.renewal_count
                        )),
                )
                .when(workflow_enabled, |bar| {
                    bar.child(
                        div()
                            .id("task-wf-renew-action")
                            .px(px(8.0))
                            .py(px(3.0))
                            .rounded(px(palette.radius_px))
                            .border_1()
                            .border_color(palette.accent)
                            .bg(palette.accent_soft)
                            .text_size(px(state.design.typography.xs))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(palette.accent)
                            .cursor_pointer()
                            .on_mouse_down(
                                MouseButton::Left,
                                cx.listener(|shell, _, _, cx| shell.open_claim_renew_preview(cx)),
                            )
                            .child("Renew"),
                    )
                })
                .child(
                    div()
                        .id("task-wf-merge-check")
                        .px(px(8.0))
                        .py(px(3.0))
                        .rounded(px(palette.radius_px))
                        .border_1()
                        .border_color(palette.border_subtle)
                        .bg(palette.bg_card)
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_primary)
                        .cursor_pointer()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(|shell, _, _, cx| shell.load_merge_check(cx)),
                        )
                        .child("Merge Check"),
                );
        }
    } else if state.selected_task_id.is_some() {
        let actions = legal_task_actions(state);
        if actions.is_empty() {
            action_bar = action_bar.child(
                div()
                    .text_size(px(state.design.typography.xs))
                    .text_color(palette.ink_muted)
                    .child(if workflow_enabled {
                        "No workflow transitions available in current state."
                    } else {
                        "Read-only session."
                    }),
            );
        } else {
            for (idx, (label, kind, is_primary)) in actions.into_iter().enumerate() {
                action_bar = action_bar.child(
                    div()
                        .id(("task-wf-action", idx))
                        .px(px(8.0))
                        .py(px(3.0))
                        .rounded(px(palette.radius_px))
                        .border_1()
                        .border_color(if is_primary {
                            palette.accent
                        } else {
                            palette.border_subtle
                        })
                        .bg(if is_primary {
                            palette.accent
                        } else {
                            palette.bg_card
                        })
                        .text_size(px(state.design.typography.xs))
                        .font_weight(if is_primary {
                            FontWeight::SEMIBOLD
                        } else {
                            FontWeight::NORMAL
                        })
                        .text_color(if is_primary {
                            palette.accent_fg
                        } else {
                            palette.ink_primary
                        })
                        .cursor_pointer()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(move |shell, _, _, cx| {
                                shell.open_task_action_preview(kind, cx);
                            }),
                        )
                        .child(label),
                );
            }
        }
        if let Some(tel) = state
            .active_inspection
            .as_ref()
            .and_then(|i| i.claim_telemetry.as_ref())
        {
            let now = current_unix_secs();
            let ttl = format_lease_ttl(&tel.lease_expires_at, now);
            let (ttl_fg, ttl_bg) = match ttl.health {
                LeaseHealth::Healthy => (palette.status_pass, palette.status_pass_bg),
                LeaseHealth::ExpiringSoon => (palette.status_warn, palette.status_warn_bg),
                LeaseHealth::Expired => (palette.status_danger, palette.status_danger_bg),
            };
            action_bar = action_bar
                .child(
                    div()
                        .px(px(6.0))
                        .py(px(2.0))
                        .rounded(px(999.0))
                        .bg(ttl_bg)
                        .text_size(px(state.design.typography.xs))
                        .text_color(ttl_fg)
                        .child(format!(
                            "{} · {} · {}x",
                            tel.claimed_by, ttl.label, tel.renewal_count
                        )),
                )
                .when(workflow_enabled, |bar| {
                    bar.child(
                        div()
                            .id("task-wf-renew-action")
                            .px(px(8.0))
                            .py(px(3.0))
                            .rounded(px(palette.radius_px))
                            .border_1()
                            .border_color(palette.accent)
                            .bg(palette.accent_soft)
                            .text_size(px(state.design.typography.xs))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(palette.accent)
                            .cursor_pointer()
                            .on_mouse_down(
                                MouseButton::Left,
                                cx.listener(|shell, _, _, cx| shell.open_claim_renew_preview(cx)),
                            )
                            .child("Renew"),
                    )
                })
                .child(
                    div()
                        .id("task-wf-merge-check")
                        .px(px(8.0))
                        .py(px(3.0))
                        .rounded(px(palette.radius_px))
                        .border_1()
                        .border_color(palette.border_subtle)
                        .bg(palette.bg_card)
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_primary)
                        .cursor_pointer()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(|shell, _, _, cx| shell.load_merge_check(cx)),
                        )
                        .child("Merge Check"),
                );
        }
    }

    let header = div()
        .flex()
        .flex_col()
        .gap(px(6.0))
        .px(px(state.design.spacing.md))
        .py(px(state.design.spacing.sm))
        .border_b_1()
        .border_color(palette.border_subtle)
        .bg(palette.bg_pane)
        .child(
            div()
                .flex()
                .flex_wrap()
                .items_center()
                .justify_between()
                .gap(px(8.0))
                .child(
                    div()
                        .text_size(px(state.design.typography.base))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.ink_primary)
                        .child(heading),
                )
                .child(tabs),
        )
        .child(action_bar);

    let body = match state.right_tab {
        RightPaneTab::Document => editor::render_document_editor(state, palette, cx),
        RightPaneTab::ReviewEvidence => review_cockpit::render_review_cockpit(state, palette, cx),
        RightPaneTab::VersionsActivity => review_cockpit::render_versions_activity(state, palette),
    };

    let mut root = div()
        .id("right-pane-root")
        .size_full()
        .flex()
        .flex_col()
        .bg(palette.bg_pane)
        .child(header)
        .child(
            div()
                .id("right-pane-scroll-body")
                .flex_1()
                .min_h_0()
                .min_w_0()
                .overflow_scroll()
                .p(px(state.design.spacing.md))
                .child(body),
        );

    if !state.editing_prd && state.task_draft.is_some() {
        root = root.child(agentic_strip::render_agentic_strip(state, palette, cx));
    }

    if let Some(err) = &state.last_error {
        root = root.child(
            div()
                .flex_shrink_0()
                .px(px(state.design.spacing.md))
                .py(px(4.0))
                .border_t_1()
                .border_color(palette.border_subtle)
                .bg(palette.bg_card)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.status_danger)
                .child(err.clone()),
        );
    } else if let Some(notice) = &state.status_notice {
        root = root.child(
            div()
                .flex_shrink_0()
                .px(px(state.design.spacing.md))
                .py(px(4.0))
                .border_t_1()
                .border_color(palette.border_subtle)
                .bg(palette.bg_card)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.status_pass)
                .child(notice.clone()),
        );
    }

    root.into_any_element()
}

pub fn register_keybindings(cx: &mut App) {
    cx.bind_keys([
        KeyBinding::new("j", NextTask, Some(WORKBENCH_KEY_CONTEXT)),
        KeyBinding::new("k", PrevTask, Some(WORKBENCH_KEY_CONTEXT)),
        KeyBinding::new("cmd-k", TogglePalette, None),
        KeyBinding::new("ctrl-k", TogglePalette, None),
        KeyBinding::new("cmd-s", SaveDraft, None),
        KeyBinding::new("ctrl-s", SaveDraft, None),
        KeyBinding::new("cmd-enter", ConfirmCas, Some(CAS_MODAL_KEY_CONTEXT)),
        KeyBinding::new("ctrl-enter", ConfirmCas, Some(CAS_MODAL_KEY_CONTEXT)),
        KeyBinding::new("escape", ClosePalette, Some(PALETTE_KEY_CONTEXT)),
        KeyBinding::new("escape", ExitEditor, Some(CAS_MODAL_KEY_CONTEXT)),
        KeyBinding::new("escape", ExitEditor, Some(SETTINGS_MODAL_KEY_CONTEXT)),
        KeyBinding::new("escape", ExitEditor, Some(HOST_MODAL_KEY_CONTEXT)),
        KeyBinding::new("escape", ExitEditor, Some(OVERSEER_MODAL_KEY_CONTEXT)),
        KeyBinding::new("escape", ExitEditor, Some(EDITOR_KEY_CONTEXT)),
        KeyBinding::new("escape", ExitEditor, Some(WORKBENCH_KEY_CONTEXT)),
        KeyBinding::new("up", PaletteUp, Some(PALETTE_KEY_CONTEXT)),
        KeyBinding::new("down", PaletteDown, Some(PALETTE_KEY_CONTEXT)),
        KeyBinding::new("enter", PaletteConfirm, Some(PALETTE_KEY_CONTEXT)),
        KeyBinding::new("cmd-shift-t", ToggleTheme, None),
        KeyBinding::new("ctrl-shift-t", ToggleTheme, None),
        KeyBinding::new("cmd-\\", ToggleRail, None),
        KeyBinding::new("ctrl-\\", ToggleRail, None),
        KeyBinding::new("1", ViewStages, Some(WORKBENCH_KEY_CONTEXT)),
        KeyBinding::new("2", ViewColumns, Some(WORKBENCH_KEY_CONTEXT)),
        KeyBinding::new("3", ViewGraph, Some(WORKBENCH_KEY_CONTEXT)),
        KeyBinding::new("cmd-r", RefreshState, None),
        KeyBinding::new("ctrl-r", RefreshState, None),
        KeyBinding::new("cmd-q", Quit, None),
    ]);
}

pub fn open_workbench(cx: &mut App, config: DesktopLaunchConfig) {
    // `gpui_ce_macos 0.3.0` keeps `MacPlatform`'s `parking_lot::Mutex` locked across
    // `finish_launching` (`did_finish_launching`), so synchronous `set_menus` /
    // `open_window` calls inside the callback deadlock on the main thread. Defer
    // onto the foreground executor so the launch mutex drops before initialization.
    cx.spawn(async move |cx| {
        cx.update(|cx| open_workbench_now(cx, config));
    })
    .detach();
}

fn open_workbench_now(cx: &mut App, config: DesktopLaunchConfig) {
    register_keybindings(cx);
    macos::sync_app_menus(cx, &PendingReviewMenuModel::default());
    let design = DesignSystem::from_embedded().expect("embedded design tokens valid");
    let bridge = Arc::new(
        AnvilRuntimeBridge::start(config.to_client_config())
            .expect("validated anvil-web endpoint configuration"),
    );
    let host_store = HostProfileStore::default_os_store().ok();
    let launch_token = config.bearer_token.clone();

    let bounds = Bounds::centered(None, size(px(1360.0), px(860.0)), cx);
    let titlebar = TitlebarOptions {
        title: Some("Anvil".into()),
        appears_transparent: true,
        traffic_light_position: Some(point(px(12.0), px(14.0))),
    };

    cx.open_window(
        WindowOptions {
            window_bounds: Some(WindowBounds::Windowed(bounds)),
            titlebar: Some(titlebar),
            ..Default::default()
        },
        move |window, cx| {
            let view = cx.new(|cx| {
                WorkbenchShell::with_notifier_and_host_store(
                    design,
                    Some(bridge),
                    NotificationDispatcher::os_default(),
                    host_store,
                    launch_token,
                    cx,
                )
            });
            let focus = view.read(cx).focus_handle(cx);
            window.focus(&focus, cx);
            view
        },
    )
    .expect("open Anvil desktop window");

    cx.activate(true);
}
