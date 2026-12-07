//! Right Pane Review & Evidence Cockpit, Syntax-Tinted Git Diff Viewer, and PRD Decisions.

use crate::state::{ActiveLens, AppState, LeaseHealth, current_unix_secs, format_lease_ttl, format_relative_age};
use crate::theme::ThemePalette;
use crate::{WorkbenchShell, legal_task_actions};
use anvil_client::{
    MergeCheckResponseV2, PrdActionKind, TaskActionKind, TaskInspectionResponseV2,
};
use gpui::{
    AnyElement, Context, FontWeight, IntoElement, MouseButton, ParentElement, Styled, div,
    prelude::*, px,
};
use serde_json::{Map, Value};
use std::collections::HashSet;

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

    // 0. Claim Lease Telemetry, Renew/Release & Merge-Check
    if let Some(claim_card) = render_claim_telemetry_section(insp, state, palette, cx) {
        stack = stack.child(claim_card);
    }
    if let Some(mc) = &state.merge_check
        && mc.repository_id == insp.repository_id
        && mc.prd_id == insp.prd_id
        && mc.task_id == insp.task_id
    {
        stack = stack.child(render_merge_check_card(mc, state, palette));
    }

    // 1. Adversarial Review Gate
    stack = stack.child(render_reviews_section(insp, state, palette));

    // 2. Evidence & Command Proofs
    stack = stack.child(render_evidence_section(insp, state, palette));

    // 3. Syntax-tinted Unified Git Diff
    stack = stack.child(render_git_diff_section(insp, state, palette));

    stack.into_any_element()
}

pub fn version_activity_rows(insp: &TaskInspectionResponseV2) -> Vec<String> {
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
    if let Some(counts) = insp
        .attempt_view
        .get("history")
        .and_then(|h| h.get("counts"))
        .and_then(Value::as_object)
    {
        let claims = counts.get("claims").and_then(Value::as_u64).unwrap_or(0);
        let evidence = counts.get("evidence").and_then(Value::as_u64).unwrap_or(0);
        let reviews = counts.get("reviews").and_then(Value::as_u64).unwrap_or(0);
        rows.push(format!(
            "History Totals: {claims} claims · {evidence} evidence · {reviews} reviews"
        ));
    } else if let Some(attempts) = insp.attempt_view.get("attempts").and_then(Value::as_array) {
        rows.push(format!("Recorded Attempts: {}", attempts.len()));
    }
    if let Some(tel) = &insp.claim_telemetry {
        let now = current_unix_secs();
        let ttl = format_lease_ttl(&tel.lease_expires_at, now);
        let hb = format_relative_age(&tel.last_heartbeat_at, now);
        rows.push(format!(
            "Active Lease: {} ({}) · {} · {}x renewed · hb {}",
            tel.claim_id, tel.claimed_by, ttl.label, tel.renewal_count, hb
        ));
        if let Some(phase) = &tel.latest_progress_phase {
            rows.push(format!("Latest Progress Phase: {phase}"));
        }
    } else if let Some(claim) = insp
        .attempt_view
        .get("current")
        .and_then(|c| c.get("claim"))
        .and_then(Value::as_object)
        && let Some(claim_id) = claim.get("id").and_then(Value::as_str)
    {
        let actor = claim
            .get("claimed_by")
            .and_then(Value::as_str)
            .unwrap_or("operator");
        rows.push(format!("Current Claim: {claim_id} ({actor})"));
    }
    if let Some(acceptance) = insp.attempt_view.get("acceptance").and_then(Value::as_object) {
        let task_status = acceptance
            .get("task_status")
            .and_then(Value::as_str)
            .unwrap_or("unknown");
        let accepted = acceptance
            .get("accepted")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        rows.push(format!("Acceptance: {task_status} (accepted={accepted})"));
    }
    if let Some(events) = insp.attempt_view.get("events").and_then(Value::as_array) {
        rows.push(format!("Timeline Events: {}", events.len()));
    }
    rows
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

    info_card("Versions & Activity", version_activity_rows(insp), state, palette)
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

    let repo_id = state.selected_repo_id.as_deref().unwrap_or("");
    for (idx, dec) in prd.decisions.iter().enumerate() {
        let dec_id = dec.id.clone();
        let draft_val = state
            .decision_input(repo_id, &prd.prd_id, &dec.id)
            .to_string();
        let has_resolution = !draft_val.trim().is_empty();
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
                                .bg(if has_resolution {
                                    palette.accent
                                } else {
                                    palette.bg_elevated
                                })
                                .text_size(px(state.design.typography.xs))
                                .text_color(if has_resolution {
                                    palette.accent_fg
                                } else {
                                    palette.ink_muted
                                })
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

/// Extract active current-attempt adversarial reviews excluding invalidation records.
pub fn active_task_reviews(insp: &TaskInspectionResponseV2) -> Vec<&Map<String, Value>> {
    let current_reviews: Vec<&Map<String, Value>> = insp
        .attempt_view
        .get("current")
        .and_then(|c| c.get("reviews"))
        .and_then(Value::as_array)
        .map(|arr| arr.iter().filter_map(Value::as_object).collect())
        .unwrap_or_else(|| insp.reviews.iter().collect());

    let mut invalidated_ids = HashSet::<&str>::new();
    for row in &current_reviews {
        if row.get("kind").and_then(Value::as_str) == Some("acceptance_invalidation") {
            if let Some(ev_id) = row
                .get("invalidation")
                .and_then(|inv| inv.get("accepted_event_id"))
                .and_then(Value::as_str)
                .or_else(|| row.get("accepted_event_id").and_then(Value::as_str))
            {
                invalidated_ids.insert(ev_id);
            }
            if let Some(list) = row.get("invalidated_event_ids").and_then(Value::as_array) {
                for id in list.iter().filter_map(Value::as_str) {
                    invalidated_ids.insert(id);
                }
            }
        }
    }

    current_reviews
        .into_iter()
        .filter(|row| {
            if row.get("kind").and_then(Value::as_str) == Some("acceptance_invalidation") {
                return false;
            }
            if row.get("invalidated").and_then(Value::as_bool) == Some(true) {
                return false;
            }
            if let Some(ev_id) = row.get("event_id").and_then(Value::as_str)
                && invalidated_ids.contains(ev_id)
            {
                return false;
            }
            true
        })
        .collect()
}

pub fn is_passing_verdict(verdict: &str) -> bool {
    matches!(
        verdict.to_ascii_lowercase().as_str(),
        "pass" | "accepted" | "approved" | "approve"
    )
}

pub fn count_passing_reviews(insp: &TaskInspectionResponseV2) -> (usize, usize) {
    let reviews = active_task_reviews(insp);
    let pass_count = reviews
        .iter()
        .filter(|rev| {
            let v = rev
                .get("decision")
                .or_else(|| rev.get("verdict"))
                .or_else(|| rev.get("outcome"))
                .and_then(Value::as_str)
                .unwrap_or("");
            is_passing_verdict(v)
        })
        .count();
    (pass_count, reviews.len())
}

pub fn format_reviews_summary(insp: &TaskInspectionResponseV2) -> String {
    let (pass_count, total) = count_passing_reviews(insp);
    format!("{pass_count}/3 PASS ({total} recorded)")
}

fn render_claim_telemetry_section(
    insp: &TaskInspectionResponseV2,
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> Option<AnyElement> {
    let tel = insp.claim_telemetry.as_ref()?;
    let now = current_unix_secs();
    let ttl = format_lease_ttl(&tel.lease_expires_at, now);
    let hb_age = format_relative_age(&tel.last_heartbeat_at, now);
    let renewed_age = tel
        .last_renewed_at
        .as_deref()
        .map(|ts| format_relative_age(ts, now));
    let workflow_enabled = state
        .catalog
        .as_ref()
        .is_some_and(|c| c.workflow.enabled);
    let can_release = workflow_enabled
        && legal_task_actions(state)
            .iter()
            .any(|(_, kind, _)| *kind == TaskActionKind::Release);

    let (ttl_fg, ttl_bg) = match ttl.health {
        LeaseHealth::Healthy => (palette.status_pass, palette.status_pass_bg),
        LeaseHealth::ExpiringSoon => (palette.status_warn, palette.status_warn_bg),
        LeaseHealth::Expired => (palette.status_danger, palette.status_danger_bg),
    };

    let mut badges = div()
        .flex()
        .flex_wrap()
        .items_center()
        .gap(px(6.0))
        .child(
            div()
                .px(px(6.0))
                .py(px(2.0))
                .rounded(px(999.0))
                .bg(palette.status_active_bg)
                .text_size(px(state.design.typography.xs))
                .font_weight(FontWeight::SEMIBOLD)
                .text_color(palette.status_active)
                .child(tel.claimed_by.clone()),
        )
        .child(
            div()
                .px(px(6.0))
                .py(px(2.0))
                .rounded(px(999.0))
                .bg(ttl_bg)
                .text_size(px(state.design.typography.xs))
                .font_weight(FontWeight::SEMIBOLD)
                .text_color(ttl_fg)
                .child(ttl.label),
        )
        .child(
            div()
                .px(px(6.0))
                .py(px(2.0))
                .rounded(px(999.0))
                .bg(palette.bg_elevated)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_secondary)
                .child(format!("{}x renewed", tel.renewal_count)),
        );

    if let Some(phase) = tel
        .latest_progress_phase
        .as_deref()
        .filter(|p| !p.trim().is_empty())
    {
        badges = badges.child(
            div()
                .px(px(6.0))
                .py(px(2.0))
                .rounded(px(999.0))
                .bg(palette.accent_soft)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.accent)
                .child(phase.to_string()),
        );
    }

    let mut action_row = div().flex().flex_wrap().items_center().gap(px(6.0));
    if workflow_enabled {
        action_row = action_row.child(
            div()
                .id("cockpit-renew-btn")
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
                    cx.listener(|shell, _, _, cx| shell.open_claim_renew_preview(cx)),
                )
                .child("Renew Lease"),
        );
    }
    if can_release {
        action_row = action_row.child(
            div()
                .id("cockpit-release-btn")
                .px(px(8.0))
                .py(px(3.0))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.border_strong)
                .bg(palette.bg_elevated)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_primary)
                .cursor_pointer()
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(|shell, _, _, cx| {
                        shell.open_task_action_preview(TaskActionKind::Release, cx);
                    }),
                )
                .child("Release"),
        );
    }
    action_row = action_row
        .child(
            div()
                .id("cockpit-merge-check-btn")
                .px(px(8.0))
                .py(px(3.0))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.border_subtle)
                .bg(palette.bg_elevated)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_primary)
                .cursor_pointer()
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(|shell, _, _, cx| shell.load_merge_check(cx)),
                )
                .child("Merge Check"),
        )
        .child(
            div()
                .id("cockpit-claims-lens-btn")
                .px(px(8.0))
                .py(px(3.0))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.border_subtle)
                .bg(palette.bg_elevated)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_secondary)
                .cursor_pointer()
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(|shell, _, _, cx| shell.switch_lens(ActiveLens::Claims, cx)),
                )
                .child("Claims & Conflicts"),
        );

    let mut details = format!("Claim {} · heartbeat {}", tel.claim_id, hb_age);
    if let Some(r_age) = renewed_age {
        details.push_str(&format!(" · renewed {r_age}"));
    }
    if let Some(sess) = tel.session_id.as_deref().filter(|s| !s.trim().is_empty()) {
        details.push_str(&format!(" · session {sess}"));
    }

    Some(
        div()
            .id("cockpit-claim-telemetry-card")
            .p(px(state.design.spacing.sm))
            .rounded(px(palette.radius_px))
            .border_1()
            .border_color(if ttl.health == LeaseHealth::Healthy {
                palette.border_subtle
            } else {
                ttl_fg
            })
            .bg(palette.bg_card)
            .flex()
            .flex_col()
            .gap(px(6.0))
            .child(
                div()
                    .flex()
                    .flex_wrap()
                    .items_center()
                    .justify_between()
                    .gap(px(6.0))
                    .child(
                        div()
                            .text_size(px(state.design.typography.sm))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(palette.ink_primary)
                            .child("Active Claim Lease"),
                    )
                    .child(action_row),
            )
            .child(badges)
            .child(
                div()
                    .text_size(px(state.design.typography.xs))
                    .text_color(palette.ink_muted)
                    .child(details),
            )
            .into_any_element(),
    )
}

pub fn render_merge_check_card(
    mc: &MergeCheckResponseV2,
    state: &AppState,
    palette: &ThemePalette,
) -> AnyElement {
    let (status_label, status_fg, status_bg) = if !mc.available {
        ("Unavailable", palette.status_warn, palette.status_warn_bg)
    } else if mc.ok {
        ("Clean Merge", palette.status_pass, palette.status_pass_bg)
    } else {
        ("Conflicts / Behind", palette.status_danger, palette.status_danger_bg)
    };

    let mut card = div()
        .id("merge-check-card")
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
                .flex()
                .items_center()
                .justify_between()
                .gap(px(6.0))
                .child(
                    div()
                        .text_size(px(state.design.typography.sm))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.ink_primary)
                        .child(format!("Merge Check · {}", mc.stored_task_id)),
                )
                .child(
                    div()
                        .px(px(6.0))
                        .py(px(2.0))
                        .rounded(px(999.0))
                        .bg(status_bg)
                        .text_size(px(state.design.typography.xs))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(status_fg)
                        .child(status_label),
                ),
        )
        .child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_secondary)
                .child(format!(
                    "branch={} · base={} · behind={} · conflicts={}",
                    mc.branch.as_deref().unwrap_or("none"),
                    mc.base_ref.as_deref().unwrap_or("main"),
                    mc.behind_count
                        .map(|b| b.to_string())
                        .unwrap_or_else(|| "?".to_string()),
                    mc.has_conflicts
                        .map(|c| c.to_string())
                        .unwrap_or_else(|| "?".to_string()),
                )),
        );

    if let Some(reason) = mc.reason.as_deref().or(mc.base_reason.as_deref()) {
        card = card.child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_muted)
                .child(reason.to_string()),
        );
    }

    for sib in &mc.siblings.conflicts {
        let holders: Vec<String> = sib
            .tasks
            .iter()
            .map(|h| format!("{} ({})", h.task_id, h.claimed_by))
            .collect();
        card = card.child(
            div()
                .px(px(6.0))
                .py(px(4.0))
                .rounded(px(palette.radius_px))
                .bg(palette.status_danger_bg)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.status_danger)
                .child(format!(
                    "Sibling conflict {} [{}]: {}",
                    sib.branch,
                    holders.join(", "),
                    sib.files.join(", ")
                )),
        );
    }

    for surf in &mc.siblings.shared_surfaces {
        let surfaces: Vec<String> = surf.surfaces.iter().map(|s| s.surface.clone()).collect();
        card = card.child(
            div()
                .px(px(6.0))
                .py(px(4.0))
                .rounded(px(palette.radius_px))
                .bg(palette.status_warn_bg)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.status_warn)
                .child(format!(
                    "Shared surface {}: {}",
                    surf.branch,
                    surfaces.join(", ")
                )),
        );
    }

    card.into_any_element()
}

fn render_reviews_section(
    insp: &TaskInspectionResponseV2,
    state: &AppState,
    palette: &ThemePalette,
) -> AnyElement {
    let reviews = active_task_reviews(insp);
    let (pass_count, _) = count_passing_reviews(insp);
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
                        .text_color(if pass_count >= 3 {
                            palette.status_pass
                        } else {
                            palette.status_warn
                        })
                        .child(format_reviews_summary(insp)),
                ),
        );

    if reviews.is_empty() {
        card = card.child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_muted)
                .child("No adversarial reviews recorded yet."),
        );
    } else {
        for rev in reviews {
            let reviewer = rev
                .get("reviewed_by")
                .or_else(|| rev.get("reviewer"))
                .or_else(|| rev.get("actor"))
                .and_then(Value::as_str)
                .unwrap_or("reviewer");
            let verdict = rev
                .get("decision")
                .or_else(|| rev.get("verdict"))
                .or_else(|| rev.get("outcome"))
                .and_then(Value::as_str)
                .unwrap_or("recorded");
            let angle = rev
                .get("angle")
                .or_else(|| rev.get("notes"))
                .or_else(|| rev.get("reason"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let is_pass = is_passing_verdict(verdict);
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

fn short_sha(ref_str: &str) -> &str {
    if ref_str.len() >= 12 && ref_str.bytes().all(|b| b.is_ascii_hexdigit()) {
        &ref_str[..8]
    } else {
        ref_str
    }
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
                .gap(px(8.0))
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
                                short_sha(diff.base_ref.as_deref().unwrap_or("base")),
                                short_sha(diff.head_ref.as_deref().unwrap_or("HEAD")),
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
    let client_truncated = parsed_lines.len() > 240;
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
    } else if client_truncated {
        patch_box = patch_box.child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_muted)
                .child("Preview capped at first 240 diff lines in desktop cockpit."),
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
