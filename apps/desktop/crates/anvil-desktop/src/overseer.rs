//! Overseer Score/Expansion, PRD Creation, and Bundle Create/Checkpoint modals for GPUI.

use crate::WorkbenchShell;
use crate::cas_modal::CasPreviewTarget;
use crate::settings::{is_api_token_provider, provider_from_harness_id};
use crate::state::AppState;
use crate::theme::ThemePalette;
use anvil_client::{
    HarnessBillingModeV2, HarnessIdV2, LlmProviderNameV2, LlmReasoningEffortV2,
    ScoreExpansionCandidateV2, ScoreJobStateV2, assert_valid_bundle_id,
    assert_valid_prd_or_task_id,
};
use gpui::{
    AnyElement, ColorExt, Context, FontWeight, IntoElement, MouseButton, ParentElement, Styled,
    div, prelude::*, px,
};
use std::collections::BTreeSet;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum ScoreScope {
    Task,
    #[default]
    Prd,
    AllPrds,
}

impl ScoreScope {
    pub fn label(self) -> &'static str {
        match self {
            Self::Task => "Selected Task",
            Self::Prd => "Active PRD",
            Self::AllPrds => "All PRDs",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct ScoreModalState {
    pub is_open: bool,
    pub scope: ScoreScope,
    pub rescore: bool,
    pub use_llm: bool,
    pub provider: Option<LlmProviderNameV2>,
    pub model: String,
    pub reasoning_effort: Option<LlmReasoningEffortV2>,
    pub focus_model: bool,
    pub error_banner: Option<String>,
}

impl ScoreModalState {
    pub fn open(&mut self, has_selected_task: bool) {
        self.is_open = true;
        if !has_selected_task && self.scope == ScoreScope::Task {
            self.scope = ScoreScope::Prd;
        }
        self.focus_model = false;
        self.error_banner = None;
    }

    pub fn close(&mut self) {
        self.is_open = false;
        self.focus_model = false;
        self.error_banner = None;
    }

    pub fn push_char(&mut self, ch: char) -> bool {
        if !self.is_open || !self.focus_model || !self.use_llm {
            return false;
        }
        self.model.push(ch);
        self.error_banner = None;
        true
    }

    pub fn pop_char(&mut self) -> bool {
        if !self.is_open || !self.focus_model || !self.use_llm {
            return false;
        }
        self.model.pop();
        self.error_banner = None;
        true
    }

    pub fn build_target(&self, state: &AppState) -> Result<CasPreviewTarget, String> {
        let Some(repo_id) = state.selected_repo_id.clone() else {
            return Err("Select a repository before scoring tasks.".to_string());
        };
        let llm_allow_api = state
            .settings
            .settings
            .as_ref()
            .is_some_and(|s| s.llm_allow_api);
        if self.use_llm
            && let Some(provider) = self.provider
            && is_api_token_provider(provider)
            && !llm_allow_api
        {
            return Err(
                "API-token providers are opt-in and require llm_allow_api=true in Global Settings."
                    .to_string(),
            );
        }

        let (prd_id, all_prds, task_id) = match self.scope {
            ScoreScope::Task => {
                let Some(tid) = state.selected_task_id.clone() else {
                    return Err("Select a task or switch Score scope to Active PRD.".to_string());
                };
                (Some(state.selected_prd_id.clone()), false, Some(tid))
            }
            ScoreScope::Prd => (Some(state.selected_prd_id.clone()), false, None),
            ScoreScope::AllPrds => (None, true, None),
        };

        let model = {
            let trimmed = self.model.trim();
            if self.use_llm && !trimmed.is_empty() {
                Some(trimmed.to_string())
            } else {
                None
            }
        };

        Ok(CasPreviewTarget::Score {
            repository_id: repo_id,
            prd_id,
            all_prds,
            task_id,
            rescore: self.rescore,
            use_llm: self.use_llm,
            provider: if self.use_llm { self.provider } else { None },
            model,
            reasoning_effort: if self.use_llm {
                self.reasoning_effort
            } else {
                None
            },
        })
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum PrdCreateField {
    #[default]
    PrdId,
    Title,
    Summary,
}

impl PrdCreateField {
    pub fn label(self) -> &'static str {
        match self {
            Self::PrdId => "PRD ID (slug, e.g. auth-v2)",
            Self::Title => "Title (optional)",
            Self::Summary => "Summary (optional)",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct PrdCreateModalState {
    pub is_open: bool,
    pub prd_id: String,
    pub title: String,
    pub summary: String,
    pub focused_field: PrdCreateField,
    pub error_banner: Option<String>,
}

impl PrdCreateModalState {
    pub fn open(&mut self) {
        self.is_open = true;
        self.prd_id.clear();
        self.title.clear();
        self.summary.clear();
        self.focused_field = PrdCreateField::PrdId;
        self.error_banner = None;
    }

    pub fn close(&mut self) {
        self.is_open = false;
        self.error_banner = None;
    }

    pub fn field_text(&self, field: PrdCreateField) -> &str {
        match field {
            PrdCreateField::PrdId => &self.prd_id,
            PrdCreateField::Title => &self.title,
            PrdCreateField::Summary => &self.summary,
        }
    }

    fn field_mut(&mut self, field: PrdCreateField) -> &mut String {
        match field {
            PrdCreateField::PrdId => &mut self.prd_id,
            PrdCreateField::Title => &mut self.title,
            PrdCreateField::Summary => &mut self.summary,
        }
    }

    pub fn push_char(&mut self, ch: char) -> bool {
        if !self.is_open {
            return false;
        }
        let field = self.focused_field;
        self.field_mut(field).push(ch);
        self.error_banner = None;
        true
    }

    pub fn pop_char(&mut self) -> bool {
        if !self.is_open {
            return false;
        }
        let field = self.focused_field;
        self.field_mut(field).pop();
        self.error_banner = None;
        true
    }

    pub fn build_target(&self, repo_id: &str) -> Result<CasPreviewTarget, String> {
        let trimmed_id = self.prd_id.trim();
        let valid_id = assert_valid_prd_or_task_id("prd_id", trimmed_id)
            .map_err(|_| "Enter a valid PRD ID (alphanumeric, -, _, ., no '..').".to_string())?;
        if matches!(valid_id.to_ascii_lowercase().as_str(), "create" | "prd") {
            return Err("PRD IDs 'create' and 'prd' are reserved.".to_string());
        }
        let title = {
            let t = self.title.trim();
            if t.is_empty() {
                None
            } else {
                Some(t.to_string())
            }
        };
        let summary = {
            let s = self.summary.trim();
            if s.is_empty() {
                None
            } else {
                Some(s.to_string())
            }
        };
        Ok(CasPreviewTarget::PrdCreate {
            repository_id: repo_id.to_string(),
            prd_id: valid_id.to_string(),
            title,
            summary,
            markdown: None,
        })
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum BundleCreateField {
    #[default]
    BundleId,
    Coordinator,
}

impl BundleCreateField {
    pub fn label(self) -> &'static str {
        match self {
            Self::BundleId => "Bundle ID (e.g. B:001)",
            Self::Coordinator => "Coordinator Actor (optional)",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct BundleCreateModalState {
    pub is_open: bool,
    pub bundle_id: String,
    pub coordinator: String,
    pub selected_task_ids: BTreeSet<String>,
    pub focused_field: BundleCreateField,
    pub error_banner: Option<String>,
}

impl BundleCreateModalState {
    pub fn open(&mut self, suggested_bundle_id: String, initial_task_ids: Vec<String>) {
        self.is_open = true;
        self.bundle_id = suggested_bundle_id;
        self.coordinator.clear();
        self.selected_task_ids = initial_task_ids.into_iter().collect();
        self.focused_field = BundleCreateField::BundleId;
        self.error_banner = None;
    }

    pub fn close(&mut self) {
        self.is_open = false;
        self.error_banner = None;
    }

    pub fn toggle_task(&mut self, task_id: &str) {
        if self.selected_task_ids.contains(task_id) {
            self.selected_task_ids.remove(task_id);
        } else {
            self.selected_task_ids.insert(task_id.to_string());
        }
        self.error_banner = None;
    }

    pub fn field_text(&self, field: BundleCreateField) -> &str {
        match field {
            BundleCreateField::BundleId => &self.bundle_id,
            BundleCreateField::Coordinator => &self.coordinator,
        }
    }

    fn field_mut(&mut self, field: BundleCreateField) -> &mut String {
        match field {
            BundleCreateField::BundleId => &mut self.bundle_id,
            BundleCreateField::Coordinator => &mut self.coordinator,
        }
    }

    pub fn push_char(&mut self, ch: char) -> bool {
        if !self.is_open {
            return false;
        }
        let field = self.focused_field;
        self.field_mut(field).push(ch);
        self.error_banner = None;
        true
    }

    pub fn pop_char(&mut self) -> bool {
        if !self.is_open {
            return false;
        }
        let field = self.focused_field;
        self.field_mut(field).pop();
        self.error_banner = None;
        true
    }

    pub fn build_target(&self, repo_id: &str, prd_id: &str) -> Result<CasPreviewTarget, String> {
        let valid_bundle = assert_valid_bundle_id(self.bundle_id.trim())
            .map_err(|_| "Enter a valid Bundle ID (e.g. B:001).".to_string())?;
        if self.selected_task_ids.is_empty() {
            return Err("Select at least one task to include in the bundle.".to_string());
        }
        let coordinator = {
            let c = self.coordinator.trim();
            if c.is_empty() {
                None
            } else {
                Some(c.to_string())
            }
        };
        Ok(CasPreviewTarget::BundleCreate {
            repository_id: repo_id.to_string(),
            bundle_id: valid_bundle.to_string(),
            prd_id: prd_id.to_string(),
            task_ids: self.selected_task_ids.iter().cloned().collect(),
            coordinator,
        })
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum BundleCheckpointField {
    #[default]
    CommitSha,
    PrUrl,
}

impl BundleCheckpointField {
    pub fn label(self) -> &'static str {
        match self {
            Self::CommitSha => "Commit SHA (optional)",
            Self::PrUrl => "Pull Request URL (optional)",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct BundleCheckpointModalState {
    pub is_open: bool,
    pub bundle_id: String,
    pub commit_sha: String,
    pub pr_url: String,
    pub focused_field: BundleCheckpointField,
    pub error_banner: Option<String>,
}

impl BundleCheckpointModalState {
    pub fn open(&mut self, bundle_id: String) {
        self.is_open = true;
        self.bundle_id = bundle_id;
        self.commit_sha.clear();
        self.pr_url.clear();
        self.focused_field = BundleCheckpointField::CommitSha;
        self.error_banner = None;
    }

    pub fn close(&mut self) {
        self.is_open = false;
        self.error_banner = None;
    }

    pub fn field_text(&self, field: BundleCheckpointField) -> &str {
        match field {
            BundleCheckpointField::CommitSha => &self.commit_sha,
            BundleCheckpointField::PrUrl => &self.pr_url,
        }
    }

    fn field_mut(&mut self, field: BundleCheckpointField) -> &mut String {
        match field {
            BundleCheckpointField::CommitSha => &mut self.commit_sha,
            BundleCheckpointField::PrUrl => &mut self.pr_url,
        }
    }

    pub fn push_char(&mut self, ch: char) -> bool {
        if !self.is_open {
            return false;
        }
        let field = self.focused_field;
        self.field_mut(field).push(ch);
        self.error_banner = None;
        true
    }

    pub fn pop_char(&mut self) -> bool {
        if !self.is_open {
            return false;
        }
        let field = self.focused_field;
        self.field_mut(field).pop();
        self.error_banner = None;
        true
    }

    pub fn build_target(&self, repo_id: &str) -> Result<CasPreviewTarget, String> {
        let valid_bundle = assert_valid_bundle_id(self.bundle_id.trim())
            .map_err(|_| "Invalid bundle identifier.".to_string())?;
        let commit_sha = {
            let s = self.commit_sha.trim();
            if s.is_empty() {
                None
            } else {
                Some(s.to_string())
            }
        };
        let pr_url = {
            let p = self.pr_url.trim();
            if p.is_empty() {
                None
            } else {
                Some(p.to_string())
            }
        };
        if commit_sha.is_none() && pr_url.is_none() {
            return Err("Enter a Commit SHA or PR URL before checkpointing a bundle.".to_string());
        }
        Ok(CasPreviewTarget::BundleCheckpoint {
            repository_id: repo_id.to_string(),
            bundle_id: valid_bundle.to_string(),
            commit_sha,
            pr_url,
        })
    }
}

pub fn render_score_modal(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> Option<AnyElement> {
    if !state.score_modal.is_open {
        return None;
    }
    let modal = &state.score_modal;
    let has_task = state.selected_task_id.is_some();
    let llm_allow_api = state
        .settings
        .settings
        .as_ref()
        .is_some_and(|s| s.llm_allow_api);

    let mut card = div()
        .id("score-modal-card")
        .w(px(680.0))
        .max_h(px(720.0))
        .overflow_y_scroll()
        .p(px(state.design.spacing.lg))
        .rounded(px(palette.radius_px))
        .border_1()
        .border_color(palette.border_strong)
        .bg(palette.bg_elevated)
        .on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation())
        .flex()
        .flex_col()
        .gap(px(state.design.spacing.md))
        .child(
            div()
                .flex()
                .items_center()
                .justify_between()
                .child(
                    div()
                        .text_size(px(state.design.typography.md))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.ink_primary)
                        .child("Score Tasks & Expansion Queue"),
                )
                .child(
                    div()
                        .id("score-close-btn")
                        .px(px(10.0))
                        .py(px(4.0))
                        .rounded(px(palette.radius_px))
                        .border_1()
                        .border_color(palette.border_subtle)
                        .bg(palette.bg_card)
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_secondary)
                        .cursor_pointer()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(|shell, _, _, cx| shell.close_score_modal(cx)),
                        )
                        .child("Close (Esc)"),
                ),
        );

    let mut scope_row = div().flex().flex_wrap().items_center().gap(px(6.0));
    for (idx, scope) in [ScoreScope::Task, ScoreScope::Prd, ScoreScope::AllPrds]
        .into_iter()
        .enumerate()
    {
        let disabled = scope == ScoreScope::Task && !has_task;
        let selected = modal.scope == scope;
        let mut btn = div()
            .id(("score-scope", idx))
            .px(px(8.0))
            .py(px(4.0))
            .rounded(px(palette.radius_px))
            .border_1()
            .border_color(if selected {
                palette.accent
            } else {
                palette.border_subtle
            })
            .bg(if selected {
                palette.accent_soft
            } else {
                palette.bg_card
            })
            .text_size(px(state.design.typography.xs))
            .text_color(if disabled {
                palette.ink_muted
            } else {
                palette.ink_primary
            })
            .child(scope.label());
        if !disabled {
            btn = btn.cursor_pointer().on_mouse_down(
                MouseButton::Left,
                cx.listener(move |shell, _, _, cx| shell.set_score_scope(scope, cx)),
            );
        }
        scope_row = scope_row.child(btn);
    }

    scope_row = scope_row.child(
        div()
            .id("score-rescore-toggle")
            .px(px(8.0))
            .py(px(4.0))
            .rounded(px(palette.radius_px))
            .border_1()
            .border_color(if modal.rescore {
                palette.accent
            } else {
                palette.border_subtle
            })
            .bg(if modal.rescore {
                palette.accent_soft
            } else {
                palette.bg_card
            })
            .text_size(px(state.design.typography.xs))
            .text_color(palette.ink_primary)
            .cursor_pointer()
            .on_mouse_down(
                MouseButton::Left,
                cx.listener(|shell, _, _, cx| shell.toggle_score_rescore(cx)),
            )
            .child(if modal.rescore {
                "[x] Rescore Existing"
            } else {
                "[ ] Rescore Existing"
            }),
    );
    card = card.child(
        div()
            .flex()
            .flex_col()
            .gap(px(4.0))
            .child(
                div()
                    .text_size(px(state.design.typography.xs))
                    .text_color(palette.ink_muted)
                    .child("SCOPE"),
            )
            .child(scope_row),
    );

    let mut mode_row = div().flex().flex_wrap().items_center().gap(px(6.0)).child(
        div()
            .id("score-mode-deterministic")
            .px(px(8.0))
            .py(px(4.0))
            .rounded(px(palette.radius_px))
            .border_1()
            .border_color(if !modal.use_llm {
                palette.accent
            } else {
                palette.border_subtle
            })
            .bg(if !modal.use_llm {
                palette.accent_soft
            } else {
                palette.bg_card
            })
            .text_size(px(state.design.typography.xs))
            .text_color(palette.ink_primary)
            .cursor_pointer()
            .on_mouse_down(
                MouseButton::Left,
                cx.listener(|shell, _, _, cx| shell.set_score_mode(false, None, cx)),
            )
            .child("Deterministic (Fast)"),
    );

    if let Some(harnesses) = &state.settings.harnesses {
        for (idx, h) in harnesses.harnesses.iter().enumerate() {
            let provider = provider_from_harness_id(h.id);
            let is_api = h.billing_mode == HarnessBillingModeV2::ApiToken;
            let allowed = !is_api || llm_allow_api;
            let active = modal.use_llm && modal.provider == Some(provider);
            let badge = if !h.available {
                "unavail"
            } else if is_api {
                "api"
            } else {
                "sub"
            };
            let mut btn = div()
                .id(("score-harness", idx))
                .px(px(8.0))
                .py(px(4.0))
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
                .text_color(if allowed {
                    palette.ink_primary
                } else {
                    palette.ink_muted
                })
                .child(format!("{} ({badge})", h.label));
            if allowed {
                btn = btn.cursor_pointer().on_mouse_down(
                    MouseButton::Left,
                    cx.listener(move |shell, _, _, cx| {
                        shell.set_score_mode(true, Some(provider), cx);
                    }),
                );
            }
            mode_row = mode_row.child(btn);
        }
    } else {
        for (idx, (id, label)) in [
            (HarnessIdV2::AgentSdk, "Agent SDK"),
            (HarnessIdV2::Codex, "Codex"),
            (HarnessIdV2::Agy, "AGY"),
        ]
        .into_iter()
        .enumerate()
        {
            let provider = provider_from_harness_id(id);
            let active = modal.use_llm && modal.provider == Some(provider);
            mode_row = mode_row.child(
                div()
                    .id(("score-fallback-harness", idx))
                    .px(px(8.0))
                    .py(px(4.0))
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
                    .text_color(palette.ink_primary)
                    .cursor_pointer()
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(move |shell, _, _, cx| {
                            shell.set_score_mode(true, Some(provider), cx);
                        }),
                    )
                    .child(format!("{label} (sub)")),
            );
        }
    }

    card = card.child(
        div()
            .flex()
            .flex_col()
            .gap(px(4.0))
            .child(
                div()
                    .text_size(px(state.design.typography.xs))
                    .text_color(palette.ink_muted)
                    .child("SCORING ENGINE"),
            )
            .child(mode_row),
    );

    if modal.use_llm {
        let model_display = if modal.model.is_empty() {
            "Optional model override (uses Settings default if blank)".to_string()
        } else {
            modal.model.clone()
        };
        let mut effort_row = div().flex().flex_wrap().items_center().gap(px(4.0));
        for (idx, (val, label)) in [
            (None, "Default"),
            (Some(LlmReasoningEffortV2::Low), "Low"),
            (Some(LlmReasoningEffortV2::Medium), "Medium"),
            (Some(LlmReasoningEffortV2::High), "High"),
            (Some(LlmReasoningEffortV2::Xhigh), "Xhigh"),
        ]
        .into_iter()
        .enumerate()
        {
            let active = modal.reasoning_effort == val;
            effort_row = effort_row.child(
                div()
                    .id(("score-effort", idx))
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
                    .text_color(palette.ink_primary)
                    .cursor_pointer()
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(move |shell, _, _, cx| shell.set_score_effort(val, cx)),
                    )
                    .child(label),
            );
        }
        card = card
            .child(
                div()
                    .flex()
                    .flex_col()
                    .gap(px(2.0))
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_muted)
                            .child("MODEL OVERRIDE"),
                    )
                    .child(
                        div()
                            .id("score-model-input")
                            .px(px(8.0))
                            .py(px(5.0))
                            .rounded(px(palette.radius_px))
                            .border_1()
                            .border_color(if modal.focus_model {
                                palette.accent
                            } else {
                                palette.border_subtle
                            })
                            .bg(palette.bg_input)
                            .text_size(px(state.design.typography.xs))
                            .text_color(if modal.model.is_empty() {
                                palette.ink_muted
                            } else {
                                palette.ink_primary
                            })
                            .cursor_pointer()
                            .on_mouse_down(
                                MouseButton::Left,
                                cx.listener(|shell, _, _, cx| shell.focus_score_model(cx)),
                            )
                            .child(model_display),
                    ),
            )
            .child(
                div()
                    .flex()
                    .flex_col()
                    .gap(px(4.0))
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_muted)
                            .child("REASONING EFFORT"),
                    )
                    .child(effort_row),
            );
    }

    if let Some(job) = &state.active_score_job {
        let (st_label, fg, bg) = match job.state {
            ScoreJobStateV2::Queued => ("Queued", palette.status_warn, palette.status_warn_bg),
            ScoreJobStateV2::Running => ("Running", palette.status_warn, palette.status_warn_bg),
            ScoreJobStateV2::Succeeded => {
                ("Succeeded", palette.status_pass, palette.status_pass_bg)
            }
            ScoreJobStateV2::Failed => ("Failed", palette.status_danger, palette.status_danger_bg),
        };
        let detail = if let Some(msg) = &job.error_message {
            msg.clone()
        } else {
            format!(
                "Job {} · scored {} task(s) via {}",
                &job.job_id[..job.job_id.len().min(8)],
                job.scored_count,
                job.provider_used.as_deref().unwrap_or("pending")
            )
        };
        card = card.child(
            div()
                .p(px(state.design.spacing.sm))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(fg)
                .bg(bg)
                .flex()
                .flex_col()
                .gap(px(2.0))
                .child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(fg)
                        .child(format!("Score Job: {st_label}")),
                )
                .child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_primary)
                        .child(detail),
                ),
        );
    }

    let queue: &[ScoreExpansionCandidateV2] = state.latest_expansion_queue();
    let mut queue_box = div()
        .p(px(state.design.spacing.sm))
        .rounded(px(palette.radius_px))
        .border_1()
        .border_color(palette.border_subtle)
        .bg(palette.bg_card)
        .flex()
        .flex_col()
        .gap(px(4.0))
        .child(
            div()
                .text_size(px(state.design.typography.xs))
                .font_weight(FontWeight::SEMIBOLD)
                .text_color(palette.ink_muted)
                .child(format!("EXPANSION QUEUE ({})", queue.len())),
        );
    if queue.is_empty() {
        queue_box = queue_box.child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_secondary)
                .child("No tasks currently exceed the expansion complexity threshold."),
        );
    } else {
        for (idx, item) in queue.iter().enumerate() {
            let tid = item.task_id.clone();
            queue_box = queue_box.child(
                div()
                    .id(("score-expansion-item", idx))
                    .p(px(6.0))
                    .rounded(px(palette.radius_px))
                    .border_1()
                    .border_color(palette.border_subtle)
                    .bg(palette.bg_elevated)
                    .flex()
                    .items_center()
                    .justify_between()
                    .cursor_pointer()
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(move |shell, _, _, cx| {
                            shell.close_score_modal(cx);
                            shell.select_task(tid.clone(), cx);
                        }),
                    )
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_primary)
                            .child(format!("{} · {}", item.task_id, item.title)),
                    )
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.status_warn)
                            .child(format!(
                                "C{} · {} subtasks · d{}",
                                item.complexity, item.suggested_subtasks, item.depth
                            )),
                    ),
            );
        }
    }
    card = card.child(queue_box);

    if let Some(err) = &modal.error_banner {
        card = card.child(render_error_banner(state, palette, err));
    }

    card = card.child(
        div()
            .flex()
            .items_center()
            .justify_end()
            .gap(px(8.0))
            .child(
                div()
                    .id("score-preview-btn")
                    .px(px(12.0))
                    .py(px(6.0))
                    .rounded(px(palette.radius_px))
                    .border_1()
                    .border_color(palette.accent)
                    .bg(palette.accent_soft)
                    .text_size(px(state.design.typography.xs))
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(palette.ink_primary)
                    .cursor_pointer()
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(|shell, _, _, cx| shell.request_score_preview(cx)),
                    )
                    .child("Preview Score -> Confirm"),
            ),
    );

    Some(wrap_modal_scrim("score-modal-scrim", palette, card))
}

pub fn render_prd_create_modal(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> Option<AnyElement> {
    if !state.prd_create_modal.is_open {
        return None;
    }
    let modal = &state.prd_create_modal;
    let mut card = div()
        .id("prd-create-modal-card")
        .w(px(520.0))
        .p(px(state.design.spacing.lg))
        .rounded(px(palette.radius_px))
        .border_1()
        .border_color(palette.border_strong)
        .bg(palette.bg_elevated)
        .on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation())
        .flex()
        .flex_col()
        .gap(px(state.design.spacing.sm))
        .child(
            div()
                .flex()
                .items_center()
                .justify_between()
                .child(
                    div()
                        .text_size(px(state.design.typography.md))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.ink_primary)
                        .child("Create Named PRD"),
                )
                .child(
                    div()
                        .id("prd-create-close-btn")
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
                            cx.listener(|shell, _, _, cx| shell.close_prd_create_modal(cx)),
                        )
                        .child("Cancel (Esc)"),
                ),
        );

    for field in [
        PrdCreateField::PrdId,
        PrdCreateField::Title,
        PrdCreateField::Summary,
    ] {
        let value = modal.field_text(field);
        let focused = modal.focused_field == field;
        card = card.child(render_simple_input(
            ("prd-create-field", field as usize),
            field.label(),
            value,
            if field == PrdCreateField::PrdId {
                "auth-v2"
            } else {
                ""
            },
            focused,
            state,
            palette,
            cx.listener(move |shell, _, _, cx| shell.focus_prd_create_field(field, cx)),
        ));
    }

    if let Some(err) = &modal.error_banner {
        card = card.child(render_error_banner(state, palette, err));
    }

    card = card.child(
        div()
            .flex()
            .justify_end()
            .child(
                div()
                    .id("prd-create-preview-btn")
                    .px(px(12.0))
                    .py(px(6.0))
                    .rounded(px(palette.radius_px))
                    .border_1()
                    .border_color(palette.accent)
                    .bg(palette.accent_soft)
                    .text_size(px(state.design.typography.xs))
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(palette.ink_primary)
                    .cursor_pointer()
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(|shell, _, _, cx| shell.request_prd_create_preview(cx)),
                    )
                    .child("Preview Create PRD"),
            ),
    );

    Some(wrap_modal_scrim("prd-create-modal-scrim", palette, card))
}

pub fn render_bundle_create_modal(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> Option<AnyElement> {
    if !state.bundle_create_modal.is_open {
        return None;
    }
    let modal = &state.bundle_create_modal;
    let tasks = state.tasks_for_active_prd();
    let mut card = div()
        .id("bundle-create-modal-card")
        .w(px(580.0))
        .max_h(px(680.0))
        .overflow_y_scroll()
        .p(px(state.design.spacing.lg))
        .rounded(px(palette.radius_px))
        .border_1()
        .border_color(palette.border_strong)
        .bg(palette.bg_elevated)
        .on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation())
        .flex()
        .flex_col()
        .gap(px(state.design.spacing.sm))
        .child(
            div()
                .flex()
                .items_center()
                .justify_between()
                .child(
                    div()
                        .text_size(px(state.design.typography.md))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.ink_primary)
                        .child("Create Execution Bundle"),
                )
                .child(
                    div()
                        .id("bundle-create-close-btn")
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
                            cx.listener(|shell, _, _, cx| shell.close_bundle_create_modal(cx)),
                        )
                        .child("Cancel (Esc)"),
                ),
        );

    for field in [BundleCreateField::BundleId, BundleCreateField::Coordinator] {
        let value = modal.field_text(field);
        let focused = modal.focused_field == field;
        card = card.child(render_simple_input(
            ("bundle-create-field", field as usize),
            field.label(),
            value,
            if field == BundleCreateField::BundleId {
                "B:001"
            } else {
                "e.g. coordinator"
            },
            focused,
            state,
            palette,
            cx.listener(move |shell, _, _, cx| shell.focus_bundle_create_field(field, cx)),
        ));
    }

    let mut task_chips = div().flex().flex_wrap().gap(px(4.0));
    for (idx, t) in tasks.iter().enumerate() {
        let tid = t.task_id.clone();
        let selected = modal.selected_task_ids.contains(&tid);
        task_chips = task_chips.child(
            div()
                .id(("bundle-task-chip", idx))
                .px(px(8.0))
                .py(px(4.0))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(if selected {
                    palette.accent
                } else {
                    palette.border_subtle
                })
                .bg(if selected {
                    palette.accent_soft
                } else {
                    palette.bg_card
                })
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_primary)
                .cursor_pointer()
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(move |shell, _, _, cx| {
                        shell.toggle_bundle_create_task(tid.clone(), cx);
                    }),
                )
                .child(format!(
                    "{} {} ({})",
                    if selected { "[x]" } else { "[ ]" },
                    t.task_id,
                    t.status
                )),
        );
    }

    card = card.child(
        div()
            .flex()
            .flex_col()
            .gap(px(4.0))
            .child(
                div()
                    .text_size(px(state.design.typography.xs))
                    .text_color(palette.ink_muted)
                    .child(format!("MEMBER TASKS ({})", modal.selected_task_ids.len())),
            )
            .child(task_chips),
    );

    if let Some(err) = &modal.error_banner {
        card = card.child(render_error_banner(state, palette, err));
    }

    card = card.child(
        div()
            .flex()
            .justify_end()
            .child(
                div()
                    .id("bundle-create-preview-btn")
                    .px(px(12.0))
                    .py(px(6.0))
                    .rounded(px(palette.radius_px))
                    .border_1()
                    .border_color(palette.accent)
                    .bg(palette.accent_soft)
                    .text_size(px(state.design.typography.xs))
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(palette.ink_primary)
                    .cursor_pointer()
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(|shell, _, _, cx| shell.request_bundle_create_preview(cx)),
                    )
                    .child("Preview Create Bundle"),
            ),
    );

    Some(wrap_modal_scrim("bundle-create-modal-scrim", palette, card))
}

pub fn render_bundle_checkpoint_modal(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> Option<AnyElement> {
    if !state.bundle_checkpoint_modal.is_open {
        return None;
    }
    let modal = &state.bundle_checkpoint_modal;
    let mut card = div()
        .id("bundle-checkpoint-modal-card")
        .w(px(520.0))
        .p(px(state.design.spacing.lg))
        .rounded(px(palette.radius_px))
        .border_1()
        .border_color(palette.border_strong)
        .bg(palette.bg_elevated)
        .on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation())
        .flex()
        .flex_col()
        .gap(px(state.design.spacing.sm))
        .child(
            div()
                .flex()
                .items_center()
                .justify_between()
                .child(
                    div()
                        .text_size(px(state.design.typography.md))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.ink_primary)
                        .child(format!("Checkpoint Bundle {}", modal.bundle_id)),
                )
                .child(
                    div()
                        .id("bundle-checkpoint-close-btn")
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
                            cx.listener(|shell, _, _, cx| shell.close_bundle_checkpoint_modal(cx)),
                        )
                        .child("Cancel (Esc)"),
                ),
        );

    for field in [
        BundleCheckpointField::CommitSha,
        BundleCheckpointField::PrUrl,
    ] {
        let value = modal.field_text(field);
        let focused = modal.focused_field == field;
        card = card.child(render_simple_input(
            ("bundle-ckpt-field", field as usize),
            field.label(),
            value,
            if field == BundleCheckpointField::CommitSha {
                "deadbeef..."
            } else {
                "https://example.test/pr/1"
            },
            focused,
            state,
            palette,
            cx.listener(move |shell, _, _, cx| shell.focus_bundle_checkpoint_field(field, cx)),
        ));
    }

    if let Some(err) = &modal.error_banner {
        card = card.child(render_error_banner(state, palette, err));
    }

    card = card.child(
        div()
            .flex()
            .justify_end()
            .child(
                div()
                    .id("bundle-checkpoint-preview-btn")
                    .px(px(12.0))
                    .py(px(6.0))
                    .rounded(px(palette.radius_px))
                    .border_1()
                    .border_color(palette.accent)
                    .bg(palette.accent_soft)
                    .text_size(px(state.design.typography.xs))
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(palette.ink_primary)
                    .cursor_pointer()
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(|shell, _, _, cx| {
                            shell.request_bundle_checkpoint_preview(cx);
                        }),
                    )
                    .child("Preview Checkpoint"),
            ),
    );

    Some(wrap_modal_scrim(
        "bundle-checkpoint-modal-scrim",
        palette,
        card,
    ))
}

#[allow(clippy::too_many_arguments)]
fn render_simple_input(
    id: (&'static str, usize),
    label: &str,
    value: &str,
    placeholder: &str,
    focused: bool,
    state: &AppState,
    palette: &ThemePalette,
    on_click: impl Fn(&gpui::MouseDownEvent, &mut gpui::Window, &mut gpui::App) + 'static,
) -> AnyElement {
    let display = if value.is_empty() {
        placeholder.to_string()
    } else {
        value.to_string()
    };
    div()
        .id(id)
        .flex()
        .flex_col()
        .gap(px(2.0))
        .child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_muted)
                .child(label.to_string()),
        )
        .child(
            div()
                .px(px(8.0))
                .py(px(5.0))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(if focused {
                    palette.accent
                } else {
                    palette.border_subtle
                })
                .bg(palette.bg_input)
                .text_size(px(state.design.typography.xs))
                .text_color(if value.is_empty() {
                    palette.ink_muted
                } else {
                    palette.ink_primary
                })
                .cursor_pointer()
                .on_mouse_down(MouseButton::Left, on_click)
                .child(display),
        )
        .into_any_element()
}

fn render_error_banner(state: &AppState, palette: &ThemePalette, msg: &str) -> AnyElement {
    div()
        .p(px(state.design.spacing.sm))
        .rounded(px(palette.radius_px))
        .border_1()
        .border_color(palette.status_danger)
        .bg(palette.status_danger_bg)
        .text_size(px(state.design.typography.xs))
        .text_color(palette.status_danger)
        .child(msg.to_string())
        .into_any_element()
}

fn wrap_modal_scrim(id: &'static str, palette: &ThemePalette, card: impl IntoElement) -> AnyElement {
    div()
        .id(id)
        .absolute()
        .top_0()
        .left_0()
        .size_full()
        .bg(palette.bg_app.opacity(0.68))
        .flex()
        .items_center()
        .justify_center()
        .child(card)
        .into_any_element()
}
