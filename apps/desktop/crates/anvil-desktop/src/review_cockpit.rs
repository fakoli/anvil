//! Right Pane Review & Evidence Cockpit, Syntax-Tinted Git Diff Viewer, and PRD Decisions.

use crate::state::AppState;
use crate::theme::ThemePalette;
use crate::WorkbenchShell;
use anvil_client::{PrdActionKind, TaskInspectionResponseV2};
use gpui::{
    AnyElement, Context, FontWeight, IntoElement, MouseButton, ParentElement, Styled, div,
    prelude::*, px,
};
use serde_json::Value;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DiffLineKind {
    FileHeader,
    HunkHeader,
    Added,
    Removed,
    Context,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DiffLine {
    pub kind: DiffLineKind,
    pub text: String,
}

pub fn parse_unified_diff(patch: &str) -> Vec<DiffLine> {
    patch
        .lines()
        .map(|raw| {
            let kind = if raw.starts_with("diff --git")
                || raw.starts_with("index ")
                || raw.starts_with("--- ")
                || raw.starts_with("+++ ")
            {
                DiffLineKind::FileHeader
            } else if raw.starts_with("@@") {
                DiffLineKind::HunkHeader
            } else if raw.starts_with('+') {
                DiffLineKind::Added
            } else if raw.starts_with('-') {
                DiffLineKind::Removed
            } else {
                DiffLineKind::Context
            };
            DiffLine {
                kind,
                text: raw.to_string(),
            }
        })
        .collect()
}

pub fn render_review_cockpit(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    if state.editing_prd {
        return render_prd_decisions(state, palette, cx);
    }

    let Some(insp) = &state.active_inspection else {
        return render_empty_panel("No task inspection loaded yet.", palette);
    };

    let mut stack = div().flex().flex_col().gap(px(state.design.spacing.md));

    // 1. Adversarial Review Gate
    stack = stack.child(render_reviews_section(insp, state, palette));

    // 2. Evidence & Command Proofs
    stack = stack.child(render_evidence_section(insp, state, palette));

    // 3. Syntax-tinted Unified Git Diff
    stack = stack.child(render_git_diff_section(insp, state, palette));

    stack.into_any_element()
}

pub fn render_versions_activity(state: &AppState, palette: &ThemePalette) -> AnyElement {
    if state.editing_prd {
        let Some(prd) = &state.active_prd else {
            return render_empty_panel("No PRD metadata loaded.", palette);
        };
        return div()
            .flex()
            .flex_col()
            .gap(px(state.design.spacing.sm))
            .child(info_card(
                "PRD Revision History",
                vec![
                    format!("PRD: {} ({})", prd.title, prd.prd_id),
                    format!("Status: {} · Revision: v{}", prd.status, prd.revision),
                    format!(
                        "Source Digest: {}",
                        prd.source_digest.as_deref().unwrap_or("none")
                    ),
                    format!(
                        "Content Digest: {}",
                        prd.content_digest.as_deref().unwrap_or("none")
                    ),
                ],
                state,
                palette,
            ))
            .into_any_element();
    }

    let Some(insp) = &state.active_inspection else {
        return render_empty_panel("Select a task to view versions and activity.", palette);
    };

    let mut rows = vec![
        format!("Task: {} (stored {})", insp.task_id, insp.stored_task_id),
        format!("Current Revision: v{}", insp.revision),
        format!(
            "Editable: {} ({})",
            insp.editable,
            insp.editability_reason
                .as_deref()
                .unwrap_or("writable")
        ),
    ];

    if let Some(updated_at) = insp.task.get("updated_at").and_then(Value::as_str) {
        rows.push(format!("Updated: {updated_at}"));
    }
    if let Some(status) = insp.task.get("status").and_then(Value::as_str) {
        rows.push(format!("Canonical Status: {status}"));
    }
    if let Some(attempts) = insp.attempt_view.get("attempts").and_then(Value::as_array) {
        rows.push(format!("Recorded Attempts: {}", attempts.len()));
    }

    info_card("Versions & Activity", rows, state, palette)
}

pub fn render_prd_decisions(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let Some(prd) = &state.active_prd else {
        return render_empty_panel("Loading PRD decisions...", palette);
    };

    let mut root = div().flex().flex_col().gap(px(state.design.spacing.sm)).child(
        div()
            .flex()
            .items_center()
            .justify_between()
            .child(
                div()
                    .text_size(px(state.design.typography.sm))
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(palette.ink_primary)
                    .child(format!(
                        "PRD Workflow & Decisions · {} (v{}, {})",
                        prd.title, prd.revision, prd.status
                    )),
            )
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap(px(6.0))
                    .child(
                        div()
                            .id("prd-action-review-btn")
                            .px(px(8.0))
                            .py(px(4.0))
                            .rounded(px(palette.radius_px))
                            .border_1()
                            .border_color(palette.border_strong)
                            .bg(palette.bg_card)
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_primary)
                            .cursor_pointer()
                            .on_mouse_down(
                                MouseButton::Left,
                                cx.listener(|shell, _, _, cx| {
                                    shell.open_prd_action_preview(PrdActionKind::Review, None, cx);
                                }),
                            )
                            .child("Preview Review"),
                    )
                    .child(
                        div()
                            .id("prd-action-approve-btn")
                            .px(px(8.0))
                            .py(px(4.0))
                            .rounded(px(palette.radius_px))
                            .bg(palette.accent)
                            .text_size(px(state.design.typography.xs))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(palette.accent_fg)
                            .cursor_pointer()
                            .on_mouse_down(
                                MouseButton::Left,
                                cx.listener(|shell, _, _, cx| {
                                    shell.open_prd_action_preview(PrdActionKind::Approve, None, cx);
                                }),
                            )
                            .child("Preview Approve"),
                    ),
            ),
    );

    if prd.decisions.is_empty() {
        return root
            .child(render_empty_panel("No open decisions in this PRD.", palette))
            .into_any_element();
    }

    for (idx, dec) in prd.decisions.iter().enumerate() {
        let dec_id = dec.id.clone();
        let draft_val = state
            .decision_inputs
            .get(&dec.id)
            .cloned()
            .unwrap_or_default();
        let active_dec = state.active_decision_id.as_deref() == Some(dec.id.as_str());

        root = root.child(
            div()
                .p(px(state.design.spacing.sm))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.border_subtle)
                .bg(palette.bg_card)
                .flex()
                .flex_col()
                .gap(px(6.0))
                .child(
                    div()
                        .flex()
                        .items_center()
                        .justify_between()
                        .child(
                            div()
                                .text_size(px(state.design.typography.xs))
                                .font_weight(FontWeight::SEMIBOLD)
                                .text_color(palette.status_warn)
                                .child(format!("{} · {} ({})", dec.id, dec.kind, dec.location)),
                        )
                        .child(
                            div()
                                .id(("resolve-dec-btn", idx))
                                .px(px(8.0))
                                .py(px(3.0))
                                .rounded(px(palette.radius_px))
                                .bg(palette.accent)
                                .text_size(px(state.design.typography.xs))
                                .text_color(palette.accent_fg)
                                .cursor_pointer()
                                .on_mouse_down(
                                    MouseButton::Left,
                                    cx.listener(move |shell, _, _, cx| {
                                        shell.open_prd_action_preview(
                                            PrdActionKind::ResolveDecision,
                                            Some(dec_id.clone()),
                                            cx,
                                        );
                                    }),
                                )
                                .child("Resolve (Preview)"),
                        ),
                )
                .child(
                    div()
                        .text_size(px(state.design.typography.base))
                        .text_color(palette.ink_primary)
                        .child(dec.text.clone()),
                )
                .child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_muted)
                        .child(dec.context_paragraph.clone()),
                )
                .child({
                    let dec_id_focus = dec.id.clone();
                    div()
                        .id(("dec-input", idx))
                        .p(px(6.0))
                        .rounded(px(palette.radius_px))
                        .border_1()
                        .border_color(if active_dec {
                            palette.accent
                        } else {
                            palette.border_subtle
                        })
                        .bg(palette.bg_input)
                        .cursor_text()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(move |shell, _, _, cx| {
                                shell.focus_decision_input(dec_id_focus.clone(), cx);
                            }),
                        )
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_primary)
                        .child(if draft_val.is_empty() {
                            format!(
                                "Click to type resolution ({})...",
                                dec.suggested_resolution_field
                            )
                        } else {
                            draft_val
                        })
                }),
        );
    }

    root.into_any_element()
}

fn render_reviews_section(
    insp: &TaskInspectionResponseV2,
    state: &AppState,
    palette: &ThemePalette,
) -> AnyElement {
    let mut card = div()
        .p(px(state.design.spacing.sm))
        .rounded(px(palette.radius_px))
        .border_1()
        .border_color(palette.border_subtle)
        .bg(palette.bg_card)
        .flex()
        .flex_col()
        .gap(px(6.0))
        .child(
            div()
                .flex()
                .items_center()
                .justify_between()
                .child(
                    div()
                        .text_size(px(state.design.typography.sm))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.ink_primary)
                        .child("Adversarial Review Gate"),
                )
                .child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .text_color(if insp.reviews.len() >= 3 {
                            palette.status_pass
                        } else {
                            palette.status_warn
                        })
                        .child(format!("{}/3 reviews recorded", insp.reviews.len())),
                ),
        );

    if insp.reviews.is_empty() {
        card = card.child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_muted)
                .child("No adversarial reviews recorded yet."),
        );
    } else {
        for rev in &insp.reviews {
            let reviewer = rev
                .get("reviewer")
                .or_else(|| rev.get("actor"))
                .and_then(Value::as_str)
                .unwrap_or("reviewer");
            let verdict = rev
                .get("verdict")
                .or_else(|| rev.get("decision"))
                .and_then(Value::as_str)
                .unwrap_or("recorded");
            let angle = rev
                .get("angle")
                .or_else(|| rev.get("reason"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let is_pass = matches!(
                verdict.to_ascii_lowercase().as_str(),
                "pass" | "accepted" | "approved"
            );
            card = card.child(
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .px(px(8.0))
                    .py(px(4.0))
                    .rounded(px(palette.radius_px))
                    .bg(palette.bg_elevated)
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_primary)
                            .child(if angle.is_empty() {
                                reviewer.to_string()
                            } else {
                                format!("{reviewer} · {angle}")
                            }),
                    )
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(if is_pass {
                                palette.status_pass
                            } else {
                                palette.status_warn
                            })
                            .child(verdict.to_string()),
                    ),
            );
        }
    }

    card.into_any_element()
}

fn render_evidence_section(
    insp: &TaskInspectionResponseV2,
    state: &AppState,
    palette: &ThemePalette,
) -> AnyElement {
    let mut lines = Vec::new();
    if let Some(ev) = &insp.evidence {
        if let Some(id) = ev.get("id").and_then(Value::as_str) {
            lines.push(format!("Evidence ID: {id}"));
        }
        if let Some(sha) = ev.get("commit_sha").and_then(Value::as_str) {
            lines.push(format!("Commit SHA: {sha}"));
        }
        if let Some(cmds) = ev.get("commands_run").and_then(Value::as_array) {
            for cmd in cmds {
                if let Some(s) = cmd.as_str() {
                    lines.push(format!("Proof cmd: {s}"));
                }
            }
        }
        if let Some(files) = ev.get("files_changed").and_then(Value::as_array) {
            lines.push(format!("Files reported: {}", files.len()));
        }
    }
    if lines.is_empty() {
        lines.push("No completion evidence submitted yet.".to_string());
    }
    info_card("Evidence & Command Proofs", lines, state, palette)
}

fn render_git_diff_section(
    insp: &TaskInspectionResponseV2,
    state: &AppState,
    palette: &ThemePalette,
) -> AnyElement {
    let diff = &insp.git_diff;
    let mut card = div()
        .p(px(state.design.spacing.sm))
        .rounded(px(palette.radius_px))
        .border_1()
        .border_color(palette.border_subtle)
        .bg(palette.bg_card)
        .flex()
        .flex_col()
        .gap(px(6.0))
        .child(
            div()
                .flex()
                .items_center()
                .justify_between()
                .child(
                    div()
                        .text_size(px(state.design.typography.sm))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.ink_primary)
                        .child("Git Diff"),
                )
                .child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_muted)
                        .child(if diff.available {
                            format!(
                                "{}..{} ({} files)",
                                diff.base_ref.as_deref().unwrap_or("base"),
                                diff.head_ref.as_deref().unwrap_or("HEAD"),
                                diff.files_changed_count
                            )
                        } else {
                            diff.reason
                                .clone()
                                .unwrap_or_else(|| "unavailable".to_string())
                        }),
                ),
        );

    if !diff.available {
        return card.into_any_element();
    }

    for f in &diff.files {
        card = card.child(
            div()
                .flex()
                .items_center()
                .justify_between()
                .text_size(px(state.design.typography.xs))
                .child(div().text_color(palette.ink_secondary).child(f.path.clone()))
                .child(
                    div()
                        .text_color(palette.ink_muted)
                        .child(format!(
                            "+{} -{}",
                            f.additions.unwrap_or(0),
                            f.deletions.unwrap_or(0)
                        )),
                ),
        );
    }

    let parsed_lines = parse_unified_diff(&diff.patch);
    let mut patch_box = div()
        .flex()
        .flex_col()
        .rounded(px(palette.radius_px))
        .bg(palette.bg_input)
        .border_1()
        .border_color(palette.border_subtle)
        .p(px(6.0));
    for line in parsed_lines.into_iter().take(240) {
        let (bg, fg) = match line.kind {
            DiffLineKind::Added => (palette.diff_add_bg, palette.diff_add_ink),
            DiffLineKind::Removed => (palette.diff_del_bg, palette.diff_del_ink),
            DiffLineKind::HunkHeader => (palette.accent_soft, palette.accent),
            DiffLineKind::FileHeader => (palette.bg_elevated, palette.ink_primary),
            DiffLineKind::Context => (palette.bg_input, palette.ink_secondary),
        };
        patch_box = patch_box.child(
            div()
                .px(px(4.0))
                .py(px(1.0))
                .bg(bg)
                .text_size(px(state.design.typography.xs))
                .text_color(fg)
                .child(line.text),
        );
    }
    if diff.truncated {
        patch_box = patch_box.child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.status_warn)
                .child("Diff output truncated by server limit."),
        );
    }

    card.child(patch_box).into_any_element()
}

fn info_card(
    title: &str,
    rows: Vec<String>,
    state: &AppState,
    palette: &ThemePalette,
) -> AnyElement {
    let mut card = div()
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
                .text_size(px(state.design.typography.sm))
                .font_weight(FontWeight::SEMIBOLD)
                .text_color(palette.ink_primary)
                .child(title.to_string()),
        );
    for r in rows {
        card = card.child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_secondary)
                .child(r),
        );
    }
    card.into_any_element()
}

fn render_empty_panel(msg: &str, palette: &ThemePalette) -> AnyElement {
    div()
        .p(px(16.0))
        .rounded(px(palette.radius_px))
        .border_1()
        .border_color(palette.border_subtle)
        .bg(palette.bg_card)
        .text_size(px(13.0))
        .text_color(palette.ink_muted)
        .child(msg.to_string())
        .into_any_element()
}
