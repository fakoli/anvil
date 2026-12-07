//! Docked preview-first Agentic Strip: draft-only spec proposals + Preview -> Confirm execution.

use crate::editor::TaskDraft;
use crate::state::AppState;
use crate::theme::ThemePalette;
use crate::WorkbenchShell;
use anvil_client::ExecutionPreviewOperation;
use gpui::{
    AnyElement, Context, FontWeight, IntoElement, MouseButton, ParentElement, Styled, div,
    prelude::*, px,
};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DraftProposal {
    pub task_id: String,
    pub summary: String,
    pub proposed_description: String,
    pub proposed_criteria: Vec<String>,
    pub applied: bool,
}

impl DraftProposal {
    /// Generate a previewable local spec/criteria refinement proposal from a `TaskDraft`.
    pub fn build_for_draft(draft: &TaskDraft) -> Self {
        let mut criteria = draft.acceptance_criteria.clone();
        let verifier_hint = format!(
            "Verify `{}` cleanly after all edits.",
            draft.title.trim()
        );
        if !criteria.iter().any(|c| c == &verifier_hint) {
            criteria.push(verifier_hint);
        }

        let proposed_description = if draft.description.trim().is_empty() {
            format!(
                "Implement {} with full offline and regression verification.",
                draft.title
            )
        } else if draft.description.contains("Scope & Constraints:") {
            draft.description.clone()
        } else {
            format!(
                "{}\n\nScope & Constraints: Preserve CAS invariants and verify exit 0.",
                draft.description.trim_end()
            )
        };

        Self {
            task_id: draft.task_id.clone(),
            summary: format!(
                "Draft refinement for {} ({} acceptance criteria items)",
                draft.task_id,
                criteria.len()
            ),
            proposed_description,
            proposed_criteria: criteria,
            applied: false,
        }
    }

    /// Apply this proposal ONLY to the local unsaved `TaskDraft` (never writes canonical state).
    pub fn apply_to_draft(&mut self, draft: &mut TaskDraft) {
        draft.description = self.proposed_description.clone();
        draft.acceptance_criteria = self.proposed_criteria.clone();
        draft.dirty = true;
        self.applied = true;
    }
}

pub fn render_agentic_strip(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let mut strip = div()
        .id("agentic-strip")
        .flex_shrink_0()
        .border_t_1()
        .border_color(palette.border_subtle)
        .bg(palette.bg_rail)
        .p(px(state.design.spacing.sm))
        .flex()
        .flex_col()
        .gap(px(6.0));

    let exec_status_text = state
        .active_execution_status
        .as_ref()
        .map(|s| format!("Execution: {:?} · {:?}", s.operation, s.state))
        .unwrap_or_else(|| "Agentic Strip · Preview-First (never mutates without Confirm)".to_string());

    let controls = div()
        .flex()
        .flex_wrap()
        .items_center()
        .justify_between()
        .gap(px(6.0))
        .child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_secondary)
                .child(exec_status_text),
        )
        .child(
            div()
                .flex()
                .items_center()
                .gap(px(6.0))
                .child(
                    div()
                        .id("agentic-propose-btn")
                        .px(px(8.0))
                        .py(px(3.0))
                        .rounded(px(palette.radius_px))
                        .border_1()
                        .border_color(palette.border_strong)
                        .bg(palette.bg_card)
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_primary)
                        .cursor_pointer()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(|shell, _, _, cx| shell.propose_draft_refinement(cx)),
                        )
                        .child("Propose Draft"),
                )
                .child(
                    div()
                        .id("agentic-run-preview-btn")
                        .px(px(8.0))
                        .py(px(3.0))
                        .rounded(px(palette.radius_px))
                        .bg(palette.accent)
                        .text_size(px(state.design.typography.xs))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.accent_fg)
                        .cursor_pointer()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(|shell, _, _, cx| {
                                shell.open_execution_preview(ExecutionPreviewOperation::Run, cx);
                            }),
                        )
                        .child("Preview Run"),
                )
                .child(
                    div()
                        .id("agentic-continue-preview-btn")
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
                            cx.listener(|shell, _, _, cx| {
                                shell.open_execution_preview(ExecutionPreviewOperation::Continue, cx);
                            }),
                        )
                        .child("Preview Continue"),
                )
                .child(
                    div()
                        .id("agentic-meta-preview-btn")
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
                            cx.listener(|shell, _, _, cx| shell.open_execution_metadata_preview(cx)),
                        )
                        .child("Metadata"),
                ),
        );

    strip = strip.child(controls);

    if let Some(proposal) = &state.draft_proposal {
        strip = strip.child(
            div()
                .p(px(8.0))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.accent)
                .bg(palette.accent_soft)
                .flex()
                .items_center()
                .justify_between()
                .gap(px(8.0))
                .child(
                    div()
                        .flex()
                        .flex_col()
                        .gap(px(2.0))
                        .child(
                            div()
                                .text_size(px(state.design.typography.xs))
                                .font_weight(FontWeight::SEMIBOLD)
                                .text_color(palette.ink_primary)
                                .child(proposal.summary.clone()),
                        )
                        .child(
                            div()
                                .text_size(px(state.design.typography.xs))
                                .text_color(palette.ink_secondary)
                                .child(if proposal.applied {
                                    "Applied to local draft. Press Cmd+S to save version.".to_string()
                                } else {
                                    "Preview ready — applies only into local draft buffer.".to_string()
                                }),
                        ),
                )
                .child(
                    div()
                        .flex()
                        .items_center()
                        .gap(px(6.0))
                        .child({
                            let btn = div()
                                .id("agentic-apply-proposal-btn")
                                .px(px(8.0))
                                .py(px(3.0))
                                .rounded(px(palette.radius_px))
                                .bg(if proposal.applied {
                                    palette.bg_card
                                } else {
                                    palette.accent
                                })
                                .text_size(px(state.design.typography.xs))
                                .text_color(if proposal.applied {
                                    palette.ink_muted
                                } else {
                                    palette.accent_fg
                                })
                                .child(if proposal.applied {
                                    "Applied"
                                } else {
                                    "Apply to Draft"
                                });
                            if !proposal.applied {
                                btn.cursor_pointer().on_mouse_down(
                                    MouseButton::Left,
                                    cx.listener(|shell, _, _, cx| shell.apply_draft_proposal(cx)),
                                )
                            } else {
                                btn
                            }
                        })
                        .child(
                            div()
                                .id("agentic-dismiss-proposal-btn")
                                .px(px(6.0))
                                .py(px(3.0))
                                .rounded(px(palette.radius_px))
                                .border_1()
                                .border_color(palette.border_subtle)
                                .bg(palette.bg_card)
                                .text_size(px(state.design.typography.xs))
                                .text_color(palette.ink_muted)
                                .cursor_pointer()
                                .on_mouse_down(
                                    MouseButton::Left,
                                    cx.listener(|shell, _, _, cx| shell.dismiss_draft_proposal(cx)),
                                )
                                .child("Dismiss"),
                        ),
                ),
        );
    }

    strip.into_any_element()
}
