//! CAS Preview -> Confirm modal state machine and GPUI overlay (`Cmd+Enter` / `Escape`).

use crate::state::AppState;
use crate::theme::ThemePalette;
use crate::WorkbenchShell;
use anvil_client::{
    CloseResolution, ExecutionPreviewOperation, LlmProviderNameV2, LlmReasoningEffortV2,
    PrdActionKind, PreviewResolutionV2, TaskActionKind,
};
use gpui::{
    AnyElement, Context, FontWeight, IntoElement, MouseButton, ParentElement, Styled, div,
    prelude::*, px,
};

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CasPreviewTarget {
    TaskAction {
        repository_id: String,
        prd_id: String,
        task_id: String,
        action: TaskActionKind,
        task_version: String,
    },
    PrdAction {
        repository_id: String,
        prd_id: String,
        action: PrdActionKind,
        expected_revision: u64,
        decision_id: Option<String>,
        resolution: Option<String>,
    },
    Execution {
        repository_id: String,
        prd_id: String,
        task_id: String,
        operation: ExecutionPreviewOperation,
        task_version: String,
        prior_inspection_id: Option<String>,
    },
    ExecutionMetadata {
        repository_id: String,
    },
    ClaimRenew {
        repository_id: String,
        prd_id: String,
        task_id: String,
        claim_id: Option<String>,
        lease_minutes: Option<u64>,
    },
    Score {
        repository_id: String,
        prd_id: Option<String>,
        all_prds: bool,
        task_id: Option<String>,
        rescore: bool,
        use_llm: bool,
        provider: Option<LlmProviderNameV2>,
        model: Option<String>,
        reasoning_effort: Option<LlmReasoningEffortV2>,
    },
    Plan {
        repository_id: String,
        prd_id: Option<String>,
        expected_prd_revision: Option<u64>,
        expected_source_digest: Option<String>,
        use_llm: bool,
        provider: Option<LlmProviderNameV2>,
        model: Option<String>,
        reasoning_effort: Option<LlmReasoningEffortV2>,
        propose_bundles: bool,
    },
    ReviewTasks {
        repository_id: String,
        prd_id: Option<String>,
        all_prds: bool,
        task_ids: Option<Vec<String>>,
    },
    PrdCreate {
        repository_id: String,
        prd_id: String,
        title: Option<String>,
        summary: Option<String>,
        markdown: Option<String>,
    },
    BundleCreate {
        repository_id: String,
        bundle_id: String,
        prd_id: String,
        task_ids: Vec<String>,
        coordinator: Option<String>,
    },
    BundleCheckpoint {
        repository_id: String,
        bundle_id: String,
        commit_sha: Option<String>,
        pr_url: Option<String>,
    },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CasModalState {
    Loading {
        target: CasPreviewTarget,
        label: String,
    },
    Ready(Box<CasReadyModal>),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum CasModalFocusField {
    #[default]
    Reason,
    DuplicateOf,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CasReadyModal {
    pub target: CasPreviewTarget,
    pub preview_id: String,
    pub title: String,
    pub details: Vec<String>,
    pub requires_confirmation: bool,
    pub requires_reason: bool,
    pub resolutions: Vec<PreviewResolutionV2>,
    pub reason: String,
    pub selected_resolution: Option<CloseResolution>,
    pub duplicate_of: String,
    pub focus_field: CasModalFocusField,
    pub submitting: bool,
    pub outcome_unknown_banner: Option<String>,
    pub error_banner: Option<String>,
}

impl CasReadyModal {
    pub fn needs_duplicate_of(&self) -> bool {
        self.selected_resolution == Some(CloseResolution::Duplicate)
    }

    pub fn can_confirm(&self) -> bool {
        if self.submitting || self.outcome_unknown_banner.is_some() {
            return false;
        }
        if !self.resolutions.is_empty() && self.selected_resolution.is_none() {
            return false;
        }
        if self.needs_duplicate_of() && self.duplicate_of.trim().is_empty() {
            return false;
        }
        if self.requires_reason && self.reason.trim().is_empty() {
            return false;
        }
        true
    }

    pub fn validation_error(&self) -> Option<&'static str> {
        if self.outcome_unknown_banner.is_some() {
            return Some("Refresh canonical state before taking further action.");
        }
        if !self.resolutions.is_empty() && self.selected_resolution.is_none() {
            return Some("Select a close resolution before confirming.");
        }
        if self.needs_duplicate_of() && self.duplicate_of.trim().is_empty() {
            return Some("Name the task ID this task duplicates before confirming.");
        }
        if self.requires_reason && self.reason.trim().is_empty() {
            return Some("A reason is required for this workflow action.");
        }
        None
    }

    pub fn select_resolution_id(&mut self, id: &str) {
        self.selected_resolution = parse_close_resolution(id);
        if self.selected_resolution == Some(CloseResolution::Duplicate) {
            self.focus_field = CasModalFocusField::DuplicateOf;
        } else {
            self.duplicate_of.clear();
            self.focus_field = CasModalFocusField::Reason;
        }
    }
}

pub fn parse_close_resolution(id: &str) -> Option<CloseResolution> {
    match id {
        "duplicate" => Some(CloseResolution::Duplicate),
        "cancelled" => Some(CloseResolution::Cancelled),
        "wont_do" => Some(CloseResolution::WontDo),
        "obsolete" => Some(CloseResolution::Obsolete),
        "cannot_reproduce" => Some(CloseResolution::CannotReproduce),
        _ => None,
    }
}

pub fn render_cas_modal(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> Option<AnyElement> {
    let modal = state.cas_modal.as_ref()?;

    let card = match modal {
        CasModalState::Loading { label, .. } => div()
            .id("cas-modal-card")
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
                    .text_size(px(state.design.typography.md))
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(palette.ink_primary)
                    .child(format!("Preparing preview: {label}...")),
            )
            .child(
                div()
                    .id("cas-cancel-btn")
                    .self_end()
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
                        cx.listener(|shell, _, _, cx| shell.close_cas_modal(cx)),
                    )
                    .child("Cancel (Esc)"),
            ),
        CasModalState::Ready(ready) => {
            let mut card = div()
                .id("cas-modal-card")
                .w(px(540.0))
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
                                .child(ready.title.clone()),
                        )
                        .child(
                            div()
                                .text_size(px(state.design.typography.xs))
                                .text_color(palette.ink_muted)
                                .child(if ready.requires_confirmation {
                                    "CAS Confirmation Required"
                                } else {
                                    "CAS Preview -> Confirm"
                                }),
                        ),
                );

            for d in &ready.details {
                card = card.child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_secondary)
                        .child(format!("• {d}")),
                );
            }

            if !ready.resolutions.is_empty() {
                let mut res_row = div().flex().flex_wrap().gap(px(6.0));
                for (idx, r) in ready.resolutions.iter().enumerate() {
                    let res_id = r.id.clone();
                    let active =
                        ready.selected_resolution == parse_close_resolution(&r.id);
                    res_row = res_row.child(
                        div()
                            .id(("cas-resolution", idx))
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
                                    shell.select_cas_resolution(&res_id, cx);
                                }),
                            )
                            .child(r.label.clone()),
                    );
                }
                card = card.child(res_row);
            }

            if ready.needs_duplicate_of() {
                let dup_focused = ready.focus_field == CasModalFocusField::DuplicateOf;
                card = card.child(
                    div()
                        .id("cas-duplicate-of-box")
                        .p(px(8.0))
                        .rounded(px(palette.radius_px))
                        .border_1()
                        .border_color(if dup_focused {
                            palette.accent
                        } else {
                            palette.border_strong
                        })
                        .bg(palette.bg_input)
                        .cursor_text()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(|shell, _, _, cx| {
                                shell.focus_cas_field(CasModalFocusField::DuplicateOf, cx);
                            }),
                        )
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_primary)
                        .child(if ready.duplicate_of.is_empty() {
                            "Duplicate of task ID (e.g. T009)...".to_string()
                        } else {
                            format!("Duplicate of: {}", ready.duplicate_of)
                        }),
                );
            }

            if ready.requires_reason {
                let reason_focused = ready.focus_field == CasModalFocusField::Reason;
                card = card.child(
                    div()
                        .id("cas-reason-box")
                        .p(px(8.0))
                        .rounded(px(palette.radius_px))
                        .border_1()
                        .border_color(if reason_focused {
                            palette.accent
                        } else {
                            palette.border_strong
                        })
                        .bg(palette.bg_input)
                        .cursor_text()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(|shell, _, _, cx| {
                                shell.focus_cas_field(CasModalFocusField::Reason, cx);
                            }),
                        )
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_primary)
                        .child(if ready.reason.is_empty() {
                            "Type reason before pressing Cmd+Enter...".to_string()
                        } else {
                            ready.reason.clone()
                        }),
                );
            }

            if let Some(banner) = &ready.outcome_unknown_banner {
                card = card.child(
                    div()
                        .p(px(8.0))
                        .rounded(px(palette.radius_px))
                        .border_1()
                        .border_color(palette.status_danger)
                        .bg(palette.status_danger_bg)
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.status_danger)
                        .child(banner.clone()),
                );
            } else if let Some(err) = &ready.error_banner {
                card = card.child(
                    div()
                        .p(px(8.0))
                        .rounded(px(palette.radius_px))
                        .border_1()
                        .border_color(palette.status_warn)
                        .bg(palette.status_warn_bg)
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.status_warn)
                        .child(err.clone()),
                );
            }

            let can_confirm = ready.can_confirm();
            let confirm_label = if ready.submitting {
                "Confirming...".to_string()
            } else if ready.outcome_unknown_banner.is_some() {
                "Refresh State Required".to_string()
            } else {
                "Confirm Action (Cmd+Enter)".to_string()
            };

            card = card.child(
                div()
                    .flex()
                    .items_center()
                    .justify_end()
                    .gap(px(8.0))
                    .pt(px(4.0))
                    .child(
                        div()
                            .id("cas-cancel-btn")
                            .px(px(10.0))
                            .py(px(5.0))
                            .rounded(px(palette.radius_px))
                            .border_1()
                            .border_color(palette.border_subtle)
                            .bg(palette.bg_card)
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_secondary)
                            .cursor_pointer()
                            .on_mouse_down(
                                MouseButton::Left,
                                cx.listener(|shell, _, _, cx| shell.close_cas_modal(cx)),
                            )
                            .child("Cancel (Esc)"),
                    )
                    .child(
                        div()
                            .id("cas-confirm-btn")
                            .px(px(12.0))
                            .py(px(5.0))
                            .rounded(px(palette.radius_px))
                            .bg(if can_confirm {
                                palette.accent
                            } else {
                                palette.bg_card
                            })
                            .text_size(px(state.design.typography.xs))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(if can_confirm {
                                palette.accent_fg
                            } else {
                                palette.ink_muted
                            })
                            .cursor_pointer()
                            .on_mouse_down(
                                MouseButton::Left,
                                cx.listener(|shell, _, _, cx| shell.confirm_cas_modal(cx)),
                            )
                            .child(confirm_label),
                    ),
            );
            card
        }
    };

    Some(
        div()
            .id("cas-modal-backdrop")
            .absolute()
            .inset_0()
            .flex()
            .items_center()
            .justify_center()
            .on_mouse_down(
                MouseButton::Left,
                cx.listener(|shell, _, _, cx| shell.close_cas_modal(cx)),
            )
            .child(card)
            .into_any_element(),
    )
}
