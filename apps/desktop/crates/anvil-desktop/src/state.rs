//! Reactive GPUI workspace state shared by rail, left pane, and right pane.

use crate::agentic_strip::DraftProposal;
use crate::cas_modal::CasModalState;
use crate::editor::{EditorFocusField, PrdDraft, RightPaneTab, TaskDraft};
use crate::hosts::HostSwitcherState;
use crate::overseer::{
    BundleCheckpointModalState, BundleCreateModalState, PrdCreateModalState, ScoreModalState,
};
use crate::settings::SettingsModalState;
use crate::theme::{DesignSystem, ThemeId, ThemePalette};
use anvil_client::{
    BundlesResponseV2, CatalogResponseV2, ClaimTelemetryV2, ConflictsResponseV2,
    ExecutionStatusResponseV2, FrontierEventV2, FrontierUpdate, HostDiagnosticsResponseV2,
    HostLogEntryV2, HostLogSourceV2, InboxResponseV2, MergeCheckResponseV2,
    PrdDocumentResponseV2, RepositorySnapshotResponseV2, ScoreExpansionCandidateV2,
    ScoreJobStateV2, ScoreJobStatusV2, TaskInspectionResponseV2,
};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};
use std::time::{SystemTime, UNIX_EPOCH};

/// Ordered Agile lifecycle stages rendered across `Stages` and `Columns` views.
pub const STAGE_ORDER: [&str; 6] = [
    "needs_review",
    "in_progress",
    "ready",
    "blocked",
    "drafted",
    "done",
];

pub fn stage_label(stage: &str) -> &'static str {
    match stage {
        "needs_review" => "Needs Review",
        "in_progress" => "In Progress",
        "ready" => "Ready",
        "blocked" => "Blocked",
        "drafted" => "Drafted",
        "done" => "Done / Closed",
        _ => "Other",
    }
}

pub fn normalize_stage(status: &str) -> &'static str {
    match status {
        "needs_review" => "needs_review",
        "claimed" | "in_progress" => "in_progress",
        "ready" => "ready",
        "blocked" => "blocked",
        "proposed" | "drafted" | "reviewed" | "backlog" | "rejected" => "drafted",
        "accepted" | "done" | "closed" | "cancelled" => "done",
        _ => "drafted",
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ConnectionStatus {
    Connecting,
    Connected,
    Reconnecting { attempt: u32, reason: String },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LeaseHealth {
    Healthy,
    ExpiringSoon,
    Expired,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LeaseTtlDisplay {
    pub label: String,
    pub health: LeaseHealth,
}

pub fn current_unix_secs() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

/// Parse an RFC 3339 / ISO-8601 UTC or offset timestamp into Unix epoch seconds.
pub fn parse_rfc3339_unix_secs(raw: &str) -> Option<i64> {
    let s = raw.trim();
    let (date_part, rest) = s.split_once(['T', 't', ' '])?;
    let mut date_it = date_part.split('-');
    let year: i64 = date_it.next()?.parse().ok()?;
    let month: i64 = date_it.next()?.parse().ok()?;
    let day: i64 = date_it.next()?.parse().ok()?;
    if date_it.next().is_some() || !(1..=12).contains(&month) || !(1..=31).contains(&day) {
        return None;
    }

    let (time_and_frac, offset_secs) = if let Some(stripped) = rest.strip_suffix(['Z', 'z']) {
        (stripped, 0i64)
    } else if let Some(idx) = rest.rfind(['+', '-']) {
        let (t, off) = rest.split_at(idx);
        let sign = if off.starts_with('-') { -1i64 } else { 1i64 };
        let (oh, om) = off[1..].split_once(':')?;
        let hrs: i64 = oh.parse().ok()?;
        let mins: i64 = om.parse().ok()?;
        if hrs > 23 || mins > 59 {
            return None;
        }
        (t, sign * (hrs * 3600 + mins * 60))
    } else {
        (rest, 0i64)
    };

    let time_part = time_and_frac
        .split_once('.')
        .map(|(t, _)| t)
        .unwrap_or(time_and_frac);
    let mut time_it = time_part.split(':');
    let hour: i64 = time_it.next()?.parse().ok()?;
    let minute: i64 = time_it.next()?.parse().ok()?;
    let second: i64 = time_it.next()?.parse().ok()?;
    if time_it.next().is_some() || hour > 23 || minute > 59 || second > 60 {
        return None;
    }

    // Howard Hinnant's days_from_civil algorithm (proleptic Gregorian).
    let y = year - i64::from(month <= 2);
    let era = y.div_euclid(400);
    let yoe = y.rem_euclid(400);
    let m_adj = month + if month > 2 { -3 } else { 9 };
    let doy = (153 * m_adj + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146_097 + doe - 719_468;

    let local_secs = days * 86_400 + hour * 3600 + minute * 60 + second;
    Some(local_secs - offset_secs)
}

pub fn format_lease_ttl(lease_expires_at: &str, now_secs: i64) -> LeaseTtlDisplay {
    let Some(exp_secs) = parse_rfc3339_unix_secs(lease_expires_at) else {
        return LeaseTtlDisplay {
            label: "ttl ?".to_string(),
            health: LeaseHealth::ExpiringSoon,
        };
    };
    let remaining = exp_secs - now_secs;
    if remaining <= 0 {
        return LeaseTtlDisplay {
            label: "expired".to_string(),
            health: LeaseHealth::Expired,
        };
    }
    let health = if remaining <= 15 * 60 {
        LeaseHealth::ExpiringSoon
    } else {
        LeaseHealth::Healthy
    };
    let label = if remaining < 60 {
        format!("{remaining}s left")
    } else if remaining < 3600 {
        format!("{}m left", remaining / 60)
    } else {
        let hrs = remaining / 3600;
        let mins = (remaining % 3600) / 60;
        if mins == 0 {
            format!("{hrs}h left")
        } else {
            format!("{hrs}h {mins}m left")
        }
    };
    LeaseTtlDisplay { label, health }
}

pub fn format_relative_age(ts: &str, now_secs: i64) -> String {
    let Some(ts_secs) = parse_rfc3339_unix_secs(ts) else {
        return ts.to_string();
    };
    let delta = now_secs - ts_secs;
    if delta < 0 {
        return "just now".to_string();
    }
    if delta < 5 {
        "just now".to_string()
    } else if delta < 60 {
        format!("{delta}s ago")
    } else if delta < 3600 {
        format!("{}m ago", delta / 60)
    } else if delta < 86_400 {
        format!("{}h ago", delta / 3600)
    } else {
        format!("{}d ago", delta / 86_400)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ActiveLens {
    Inbox,
    Workspace,
    Bundles,
    Claims,
    Frontier,
    Host,
}

impl ActiveLens {
    pub fn label(self) -> &'static str {
        match self {
            Self::Inbox => "Review Inbox",
            Self::Workspace => "Workspace",
            Self::Bundles => "Bundles",
            Self::Claims => "Claims & Conflicts",
            Self::Frontier => "Event Frontier",
            Self::Host => "Host Config & Logs",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LeftViewMode {
    Stages,
    Columns,
    Graph,
}

impl LeftViewMode {
    pub fn label(self) -> &'static str {
        match self {
            Self::Stages => "List",
            Self::Columns => "Board",
            Self::Graph => "Dependencies",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PrdOption {
    pub prd_id: String,
    pub title: String,
    pub status: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TaskSummaryRow {
    pub task_id: String,
    pub stored_task_id: String,
    pub prd_id: String,
    pub title: String,
    pub status: String,
    pub priority: String,
    pub revision: u64,
    pub editable: bool,
    pub editability_reason: Option<String>,
    pub depends_on: Vec<String>,
    pub feature_id: Option<String>,
    pub claim_telemetry: Option<ClaimTelemetryV2>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StageGroup {
    pub stage: String,
    pub label: String,
    pub collapsed: bool,
    pub tasks: Vec<TaskSummaryRow>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GraphLayer {
    pub depth: usize,
    pub tasks: Vec<TaskSummaryRow>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PaletteAction {
    SwitchLens(ActiveLens),
    SwitchView(LeftViewMode),
    ToggleBoardExpanded,
    ToggleTheme,
    ToggleRail,
    SelectRepository(String),
    SelectTask(String),
    OpenPrdEditor,
    OpenSettings,
    OpenHostManager,
    OpenHostDiagnostics,
    OpenScorePanel,
    OpenCreatePrd,
    PreviewPlan,
    PreviewPromoteReady,
    OpenCreateBundle,
    SwitchHost(String),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PaletteItem {
    pub label: String,
    pub subtitle: String,
    pub action: PaletteAction,
}

/// Complete client-side projection state held inside GPUI `Entity<AppState>`.
#[derive(Clone)]
pub struct AppState {
    pub design: DesignSystem,
    pub theme: ThemeId,
    pub connection_status: ConnectionStatus,
    pub catalog: Option<CatalogResponseV2>,
    pub inbox: Option<InboxResponseV2>,
    pub active_lens: ActiveLens,
    pub selected_repo_id: Option<String>,
    pub selected_prd_id: String,
    pub selected_task_id: Option<String>,
    pub snapshot: Option<RepositorySnapshotResponseV2>,
    pub active_prd: Option<PrdDocumentResponseV2>,
    pub bundles: Option<BundlesResponseV2>,
    pub conflicts: Option<ConflictsResponseV2>,
    pub merge_check: Option<MergeCheckResponseV2>,
    pub latest_frontier: Option<FrontierEventV2>,
    pub left_view: LeftViewMode,
    pub board_expanded: bool,
    pub repo_dropdown_open: bool,
    pub collapsed_stages: BTreeSet<String>,
    pub split_percent: f32,
    pub rail_collapsed: bool,
    pub palette_open: bool,
    pub palette_query: String,
    pub palette_selected_idx: usize,
    pub editing_prd: bool,
    pub last_error: Option<String>,
    pub status_notice: Option<String>,
    pub is_dragging_split: bool,
    pub right_tab: RightPaneTab,
    pub active_inspection: Option<TaskInspectionResponseV2>,
    pub task_draft: Option<TaskDraft>,
    pub prd_draft: Option<PrdDraft>,
    pub editor_focus: Option<EditorFocusField>,
    pub editor_conflict: Option<String>,
    pub save_in_flight: bool,
    pub cas_modal: Option<CasModalState>,
    pub draft_proposal: Option<DraftProposal>,
    pub active_execution_status: Option<ExecutionStatusResponseV2>,
    pub active_capabilities_status: Option<ExecutionStatusResponseV2>,
    pub decision_inputs: BTreeMap<(String, String, String), String>,
    pub active_decision_id: Option<String>,
    pub settings: SettingsModalState,
    pub host_switcher: HostSwitcherState,
    pub host_dropdown_open: bool,
    pub pending_host_switch: bool,
    pub host_diagnostics: Option<HostDiagnosticsResponseV2>,
    pub host_diagnostics_loading: bool,
    pub host_diagnostics_error: Option<String>,
    pub host_log_filter: Option<HostLogSourceV2>,
    pub score_jobs: Vec<ScoreJobStatusV2>,
    pub active_score_job: Option<ScoreJobStatusV2>,
    pub score_modal: ScoreModalState,
    pub prd_create_modal: PrdCreateModalState,
    pub bundle_create_modal: BundleCreateModalState,
    pub bundle_checkpoint_modal: BundleCheckpointModalState,
}

impl AppState {
    pub fn new(design: DesignSystem) -> Self {
        let mut collapsed_stages = BTreeSet::new();
        collapsed_stages.insert("done".to_string());
        let split_percent = design.layout.left_pane_default_percent;
        Self {
            design,
            theme: ThemeId::ForgeDark,
            connection_status: ConnectionStatus::Connecting,
            catalog: None,
            inbox: None,
            active_lens: ActiveLens::Workspace,
            selected_repo_id: None,
            selected_prd_id: "default".to_string(),
            selected_task_id: None,
            snapshot: None,
            active_prd: None,
            bundles: None,
            conflicts: None,
            merge_check: None,
            latest_frontier: None,
            left_view: LeftViewMode::Stages,
            board_expanded: false,
            repo_dropdown_open: false,
            collapsed_stages,
            split_percent,
            rail_collapsed: false,
            palette_open: false,
            palette_query: String::new(),
            palette_selected_idx: 0,
            editing_prd: false,
            last_error: None,
            status_notice: None,
            is_dragging_split: false,
            right_tab: RightPaneTab::Document,
            active_inspection: None,
            task_draft: None,
            prd_draft: None,
            editor_focus: None,
            editor_conflict: None,
            save_in_flight: false,
            cas_modal: None,
            draft_proposal: None,
            active_execution_status: None,
            active_capabilities_status: None,
            decision_inputs: BTreeMap::new(),
            active_decision_id: None,
            settings: SettingsModalState::default(),
            host_switcher: HostSwitcherState::default(),
            host_dropdown_open: false,
            pending_host_switch: false,
            host_diagnostics: None,
            host_diagnostics_loading: false,
            host_diagnostics_error: None,
            host_log_filter: None,
            score_jobs: Vec::new(),
            active_score_job: None,
            score_modal: ScoreModalState::default(),
            prd_create_modal: PrdCreateModalState::default(),
            bundle_create_modal: BundleCreateModalState::default(),
            bundle_checkpoint_modal: BundleCheckpointModalState::default(),
        }
    }

    pub fn decision_input(&self, repo_id: &str, prd_id: &str, decision_id: &str) -> &str {
        self.decision_inputs
            .get(&(
                repo_id.to_string(),
                prd_id.to_string(),
                decision_id.to_string(),
            ))
            .map(String::as_str)
            .unwrap_or("")
    }

    pub fn active_task_editable(&self) -> bool {
        self.active_inspection
            .as_ref()
            .map(|i| i.editable)
            .unwrap_or(true)
    }

    pub fn active_prd_editable(&self) -> bool {
        self.active_prd
            .as_ref()
            .map(|p| p.content_available)
            .unwrap_or(true)
    }

    pub fn apply_task_inspection(&mut self, insp: TaskInspectionResponseV2) {
        let keep_dirty = self.task_draft.as_ref().is_some_and(|d| {
            d.dirty
                && d.repository_id == insp.repository_id
                && d.prd_id == insp.prd_id
                && d.task_id == insp.task_id
        });
        if !keep_dirty {
            self.task_draft = Some(TaskDraft::from_inspection(&insp));
            self.editor_conflict = None;
        }
        if !insp.editable {
            if self.editor_focus != Some(EditorFocusField::PrdMarkdown) {
                self.editor_focus = None;
            }
            self.draft_proposal = None;
        }
        self.active_inspection = Some(insp);
    }

    pub fn apply_prd_document(&mut self, doc: PrdDocumentResponseV2) {
        let keep_dirty = self.prd_draft.as_ref().is_some_and(|d| {
            d.dirty && d.repository_id == doc.repository_id && d.prd_id == doc.prd_id
        });
        if !keep_dirty {
            self.prd_draft = Some(PrdDraft::from_document(&doc));
            if self.editing_prd {
                self.editor_conflict = None;
            }
        }
        if !doc.content_available && self.editor_focus == Some(EditorFocusField::PrdMarkdown) {
            self.editor_focus = None;
        }
        self.active_prd = Some(doc);
    }

    pub fn apply_restored_task_draft(&mut self, draft: TaskDraft) {
        if self.selected_repo_id.as_deref() == Some(draft.repository_id.as_str())
            && self.selected_prd_id == draft.prd_id
            && self.selected_task_id.as_deref() == Some(draft.task_id.as_str())
            && !self.task_draft.as_ref().is_some_and(|d| d.dirty)
        {
            self.task_draft = Some(draft);
        }
    }

    pub fn apply_restored_prd_draft(&mut self, draft: PrdDraft) {
        if self.selected_repo_id.as_deref() == Some(draft.repository_id.as_str())
            && self.selected_prd_id == draft.prd_id
            && !self.prd_draft.as_ref().is_some_and(|d| d.dirty)
        {
            self.prd_draft = Some(draft);
        }
    }

    pub fn active_palette(&self) -> &ThemePalette {
        self.design.palette(self.theme)
    }

    pub fn toggle_theme(&mut self) {
        self.theme = self.theme.toggle();
    }

    pub fn toggle_rail(&mut self) {
        self.rail_collapsed = !self.rail_collapsed;
    }

    pub fn toggle_board_expanded(&mut self) {
        if self.left_view != LeftViewMode::Columns {
            self.active_lens = ActiveLens::Workspace;
            self.left_view = LeftViewMode::Columns;
            self.board_expanded = true;
        } else {
            self.board_expanded = !self.board_expanded;
        }
    }

    pub fn toggle_repo_dropdown(&mut self) {
        self.repo_dropdown_open = !self.repo_dropdown_open;
        if self.repo_dropdown_open {
            self.host_dropdown_open = false;
        }
    }

    pub fn toggle_host_dropdown(&mut self) {
        self.host_dropdown_open = !self.host_dropdown_open;
        if self.host_dropdown_open {
            self.repo_dropdown_open = false;
        }
    }

    /// Clear all host-scoped state when switching to a different Workbench controller.
    pub fn reset_for_host_switch(&mut self) {
        self.connection_status = ConnectionStatus::Connecting;
        self.catalog = None;
        self.inbox = None;
        self.active_lens = ActiveLens::Workspace;
        self.selected_repo_id = None;
        self.selected_prd_id = "default".to_string();
        self.selected_task_id = None;
        self.snapshot = None;
        self.active_prd = None;
        self.bundles = None;
        self.conflicts = None;
        self.merge_check = None;
        self.latest_frontier = None;
        self.board_expanded = false;
        self.repo_dropdown_open = false;
        self.host_dropdown_open = false;
        self.palette_open = false;
        self.palette_query.clear();
        self.palette_selected_idx = 0;
        self.editing_prd = false;
        self.last_error = None;
        self.status_notice = None;
        self.right_tab = RightPaneTab::Document;
        self.active_inspection = None;
        self.task_draft = None;
        self.prd_draft = None;
        self.editor_focus = None;
        self.editor_conflict = None;
        self.save_in_flight = false;
        self.cas_modal = None;
        self.draft_proposal = None;
        self.active_execution_status = None;
        self.active_capabilities_status = None;
        self.decision_inputs.clear();
        self.active_decision_id = None;
        self.settings = SettingsModalState::default();
        self.host_diagnostics = None;
        self.host_diagnostics_loading = false;
        self.host_diagnostics_error = None;
        self.host_log_filter = None;
        self.score_jobs.clear();
        self.active_score_job = None;
        self.score_modal = ScoreModalState::default();
        self.prd_create_modal = PrdCreateModalState::default();
        self.bundle_create_modal = BundleCreateModalState::default();
        self.bundle_checkpoint_modal = BundleCheckpointModalState::default();
    }

    pub fn is_any_modal_open(&self) -> bool {
        self.palette_open
            || self.cas_modal.is_some()
            || self.settings.is_open
            || self.host_switcher.modal.is_open
            || self.score_modal.is_open
            || self.prd_create_modal.is_open
            || self.bundle_create_modal.is_open
            || self.bundle_checkpoint_modal.is_open
    }

    pub fn filtered_host_logs(&self) -> Vec<&HostLogEntryV2> {
        let Some(diag) = &self.host_diagnostics else {
            return Vec::new();
        };
        diag.logs
            .iter()
            .filter(|entry| {
                self.host_log_filter
                    .is_none_or(|src| entry.source == src)
            })
            .collect()
    }

    pub fn apply_score_job_status(&mut self, job: ScoreJobStatusV2) {
        if self.selected_repo_id.as_deref() != Some(job.repository_id.as_str()) {
            return;
        }
        if let Some(pos) = self.score_jobs.iter().position(|j| j.job_id == job.job_id) {
            self.score_jobs[pos] = job.clone();
        } else {
            self.score_jobs.insert(0, job.clone());
        }
        self.active_score_job = Some(job.clone());
        match job.state {
            ScoreJobStateV2::Succeeded => {
                self.last_error = None;
                self.status_notice = Some(format!(
                    "Scored {} task(s) via {} ({} expansion candidate(s))",
                    job.scored_count,
                    job.provider_used.as_deref().unwrap_or("scorer"),
                    job.expansion_queue.len()
                ));
            }
            ScoreJobStateV2::Failed => {
                self.last_error = Some(
                    job.error_message
                        .unwrap_or_else(|| "Score job failed".to_string()),
                );
            }
            ScoreJobStateV2::Queued | ScoreJobStateV2::Running => {
                self.status_notice = Some(format!("Score job {} queued...", &job.job_id[..job.job_id.len().min(8)]));
            }
        }
    }

    pub fn latest_expansion_queue(&self) -> &[ScoreExpansionCandidateV2] {
        if let Some(job) = &self.active_score_job
            && (job.state == ScoreJobStateV2::Succeeded || !job.expansion_queue.is_empty())
        {
            return &job.expansion_queue;
        }
        self.score_jobs
            .iter()
            .find(|j| j.state == ScoreJobStateV2::Succeeded)
            .map(|j| j.expansion_queue.as_slice())
            .unwrap_or(&[])
    }

    pub fn toggle_palette(&mut self) {
        self.palette_open = !self.palette_open;
        if self.palette_open {
            self.palette_query.clear();
            self.palette_selected_idx = 0;
        }
    }

    pub fn set_palette_query(&mut self, query: impl Into<String>) {
        self.palette_query = query.into();
        self.palette_selected_idx = 0;
    }

    pub fn push_palette_char(&mut self, ch: char) {
        self.palette_query.push(ch);
        self.palette_selected_idx = 0;
    }

    pub fn pop_palette_char(&mut self) {
        self.palette_query.pop();
        self.palette_selected_idx = 0;
    }

    pub fn move_palette_selection(&mut self, delta: isize) {
        let len = self.filtered_palette_items().len();
        if len == 0 {
            self.palette_selected_idx = 0;
            return;
        }
        let next = (self.palette_selected_idx as isize + delta).rem_euclid(len as isize);
        self.palette_selected_idx = next as usize;
    }

    pub fn selected_palette_action(&self) -> Option<PaletteAction> {
        let items = self.filtered_palette_items();
        if items.is_empty() {
            return None;
        }
        let idx = self.palette_selected_idx.min(items.len() - 1);
        Some(items[idx].action.clone())
    }

    pub fn toggle_stage(&mut self, stage: &str) {
        if self.collapsed_stages.contains(stage) {
            self.collapsed_stages.remove(stage);
        } else {
            self.collapsed_stages.insert(stage.to_string());
        }
    }

    pub fn set_split_percent(&mut self, percent: f32) {
        if percent.is_finite() {
            self.split_percent = percent.clamp(25.0, 75.0);
        }
    }

    pub fn set_split_from_pointer(&mut self, pointer_x: f32, workspace_origin_x: f32, workspace_width: f32) {
        let min_left = self.design.layout.left_pane_min_width;
        let min_right = self.design.layout.right_pane_min_width;
        if workspace_width <= (min_left + min_right) || !pointer_x.is_finite() {
            return;
        }
        let local_x = (pointer_x - workspace_origin_x).clamp(min_left, workspace_width - min_right);
        let pct = (local_x / workspace_width) * 100.0;
        self.set_split_percent(pct);
    }

    /// Update state from SSE `FrontierUpdate`. Returns `true` if the active repository frontier changed.
    pub fn apply_frontier_update(&mut self, update: FrontierUpdate) -> bool {
        match update {
            FrontierUpdate::Connected => {
                self.connection_status = ConnectionStatus::Connected;
                false
            }
            FrontierUpdate::Reconnecting { attempt, reason } => {
                self.connection_status = ConnectionStatus::Reconnecting { attempt, reason };
                false
            }
            FrontierUpdate::Hello(event) | FrontierUpdate::Event(event) => {
                let changed = self.frontier_changed_for_selected(&event);
                self.connection_status = ConnectionStatus::Connected;
                self.latest_frontier = Some(event);
                changed
            }
            FrontierUpdate::ScoreJob(job) => {
                let finished = job.state == ScoreJobStateV2::Succeeded;
                self.apply_score_job_status(*job);
                finished
            }
        }
    }

    fn frontier_changed_for_selected(&self, incoming: &FrontierEventV2) -> bool {
        let Some(selected) = &self.selected_repo_id else {
            return !incoming.repositories.is_empty();
        };
        let next_state = incoming
            .repositories
            .iter()
            .find(|r| &r.repository_id == selected);
        let prev_state = self
            .latest_frontier
            .as_ref()
            .and_then(|f| f.repositories.iter().find(|r| &r.repository_id == selected));

        match (prev_state, next_state) {
            (None, Some(_)) => true,
            (Some(a), Some(b)) => a != b,
            _ => false,
        }
    }

    pub fn apply_catalog(&mut self, catalog: CatalogResponseV2) {
        let valid_selection = self.selected_repo_id.as_ref().is_some_and(|sel| {
            catalog.repositories.iter().any(|repo| &repo.id == sel)
        });
        if !valid_selection {
            self.selected_repo_id = catalog.repositories.first().map(|r| r.id.clone());
        }
        self.catalog = Some(catalog);
    }

    pub fn apply_snapshot(&mut self, snapshot: RepositorySnapshotResponseV2) {
        self.snapshot = Some(snapshot);
        let prds = self.prds_in_snapshot();
        if !prds.is_empty() && !prds.iter().any(|p| p.prd_id == self.selected_prd_id) {
            self.selected_prd_id = prds[0].prd_id.clone();
        }
        let tasks = self.tasks_for_active_prd();
        let keep_task = self
            .selected_task_id
            .as_ref()
            .is_some_and(|id| tasks.iter().any(|t| &t.task_id == id));
        if !keep_task {
            let preferred = self.ordered_visible_task_ids();
            self.selected_task_id = preferred
                .into_iter()
                .next()
                .or_else(|| tasks.first().map(|t| t.task_id.clone()));
        }
    }

    pub fn prds_in_snapshot(&self) -> Vec<PrdOption> {
        let Some(snap) = &self.snapshot else {
            return Vec::new();
        };
        let Some(prds_arr) = extract_payload_array(&snap.snapshot, "prds") else {
            return Vec::new();
        };
        prds_arr
            .iter()
            .filter_map(|item| {
                let prd_id = item
                    .get("ref")
                    .and_then(|r| r.get("prd_id"))
                    .and_then(Value::as_str)
                    .or_else(|| item.get("prd_id").and_then(Value::as_str))
                    .or_else(|| item.get("id").and_then(Value::as_str))?
                    .to_string();
                let title = item
                    .get("title")
                    .and_then(Value::as_str)
                    .unwrap_or(&prd_id)
                    .to_string();
                let status = item
                    .get("status")
                    .and_then(Value::as_str)
                    .unwrap_or("draft")
                    .to_string();
                Some(PrdOption {
                    prd_id,
                    title,
                    status,
                })
            })
            .collect()
    }

    pub fn tasks_for_active_prd(&self) -> Vec<TaskSummaryRow> {
        let Some(snap) = &self.snapshot else {
            return Vec::new();
        };
        let Some(tasks_arr) = extract_payload_array(&snap.snapshot, "tasks") else {
            return Vec::new();
        };

        let mut rows = Vec::new();
        for item in tasks_arr {
            let prd_id = item
                .get("prd_ref")
                .and_then(|r| r.get("prd_id"))
                .and_then(Value::as_str)
                .or_else(|| item.get("ref").and_then(|r| r.get("prd_id")).and_then(Value::as_str))
                .or_else(|| item.get("prd_id").and_then(Value::as_str))
                .unwrap_or("default")
                .to_string();
            if prd_id != self.selected_prd_id {
                continue;
            }
            let local_id = item
                .get("local_id")
                .and_then(Value::as_str)
                .or_else(|| item.get("ref").and_then(|r| r.get("task_id")).and_then(Value::as_str))
                .or_else(|| item.get("id").and_then(Value::as_str))
                .unwrap_or("")
                .to_string();
            if local_id.is_empty() {
                continue;
            }
            let stored_task_id = item
                .get("id")
                .and_then(Value::as_str)
                .map(ToString::to_string)
                .unwrap_or_else(|| {
                    if prd_id == "default" {
                        local_id.clone()
                    } else {
                        format!("{prd_id}:{local_id}")
                    }
                });
            let scoped_key = format!("{prd_id}:{local_id}");
            let revision = snap
                .task_revisions
                .get(&scoped_key)
                .or_else(|| snap.task_revisions.get(&local_id))
                .copied()
                .unwrap_or(1);
            let editability = snap
                .task_editability
                .get(&scoped_key)
                .or_else(|| snap.task_editability.get(&local_id));
            let editable = editability.map(|e| e.editable).unwrap_or(true);
            let editability_reason = editability.and_then(|e| e.reason.clone());
            let title = item
                .get("title")
                .and_then(Value::as_str)
                .unwrap_or(&local_id)
                .to_string();
            let status = item
                .get("status")
                .and_then(Value::as_str)
                .unwrap_or("drafted")
                .to_string();
            let priority = item
                .get("priority")
                .and_then(Value::as_str)
                .unwrap_or("medium")
                .to_string();
            let feature_id = item
                .get("feature_ref")
                .and_then(|r| r.get("feature_id"))
                .and_then(Value::as_str)
                .or_else(|| item.get("feature_id").and_then(Value::as_str))
                .map(ToString::to_string);
            let depends_on = extract_dependencies(item, &prd_id);
            let claim_telemetry = snap
                .claim_telemetry
                .get(&scoped_key)
                .or_else(|| snap.claim_telemetry.get(&local_id))
                .cloned();

            rows.push(TaskSummaryRow {
                task_id: local_id,
                stored_task_id,
                prd_id,
                title,
                status,
                priority,
                revision,
                editable,
                editability_reason,
                depends_on,
                feature_id,
                claim_telemetry,
            });
        }
        rows
    }

    pub fn grouped_stages(&self) -> Vec<StageGroup> {
        let tasks = self.tasks_for_active_prd();
        STAGE_ORDER
            .iter()
            .map(|&stage| {
                let stage_tasks = tasks
                    .iter()
                    .filter(|t| normalize_stage(&t.status) == stage)
                    .cloned()
                    .collect();
                StageGroup {
                    stage: stage.to_string(),
                    label: stage_label(stage).to_string(),
                    collapsed: self.collapsed_stages.contains(stage),
                    tasks: stage_tasks,
                }
            })
            .collect()
    }

    /// Order tasks in the visible `Stages` list so `j`/`k` walks top-to-bottom deterministically.
    pub fn ordered_visible_task_ids(&self) -> Vec<String> {
        let mut out = Vec::new();
        for group in self.grouped_stages() {
            if self.left_view == LeftViewMode::Stages && group.collapsed {
                continue;
            }
            for task in group.tasks {
                out.push(task.task_id);
            }
        }
        out
    }

    pub fn select_next_task(&mut self) -> Option<String> {
        let ids = self.ordered_visible_task_ids();
        if ids.is_empty() {
            return None;
        }
        let next = match &self.selected_task_id {
            Some(current) => match ids.iter().position(|id| id == current) {
                Some(idx) if idx + 1 < ids.len() => ids[idx + 1].clone(),
                Some(_) => ids[ids.len() - 1].clone(),
                None => ids[0].clone(),
            },
            None => ids[0].clone(),
        };
        self.selected_task_id = Some(next.clone());
        self.editing_prd = false;
        Some(next)
    }

    pub fn select_prev_task(&mut self) -> Option<String> {
        let ids = self.ordered_visible_task_ids();
        if ids.is_empty() {
            return None;
        }
        let prev = match &self.selected_task_id {
            Some(current) => match ids.iter().position(|id| id == current) {
                Some(idx) if idx > 0 => ids[idx - 1].clone(),
                Some(_) | None => ids[0].clone(),
            },
            None => ids[0].clone(),
        };
        self.selected_task_id = Some(prev.clone());
        self.editing_prd = false;
        Some(prev)
    }

    /// Cycle-safe topological layers for the Left Pane `Graph` view.
    pub fn dependency_layers(&self) -> Vec<GraphLayer> {
        let tasks = self.tasks_for_active_prd();
        if tasks.is_empty() {
            return Vec::new();
        }
        let by_id: BTreeMap<String, TaskSummaryRow> = tasks
            .iter()
            .map(|t| (t.task_id.clone(), t.clone()))
            .collect();

        let mut remaining: BTreeSet<String> = by_id.keys().cloned().collect();
        let mut resolved: BTreeSet<String> = BTreeSet::new();
        let mut layers = Vec::new();
        let mut depth = 0usize;

        while !remaining.is_empty() {
            let mut layer_ids: Vec<String> = remaining
                .iter()
                .filter(|id| {
                    by_id[*id]
                        .depends_on
                        .iter()
                        .all(|dep| !by_id.contains_key(dep) || resolved.contains(dep))
                })
                .cloned()
                .collect();

            if layer_ids.is_empty() {
                // Break cycles deterministically rather than looping endlessly.
                if let Some(first) = remaining.iter().next().cloned() {
                    layer_ids.push(first);
                }
            }

            let mut layer_tasks = Vec::with_capacity(layer_ids.len());
            for id in &layer_ids {
                remaining.remove(id);
                resolved.insert(id.clone());
                if let Some(task) = by_id.get(id) {
                    layer_tasks.push(task.clone());
                }
            }
            layers.push(GraphLayer {
                depth,
                tasks: layer_tasks,
            });
            depth += 1;
        }
        layers
    }

    pub fn filtered_palette_items(&self) -> Vec<PaletteItem> {
        let mut items = vec![
            PaletteItem {
                label: "View: List".into(),
                subtitle: "Switch left pane to collapsible Agile task list (1)".into(),
                action: PaletteAction::SwitchView(LeftViewMode::Stages),
            },
            PaletteItem {
                label: "View: Board".into(),
                subtitle: "Switch left pane to horizontal Kanban board (2)".into(),
                action: PaletteAction::SwitchView(LeftViewMode::Columns),
            },
            PaletteItem {
                label: "View: Dependencies".into(),
                subtitle: "Switch left pane to topological dependency DAG (3)".into(),
                action: PaletteAction::SwitchView(LeftViewMode::Graph),
            },
            PaletteItem {
                label: if self.board_expanded {
                    "Board: Collapse Board".into()
                } else {
                    "Board: Expand Board Full Width".into()
                },
                subtitle: "Toggle full-width Kanban board (Escape collapses)".into(),
                action: PaletteAction::ToggleBoardExpanded,
            },
            PaletteItem {
                label: "Lens: Review Inbox".into(),
                subtitle: "Open cross-repository Review Inbox".into(),
                action: PaletteAction::SwitchLens(ActiveLens::Inbox),
            },
            PaletteItem {
                label: "Lens: Workspace".into(),
                subtitle: "Return to active repository workspace".into(),
                action: PaletteAction::SwitchLens(ActiveLens::Workspace),
            },
            PaletteItem {
                label: "Lens: Bundles".into(),
                subtitle: "Inspect execution bundles".into(),
                action: PaletteAction::SwitchLens(ActiveLens::Bundles),
            },
            PaletteItem {
                label: "Lens: Claims & Conflicts".into(),
                subtitle: "Inspect active leases, conflict groups, and merge checks".into(),
                action: PaletteAction::SwitchLens(ActiveLens::Claims),
            },
            PaletteItem {
                label: "Lens: Event Frontier".into(),
                subtitle: "Inspect live SSE repository frontier".into(),
                action: PaletteAction::SwitchLens(ActiveLens::Frontier),
            },
            PaletteItem {
                label: format!("Theme: Switch to {}", self.theme.toggle().label()),
                subtitle: "Toggle between Forge Dark and Drafting Table".into(),
                action: PaletteAction::ToggleTheme,
            },
            PaletteItem {
                label: if self.rail_collapsed {
                    "Rail: Expand Navigation Rail".into()
                } else {
                    "Rail: Collapse Navigation Rail".into()
                },
                subtitle: "Toggle left navigation rail (Cmd+\\)".into(),
                action: PaletteAction::ToggleRail,
            },
            PaletteItem {
                label: "PRD: Edit Active PRD".into(),
                subtitle: "Open PRD markdown & decisions in Right Pane".into(),
                action: PaletteAction::OpenPrdEditor,
            },
            PaletteItem {
                label: "PRD: Create Named PRD".into(),
                subtitle: "Scaffold a new PRD via Preview -> Confirm".into(),
                action: PaletteAction::OpenCreatePrd,
            },
            PaletteItem {
                label: "PRD: Plan Active PRD".into(),
                subtitle: "Generate features, drafted tasks, and conflict groups".into(),
                action: PaletteAction::PreviewPlan,
            },
            PaletteItem {
                label: "Tasks: Score & Expansion Queue".into(),
                subtitle: "Score task complexity deterministically or via harness".into(),
                action: PaletteAction::OpenScorePanel,
            },
            PaletteItem {
                label: "Tasks: Promote Drafted to Ready".into(),
                subtitle: "Run review-tasks to promote eligible drafted tasks".into(),
                action: PaletteAction::PreviewPromoteReady,
            },
            PaletteItem {
                label: "Bundles: Create Execution Bundle".into(),
                subtitle: "Group related tasks into a bounded coordination bundle".into(),
                action: PaletteAction::OpenCreateBundle,
            },
            PaletteItem {
                label: "Settings: Global Settings & Harnesses".into(),
                subtitle: "Configure subscription CLI harnesses, guardrails, and ~/.config/anvil/config.yaml".into(),
                action: PaletteAction::OpenSettings,
            },
            PaletteItem {
                label: "Host: Manage Host Profiles".into(),
                subtitle: "Add, remove, or switch saved Workbench host controllers".into(),
                action: PaletteAction::OpenHostManager,
            },
            PaletteItem {
                label: "Host: Config & Activity Logs".into(),
                subtitle: "Inspect host identity, write policy, and redacted controller/frontier logs".into(),
                action: PaletteAction::OpenHostDiagnostics,
            },
        ];

        for host in &self.host_switcher.hosts {
            items.push(PaletteItem {
                label: format!("Host: Switch to {}", host.label),
                subtitle: host.base_url.clone(),
                action: PaletteAction::SwitchHost(host.id.clone()),
            });
        }

        if let Some(catalog) = &self.catalog {
            for repo in &catalog.repositories {
                items.push(PaletteItem {
                    label: format!("Repo: {}", repo.label),
                    subtitle: format!("{} ({})", repo.project_id, repo.id),
                    action: PaletteAction::SelectRepository(repo.id.clone()),
                });
            }
        }

        for task in self.tasks_for_active_prd() {
            items.push(PaletteItem {
                label: format!("Task: {} — {}", task.task_id, task.title),
                subtitle: format!("{} · {} · v{}", task.prd_id, task.status, task.revision),
                action: PaletteAction::SelectTask(task.task_id),
            });
        }

        let needle = self.palette_query.trim().to_ascii_lowercase();
        if needle.is_empty() {
            return items;
        }
        items
            .into_iter()
            .filter(|item| {
                item.label.to_ascii_lowercase().contains(&needle)
                    || item.subtitle.to_ascii_lowercase().contains(&needle)
            })
            .collect()
    }
}

fn extract_payload_array<'a>(
    snapshot: &'a serde_json::Map<String, Value>,
    key: &str,
) -> Option<&'a Vec<Value>> {
    snapshot
        .get("payload")
        .and_then(|p| p.get(key))
        .and_then(Value::as_array)
        .or_else(|| snapshot.get(key).and_then(Value::as_array))
}

fn extract_dependencies(item: &Value, active_prd_id: &str) -> Vec<String> {
    if let Some(refs) = item.get("dependency_refs").and_then(Value::as_array) {
        return refs
            .iter()
            .filter_map(|dep| {
                if let Some(s) = dep.as_str() {
                    return Some(s.to_string());
                }
                let task_id = dep.get("task_id").and_then(Value::as_str)?;
                let dep_prd = dep
                    .get("prd_id")
                    .and_then(Value::as_str)
                    .unwrap_or(active_prd_id);
                if dep_prd == active_prd_id {
                    Some(task_id.to_string())
                } else {
                    Some(format!("{dep_prd}:{task_id}"))
                }
            })
            .collect();
    }
    if let Some(deps) = item.get("dependencies").and_then(Value::as_array) {
        return deps
            .iter()
            .filter_map(|dep| dep.as_str().map(ToString::to_string))
            .collect();
    }
    Vec::new()
}
