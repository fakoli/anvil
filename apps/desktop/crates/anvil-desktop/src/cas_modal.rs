//! CAS Preview -> Confirm modal state machine and GPUI overlay (`Cmd+Enter` / `Escape`).

use crate::state::AppState;
use crate::theme::ThemePalette;
use crate::WorkbenchShell;
use anvil_client::{
    CloseResolution, ExecutionPreviewOperation, PrdActionKind, PreviewResolutionV2,
    TaskActionKind,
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
    },
    ExecutionMetadata {
        repository_id: String,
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
    pub submitting: bool,
    pub outcome_unknown_banner: Option<String>,
    pub error_banner: Option<String>,
}

impl CasReadyModal {
    pub fn can_confirm(&self) -> bool {
        if self.submitting || self.outcome_unknown_banner.is_some() {
            return false;
        }
        if self.requires_reason && self.reason.trim().is_empty() {
            return false;
        }
        if !self.resolutions.is_empty() && self.selected_resolution.is_none() {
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
        if self.requires_reason && self.reason.trim().is_empty() {
            return Some("A reason is required for this workflow action.");
        }
        None
    }

    pub fn select_resolution_id(&mut self, id: &str) {
        self.selected_resolution = parse_close_resolution(id);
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
                                .child("CAS Preview -> Confirm"),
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

            if ready.requires_reason {
                card = card.child(
                    div()
                        .id("cas-reason-box")
                        .p(px(8.0))
                        .rounded(px(palette.radius_px))
                        .border_1()
                        .border_color(palette.border_strong)
                        .bg(palette.bg_input)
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
