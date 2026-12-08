//! Left Pane: Repo/PRD selector strip, collapsible Agile Stages, Kanban Columns, Graph, and Cmd+K palette.

use crate::review_cockpit::render_merge_check_card;
use crate::state::{
    ActiveLens, AppState, LeaseHealth, LeftViewMode, PaletteAction, TaskSummaryRow,
    current_unix_secs, format_lease_ttl, format_relative_age,
};
use crate::theme::ThemePalette;
use crate::WorkbenchShell;
use anvil_client::{ClaimTelemetryV2, HostLogLevelV2, HostLogSourceV2, HostWriteModeV2};
use gpui::{
    AnyElement, Context, FontWeight, IntoElement, MouseButton, ParentElement, Rgba, Styled, div,
    prelude::*, px,
};

pub fn render_left_pane(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let mut root = div()
        .id("workbench-left-pane")
        .h_full()
        .flex()
        .flex_col()
        .bg(palette.bg_pane)
        .overflow_hidden();

    if state.active_lens == ActiveLens::Workspace {
        root = root.child(render_repo_prd_strip(state, palette, cx));
    } else {
        root = root.child(render_lens_header(state, palette, cx));
    }

    let body = match state.active_lens {
        ActiveLens::Workspace => match state.left_view {
            LeftViewMode::Stages => render_stages_view(state, palette, cx),
            LeftViewMode::Columns => render_columns_view(state, palette, cx),
            LeftViewMode::Graph => render_graph_view(state, palette, cx),
        },
        ActiveLens::Inbox => render_inbox_lens(state, palette, cx),
        ActiveLens::Bundles => render_bundles_lens(state, palette, cx),
        ActiveLens::Claims => render_claims_lens(state, palette, cx),
        ActiveLens::Frontier => render_frontier_lens(state, palette),
        ActiveLens::Host => render_host_lens(state, palette, cx),
    };

    root = root.child(
        div()
            .id("left-pane-scroll-body")
            .flex_1()
            .min_h_0()
            .min_w_0()
            .overflow_scroll()
            .p(px(state.design.spacing.md))
            .child(body),
    );

    root.into_any_element()
}

fn render_repo_prd_strip(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let repo_label = state
        .catalog
        .as_ref()
        .and_then(|c| {
            state
                .selected_repo_id
                .as_ref()
                .and_then(|id| c.repositories.iter().find(|r| &r.id == id))
        })
        .map(|r| r.label.as_str())
        .unwrap_or("No repository");

    let mut prd_pills = div().flex().items_center().gap(px(4.0));
    let prds = state.prds_in_snapshot();
    if prds.is_empty() {
        prd_pills = prd_pills.child(
            div()
                .px(px(8.0))
                .py(px(3.0))
                .rounded(px(palette.radius_px))
                .bg(palette.bg_card)
                .border_1()
                .border_color(palette.border_subtle)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_secondary)
                .child(state.selected_prd_id.clone()),
        );
    } else {
        for (idx, prd) in prds.iter().enumerate() {
            let prd_id = prd.prd_id.clone();
            let active = prd.prd_id == state.selected_prd_id;
            prd_pills = prd_pills.child(
                div()
                    .id(("prd-pill", idx))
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
                        cx.listener(move |shell, _, _, cx| shell.select_prd(prd_id.clone(), cx)),
                    )
                    .child(prd.prd_id.clone()),
            );
        }
    }

    let mut view_pills = div().flex().items_center().gap(px(4.0));
    for (idx, mode) in [
        LeftViewMode::Stages,
        LeftViewMode::Columns,
        LeftViewMode::Graph,
    ]
    .into_iter()
    .enumerate()
    {
        let active = state.left_view == mode && state.active_lens == ActiveLens::Workspace;
        view_pills = view_pills.child(
            div()
                .id(("view-switch", idx))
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
                .font_weight(if active {
                    FontWeight::SEMIBOLD
                } else {
                    FontWeight::NORMAL
                })
                .text_color(if active {
                    palette.ink_primary
                } else {
                    palette.ink_secondary
                })
                .cursor_pointer()
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(move |shell, _, _, cx| shell.switch_view(mode, cx)),
                )
                .child(mode.label()),
        );
    }

    if state.left_view == LeftViewMode::Columns && state.active_lens == ActiveLens::Workspace {
        view_pills = view_pills.child(
            div()
                .id("board-expand-toggle")
                .px(px(8.0))
                .py(px(4.0))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(if state.board_expanded {
                    palette.accent
                } else {
                    palette.border_subtle
                })
                .bg(if state.board_expanded {
                    palette.accent_soft
                } else {
                    palette.bg_card
                })
                .text_size(px(state.design.typography.xs))
                .font_weight(FontWeight::MEDIUM)
                .text_color(palette.ink_primary)
                .cursor_pointer()
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(|shell, _, _, cx| shell.toggle_board_expanded(cx)),
                )
                .child(if state.board_expanded {
                    "Collapse Board"
                } else {
                    "Expand Board"
                }),
        );
    }

    div()
        .flex()
        .flex_col()
        .px(px(state.design.spacing.md))
        .py(px(state.design.spacing.sm))
        .border_b_1()
        .border_color(palette.border_subtle)
        .bg(palette.bg_pane)
        .gap(px(8.0))
        .child(
            div()
                .flex()
                .flex_wrap()
                .items_center()
                .justify_between()
                .gap(px(8.0))
                .child(
                    div()
                        .flex()
                        .flex_wrap()
                        .items_center()
                        .gap(px(8.0))
                        .child(
                            div()
                                .text_size(px(state.design.typography.base))
                                .font_weight(FontWeight::SEMIBOLD)
                                .text_color(palette.ink_primary)
                                .child(repo_label.to_string()),
                        )
                        .child(prd_pills),
                )
                .child(
                    div()
                        .flex()
                        .flex_wrap()
                        .items_center()
                        .gap(px(4.0))
                        .child(
                            div()
                                .id("create-prd-btn")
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
                                    cx.listener(|shell, _, _, cx| shell.open_prd_create_modal(cx)),
                                )
                                .child("+ PRD"),
                        )
                        .child(
                            div()
                                .id("plan-prd-btn")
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
                                    cx.listener(|shell, _, _, cx| shell.request_plan_preview(cx)),
                                )
                                .child("Plan"),
                        )
                        .child(
                            div()
                                .id("score-tasks-btn")
                                .px(px(8.0))
                                .py(px(3.0))
                                .rounded(px(palette.radius_px))
                                .border_1()
                                .border_color(if state.score_modal.is_open {
                                    palette.accent
                                } else {
                                    palette.border_subtle
                                })
                                .bg(if state.score_modal.is_open {
                                    palette.accent_soft
                                } else {
                                    palette.bg_card
                                })
                                .text_size(px(state.design.typography.xs))
                                .text_color(palette.ink_primary)
                                .cursor_pointer()
                                .on_mouse_down(
                                    MouseButton::Left,
                                    cx.listener(|shell, _, _, cx| shell.open_score_modal(cx)),
                                )
                                .child({
                                    let exp_len = state.latest_expansion_queue().len();
                                    if exp_len > 0 {
                                        format!("Score ({exp_len})")
                                    } else {
                                        "Score".to_string()
                                    }
                                }),
                        )
                        .child(
                            div()
                                .id("review-tasks-btn")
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
                                        shell.request_review_tasks_preview(cx);
                                    }),
                                )
                                .child("Promote Ready"),
                        )
                        .child(
                            div()
                                .id("edit-prd-btn")
                                .px(px(8.0))
                                .py(px(3.0))
                                .rounded(px(palette.radius_px))
                                .border_1()
                                .border_color(if state.editing_prd {
                                    palette.accent
                                } else {
                                    palette.border_subtle
                                })
                                .bg(if state.editing_prd {
                                    palette.accent_soft
                                } else {
                                    palette.bg_card
                                })
                                .text_size(px(state.design.typography.xs))
                                .text_color(palette.ink_primary)
                                .cursor_pointer()
                                .on_mouse_down(
                                    MouseButton::Left,
                                    cx.listener(|shell, _, _, cx| shell.open_prd_editor(cx)),
                                )
                                .child("Edit PRD"),
                        ),
                ),
        )
        .child(view_pills)
        .into_any_element()
}

fn render_lens_header(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let (title, subtitle) = match state.active_lens {
        ActiveLens::Inbox => (
            "Review Inbox",
            "Cross-repository review queue & unresolved PRD decisions",
        ),
        ActiveLens::Bundles => (
            "Execution Bundles",
            "Group related ready tasks into one coordinated agent milestone (anvil bundle create)",
        ),
        ActiveLens::Claims => (
            "Claims & Conflicts",
            "Active claim leases, conflict groups, and sibling branch merge checks",
        ),
        ActiveLens::Frontier => (
            "Event Frontier",
            "Live SSE frontier watch across enrolled repositories",
        ),
        ActiveLens::Host => (
            "Host Config & Logs",
            "Controller identity, write policy, and redacted local activity logs",
        ),
        ActiveLens::Workspace => ("Workspace", ""),
    };

    div()
        .flex()
        .items_center()
        .justify_between()
        .gap(px(8.0))
        .px(px(state.design.spacing.md))
        .py(px(state.design.spacing.sm))
        .border_b_1()
        .border_color(palette.border_subtle)
        .bg(palette.bg_pane)
        .child(
            div()
                .flex()
                .flex_col()
                .gap(px(2.0))
                .child(
                    div()
                        .text_size(px(state.design.typography.base))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.ink_primary)
                        .child(title),
                )
                .child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_muted)
                        .child(subtitle),
                ),
        )
        .child(
            div()
                .id("lens-refresh-btn")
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
                    cx.listener(|shell, _, _, cx| shell.refresh_state(cx)),
                )
                .child("Refresh"),
        )
        .into_any_element()
}

fn render_stages_view(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let groups = state.grouped_stages();
    let total_tasks: usize = groups.iter().map(|g| g.tasks.len()).sum();
    if total_tasks == 0 {
        return render_empty_box("No tasks in the selected PRD yet.", palette);
    }

    let mut container = div().flex().flex_col().gap(px(state.design.spacing.sm));
    for (g_idx, group) in groups.into_iter().enumerate() {
        let stage_key = group.stage.clone();
        let chevron = if group.collapsed { ">" } else { "v" };
        let stage_color = stage_accent_color(&group.stage, palette);

        let mut section = div()
            .flex()
            .flex_col()
            .rounded(px(palette.radius_px))
            .border_1()
            .border_color(palette.border_subtle)
            .bg(palette.bg_card)
            .child(
                div()
                    .id(("stage-header", g_idx))
                    .flex()
                    .items_center()
                    .justify_between()
                    .px(px(state.design.spacing.sm))
                    .py(px(6.0))
                    .cursor_pointer()
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(move |shell, _, _, cx| {
                            shell.toggle_stage(stage_key.clone(), cx)
                        }),
                    )
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap(px(6.0))
                            .child(
                                div()
                                    .text_size(px(state.design.typography.xs))
                                    .text_color(palette.ink_muted)
                                    .child(chevron),
                            )
                            .child(div().w(px(7.0)).h(px(7.0)).rounded(px(999.0)).bg(stage_color))
                            .child(
                                div()
                                    .text_size(px(state.design.typography.sm))
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .text_color(palette.ink_primary)
                                    .child(group.label),
                            ),
                    )
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_muted)
                            .child(format!("{}", group.tasks.len())),
                    ),
            );

        if !group.collapsed && !group.tasks.is_empty() {
            let mut list = div()
                .flex()
                .flex_col()
                .border_t_1()
                .border_color(palette.border_subtle);
            for (t_idx, task) in group.tasks.into_iter().enumerate() {
                list = list.child(render_task_row(
                    task,
                    g_idx * 1000 + t_idx,
                    state,
                    palette,
                    cx,
                ));
            }
            section = section.child(list);
        }
        container = container.child(section);
    }

    container.into_any_element()
}

fn render_columns_view(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let groups = state.grouped_stages();
    let mut board = div()
        .flex()
        .flex_row()
        .items_start()
        .gap(px(state.design.spacing.sm));
    for (g_idx, group) in groups.into_iter().enumerate() {
        let stage_color = stage_accent_color(&group.stage, palette);
        let mut col = div()
            .w(px(220.0))
            .flex_shrink_0()
            .overflow_hidden()
            .flex()
            .flex_col()
            .gap(px(6.0))
            .p(px(state.design.spacing.sm))
            .rounded(px(palette.radius_px))
            .border_1()
            .border_color(palette.border_subtle)
            .bg(palette.bg_card)
            .child(
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap(px(6.0))
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap(px(6.0))
                            .child(div().w(px(7.0)).h(px(7.0)).rounded(px(999.0)).bg(stage_color))
                            .child(
                                div()
                                    .text_size(px(state.design.typography.xs))
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .text_color(palette.ink_primary)
                                    .child(group.label),
                            ),
                    )
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_muted)
                            .child(format!("{}", group.tasks.len())),
                    ),
            );
        if group.tasks.is_empty() {
            col = col.child(
                div()
                    .py(px(6.0))
                    .text_size(px(state.design.typography.xs))
                    .text_color(palette.ink_muted)
                    .child("Empty"),
            );
        } else {
            for (t_idx, task) in group.tasks.into_iter().enumerate() {
                col = col.child(render_board_card(
                    task,
                    50_000_000 + g_idx * 100_000 + t_idx,
                    state,
                    palette,
                    cx,
                ));
            }
        }
        board = board.child(col);
    }
    div()
        .id("board-horizontal-scroll")
        .w_full()
        .overflow_x_scroll()
        .pb(px(8.0))
        .child(board)
        .into_any_element()
}

fn render_board_card(
    task: TaskSummaryRow,
    element_idx: usize,
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let task_id = task.task_id.clone();
    let selected = !state.editing_prd && state.selected_task_id.as_deref() == Some(task_id.as_str());
    let bg = if selected {
        palette.accent_soft
    } else {
        palette.bg_elevated
    };
    let border = if selected {
        palette.accent
    } else {
        palette.border_subtle
    };

    div()
        .id(("board-card", element_idx))
        .w_full()
        .overflow_hidden()
        .flex()
        .flex_col()
        .gap(px(5.0))
        .p(px(state.design.spacing.sm))
        .rounded(px(palette.radius_px))
        .border_1()
        .border_color(border)
        .bg(bg)
        .cursor_pointer()
        .on_mouse_down(
            MouseButton::Left,
            cx.listener(move |shell, _, _, cx| shell.select_task(task_id.clone(), cx)),
        )
        .child(
            div()
                .flex()
                .items_center()
                .justify_between()
                .gap(px(6.0))
                .child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.accent)
                        .child(task.task_id),
                )
                .child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_muted)
                        .child(format!("v{}", task.revision)),
                ),
        )
        .child(
            div()
                .w_full()
                .min_w_0()
                .text_size(px(state.design.typography.sm))
                .text_color(palette.ink_primary)
                .child(task.title),
        )
        .child(
            div()
                .flex()
                .items_center()
                .justify_between()
                .gap(px(6.0))
                .child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .text_color(stage_accent_color(&task.status, palette))
                        .child(task.status),
                )
                .child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_muted)
                        .child(task.priority),
                ),
        )
        .when_some(task.claim_telemetry.as_ref(), |card, tel| {
            card.child(render_claim_badge_strip(tel, state, palette))
        })
        .into_any_element()
}

fn render_graph_view(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let layers = state.dependency_layers();
    if layers.is_empty() {
        return render_empty_box("No dependency graph nodes in active PRD.", palette);
    }

    let mut stack = div().flex().flex_col().gap(px(state.design.spacing.md));
    for layer in layers {
        let mut row = div()
            .flex()
            .flex_col()
            .gap(px(6.0))
            .p(px(state.design.spacing.sm))
            .rounded(px(palette.radius_px))
            .border_1()
            .border_color(palette.border_subtle)
            .bg(palette.bg_card)
            .child(
                div()
                    .text_size(px(state.design.typography.xs))
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(palette.ink_muted)
                    .child(format!("Layer {}", layer.depth)),
            );

        let mut cards = div().flex().flex_wrap().gap(px(6.0));
        for (idx, task) in layer.tasks.into_iter().enumerate() {
            let deps_text = if task.depends_on.is_empty() {
                "root".to_string()
            } else {
                format!("<- {}", task.depends_on.join(", "))
            };
            let task_id = task.task_id.clone();
            let selected = !state.editing_prd && state.selected_task_id.as_deref() == Some(task_id.as_str());
            cards = cards.child(
                div()
                    .id(("graph-node", layer.depth * 1000 + idx))
                    .px(px(10.0))
                    .py(px(6.0))
                    .rounded(px(palette.radius_px))
                    .border_1()
                    .border_color(if selected {
                        palette.accent
                    } else {
                        palette.border_strong
                    })
                    .bg(if selected {
                        palette.accent_soft
                    } else {
                        palette.bg_elevated
                    })
                    .cursor_pointer()
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(move |shell, _, _, cx| shell.select_task(task_id.clone(), cx)),
                    )
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap(px(6.0))
                            .child(
                                div()
                                    .text_size(px(state.design.typography.xs))
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .text_color(palette.accent)
                                    .child(task.task_id),
                            )
                            .child(
                                div()
                                    .text_size(px(state.design.typography.sm))
                                    .text_color(palette.ink_primary)
                                    .child(task.title),
                            ),
                    )
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_muted)
                            .child(format!("{} · {}", task.status, deps_text)),
                    ),
            );
        }
        row = row.child(cards);
        stack = stack.child(row);
    }
    stack.into_any_element()
}

fn render_task_row(
    task: TaskSummaryRow,
    element_idx: usize,
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let task_id = task.task_id.clone();
    let selected = !state.editing_prd && state.selected_task_id.as_deref() == Some(task_id.as_str());
    let bg = if selected {
        palette.accent_soft
    } else {
        palette.bg_card
    };
    let border = if selected {
        palette.accent
    } else {
        palette.border_subtle
    };

    let mut row = div()
        .id(("task-row", element_idx))
        .w_full()
        .overflow_hidden()
        .flex()
        .flex_col()
        .gap(px(4.0))
        .px(px(state.design.spacing.sm))
        .py(px(6.0))
        .rounded(px(palette.radius_px))
        .border_1()
        .border_color(border)
        .bg(bg)
        .cursor_pointer()
        .on_mouse_down(
            MouseButton::Left,
            cx.listener(move |shell, _, _, cx| shell.select_task(task_id.clone(), cx)),
        )
        .child(
            div()
                .w_full()
                .min_w_0()
                .flex()
                .items_center()
                .justify_between()
                .gap(px(8.0))
                .child(
                    div()
                        .flex_1()
                        .min_w_0()
                        .overflow_hidden()
                        .flex()
                        .items_center()
                        .gap(px(8.0))
                        .child(
                            div()
                                .flex_shrink_0()
                                .text_size(px(state.design.typography.xs))
                                .font_weight(FontWeight::SEMIBOLD)
                                .text_color(palette.ink_muted)
                                .child(task.task_id),
                        )
                        .child(
                            div()
                                .flex_1()
                                .min_w_0()
                                .overflow_hidden()
                                .text_size(px(state.design.typography.base))
                                .text_color(palette.ink_primary)
                                .child(task.title),
                        ),
                )
                .child(
                    div()
                        .flex_shrink_0()
                        .flex()
                        .items_center()
                        .gap(px(6.0))
                        .child(
                            div()
                                .text_size(px(state.design.typography.xs))
                                .text_color(palette.ink_muted)
                                .child(format!("v{}", task.revision)),
                        )
                        .child(
                            div()
                                .text_size(px(state.design.typography.xs))
                                .text_color(stage_accent_color(&task.status, palette))
                                .child(task.status),
                        ),
                ),
        );

    if let Some(tel) = &task.claim_telemetry {
        row = row.child(render_claim_badge_strip(tel, state, palette));
    }

    row.into_any_element()
}

fn render_claim_badge_strip(
    tel: &ClaimTelemetryV2,
    state: &AppState,
    palette: &ThemePalette,
) -> AnyElement {
    let now = current_unix_secs();
    let ttl = format_lease_ttl(&tel.lease_expires_at, now);
    let (ttl_fg, ttl_bg) = match ttl.health {
        LeaseHealth::Healthy => (palette.status_pass, palette.status_pass_bg),
        LeaseHealth::ExpiringSoon => (palette.status_warn, palette.status_warn_bg),
        LeaseHealth::Expired => (palette.status_danger, palette.status_danger_bg),
    };

    let mut strip = div()
        .w_full()
        .min_w_0()
        .overflow_hidden()
        .flex()
        .flex_wrap()
        .items_center()
        .gap(px(4.0))
        .child(
            div()
                .px(px(5.0))
                .py(px(1.0))
                .rounded(px(999.0))
                .bg(palette.status_active_bg)
                .text_size(px(state.design.typography.xs))
                .font_weight(FontWeight::SEMIBOLD)
                .text_color(palette.status_active)
                .child(tel.claimed_by.clone()),
        )
        .child(
            div()
                .px(px(5.0))
                .py(px(1.0))
                .rounded(px(999.0))
                .bg(ttl_bg)
                .text_size(px(state.design.typography.xs))
                .text_color(ttl_fg)
                .child(ttl.label),
        );

    if tel.renewal_count > 0 {
        strip = strip.child(
            div()
                .px(px(5.0))
                .py(px(1.0))
                .rounded(px(999.0))
                .bg(palette.bg_elevated)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_secondary)
                .child(format!("{}x renewed", tel.renewal_count)),
        );
    }

    if let Some(phase) = tel
        .latest_progress_phase
        .as_deref()
        .filter(|p| !p.trim().is_empty())
    {
        strip = strip.child(
            div()
                .px(px(5.0))
                .py(px(1.0))
                .rounded(px(999.0))
                .bg(palette.accent_soft)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.accent)
                .child(phase.to_string()),
        );
    }

    strip.into_any_element()
}

fn render_inbox_lens(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let Some(inbox) = &state.inbox else {
        return render_empty_box("Loading Review Inbox...", palette);
    };

    let mut list = div().flex().flex_col().gap(px(state.design.spacing.sm)).child(
        div()
            .text_size(px(state.design.typography.xs))
            .text_color(palette.ink_muted)
            .child(format!(
                "{} pending reviews · {} open decisions · {} repos OK",
                inbox.summary.needs_review_count,
                inbox.summary.decision_count,
                inbox.summary.repositories_ok
            )),
    );

    if inbox.tasks.is_empty() && inbox.decisions.is_empty() && inbox.repository_errors.is_empty() {
        return list
            .child(render_empty_box("Inbox clear across enrolled repositories.", palette))
            .into_any_element();
    }

    for (idx, item) in inbox.tasks.iter().enumerate() {
        let repo_id = item.repository_id.clone();
        let prd_id = item.prd_id.clone();
        let task_id = item.task_id.clone();
        list = list.child(
            div()
                .id(("inbox-task", idx))
                .flex()
                .items_center()
                .justify_between()
                .p(px(state.design.spacing.sm))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.border_subtle)
                .bg(palette.bg_card)
                .cursor_pointer()
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(move |shell, _, _, cx| {
                        shell.open_inbox_task(repo_id.clone(), prd_id.clone(), task_id.clone(), cx);
                    }),
                )
                .child(
                    div()
                        .flex()
                        .flex_col()
                        .gap(px(2.0))
                        .child(
                            div()
                                .text_size(px(state.design.typography.base))
                                .font_weight(FontWeight::SEMIBOLD)
                                .text_color(palette.ink_primary)
                                .child(format!("{} · {}", item.task_id, item.title)),
                        )
                        .child(
                            div()
                                .text_size(px(state.design.typography.xs))
                                .text_color(palette.ink_muted)
                                .child(format!("{} / {} · v{}", item.repository_label, item.prd_id, item.revision)),
                        ),
                )
                .child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.status_review)
                        .child("needs_review"),
                ),
        );
    }

    for (idx, dec) in inbox.decisions.iter().enumerate() {
        let repo_id = dec.repository_id.clone();
        let prd_id = dec.prd_id.clone();
        list = list.child(
            div()
                .id(("inbox-decision", idx))
                .flex()
                .items_center()
                .justify_between()
                .p(px(state.design.spacing.sm))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.border_subtle)
                .bg(palette.bg_card)
                .cursor_pointer()
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(move |shell, _, _, cx| {
                        shell.open_inbox_decision(repo_id.clone(), prd_id.clone(), cx);
                    }),
                )
                .child(
                    div()
                        .flex()
                        .flex_col()
                        .gap(px(2.0))
                        .child(
                            div()
                                .text_size(px(state.design.typography.base))
                                .font_weight(FontWeight::SEMIBOLD)
                                .text_color(palette.ink_primary)
                                .child(format!("{} · {}", dec.decision_id, dec.text)),
                        )
                        .child(
                            div()
                                .text_size(px(state.design.typography.xs))
                                .text_color(palette.ink_muted)
                                .child(format!("{} / {} · {}", dec.repository_label, dec.prd_id, dec.location)),
                        ),
                )
                .child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.status_warn)
                        .child(dec.kind.clone()),
                ),
        );
    }

    for (idx, repo_err) in inbox.repository_errors.iter().enumerate() {
        list = list.child(
            div()
                .id(("inbox-repo-err", idx))
                .p(px(state.design.spacing.sm))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.status_danger)
                .bg(palette.status_danger_bg)
                .child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.status_danger)
                        .child(format!(
                            "{}: {} ({})",
                            repo_err.repository_label, repo_err.message, repo_err.code
                        )),
                ),
        );
    }

    list.into_any_element()
}

fn render_bundles_lens(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let mut stack = div().flex().flex_col().gap(px(state.design.spacing.sm)).child(
        div()
            .flex()
            .items_center()
            .justify_between()
            .child(
                div()
                    .text_size(px(state.design.typography.xs))
                    .text_color(palette.ink_muted)
                    .child(
                        state
                            .bundles
                            .as_ref()
                            .map(|b| format!("{} execution bundle(s)", b.plans.len()))
                            .unwrap_or_else(|| "Loading execution bundles...".to_string()),
                    ),
            )
            .child(
                div()
                    .id("create-bundle-btn")
                    .px(px(8.0))
                    .py(px(4.0))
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
                        cx.listener(|shell, _, _, cx| shell.open_bundle_create_modal(cx)),
                    )
                    .child("+ Create Bundle"),
            ),
    );

    let Some(bundles) = &state.bundles else {
        return stack
            .child(render_empty_box("No bundle snapshot loaded yet.", palette))
            .into_any_element();
    };
    if bundles.plans.is_empty() {
        return stack
            .child(render_empty_box(
                "No execution bundles planned for this repository.",
                palette,
            ))
            .into_any_element();
    }
    for (idx, plan) in bundles.plans.iter().enumerate() {
        let id = plan
            .get("bundle_id")
            .or_else(|| plan.get("id"))
            .and_then(|v| v.as_str())
            .unwrap_or("bundle")
            .to_string();
        let status = plan
            .get("status")
            .and_then(|v| v.as_str())
            .unwrap_or("planned");
        let task_list = plan
            .get("members")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|m| m.get("task_id").and_then(|v| v.as_str()))
                    .collect::<Vec<_>>()
                    .join(", ")
            })
            .filter(|s| !s.is_empty())
            .or_else(|| {
                plan.get("task_ids").and_then(|v| v.as_array()).map(|arr| {
                    arr.iter()
                        .filter_map(|t| t.as_str())
                        .collect::<Vec<_>>()
                        .join(", ")
                })
            })
            .unwrap_or_default();
        let ckpt_id = id.clone();
        stack = stack.child(
            div()
                .id(("bundle-card", idx))
                .p(px(state.design.spacing.sm))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.border_subtle)
                .bg(palette.bg_card)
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
                                .text_size(px(state.design.typography.base))
                                .font_weight(FontWeight::SEMIBOLD)
                                .text_color(palette.ink_primary)
                                .child(id.clone()),
                        )
                        .when(!task_list.is_empty(), |d| {
                            d.child(
                                div()
                                    .text_size(px(state.design.typography.xs))
                                    .text_color(palette.ink_secondary)
                                    .child(format!("Tasks: {task_list}")),
                            )
                        }),
                )
                .child(
                    div()
                        .flex()
                        .items_center()
                        .gap(px(6.0))
                        .child(
                            div()
                                .text_size(px(state.design.typography.xs))
                                .text_color(palette.ink_muted)
                                .child(status.to_string()),
                        )
                        .child(
                            div()
                                .id(("bundle-checkpoint-btn", idx))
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
                                    cx.listener(move |shell, _, _, cx| {
                                        shell.open_bundle_checkpoint_modal(ckpt_id.clone(), cx);
                                    }),
                                )
                                .child("Checkpoint"),
                        ),
                ),
        );
    }
    stack.into_any_element()
}

fn render_claims_lens(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let Some(conflicts) = &state.conflicts else {
        return render_empty_box("Loading active claims & conflict groups...", palette);
    };

    let now = current_unix_secs();
    let workflow_enabled = state
        .catalog
        .as_ref()
        .is_some_and(|c| c.workflow.enabled);

    let mut stack = div().flex().flex_col().gap(px(state.design.spacing.md)).child(
        div()
            .text_size(px(state.design.typography.xs))
            .text_color(palette.ink_muted)
            .child(format!(
                "{} active claim(s) · {} conflict group(s)",
                conflicts.active_claims.len(),
                conflicts.conflict_groups.len()
            )),
    );

    if conflicts.active_claims.is_empty() {
        stack = stack.child(render_empty_box(
            "No active claims in the selected repository.",
            palette,
        ));
    } else {
        let mut claims_box = div().flex().flex_col().gap(px(6.0)).child(
            div()
                .text_size(px(state.design.typography.xs))
                .font_weight(FontWeight::SEMIBOLD)
                .text_color(palette.ink_muted)
                .child("ACTIVE CLAIMS"),
        );
        for (idx, claim) in conflicts.active_claims.iter().enumerate() {
            let ttl = format_lease_ttl(&claim.lease_expires_at, now);
            let hb = format_relative_age(&claim.last_heartbeat_at, now);
            let (ttl_fg, ttl_bg) = match ttl.health {
                LeaseHealth::Healthy => (palette.status_pass, palette.status_pass_bg),
                LeaseHealth::ExpiringSoon => (palette.status_warn, palette.status_warn_bg),
                LeaseHealth::Expired => (palette.status_danger, palette.status_danger_bg),
            };
            let prd_inspect = claim.prd_id.clone();
            let task_inspect = claim.local_task_id.clone();
            let prd_mc = claim.prd_id.clone();
            let task_mc = claim.local_task_id.clone();
            let prd_renew = claim.prd_id.clone();
            let task_renew = claim.local_task_id.clone();
            let cid_renew = claim.claim_id.clone();

            let mut btns = div()
                .flex()
                .flex_wrap()
                .items_center()
                .gap(px(4.0))
                .child(
                    div()
                        .id(("claims-inspect", idx))
                        .px(px(6.0))
                        .py(px(2.0))
                        .rounded(px(palette.radius_px))
                        .border_1()
                        .border_color(palette.border_subtle)
                        .bg(palette.bg_elevated)
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_primary)
                        .cursor_pointer()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(move |shell, _, _, cx| {
                                shell.select_claim_task(
                                    prd_inspect.clone(),
                                    task_inspect.clone(),
                                    cx,
                                );
                            }),
                        )
                        .child("Inspect"),
                )
                .child(
                    div()
                        .id(("claims-merge-check", idx))
                        .px(px(6.0))
                        .py(px(2.0))
                        .rounded(px(palette.radius_px))
                        .border_1()
                        .border_color(palette.border_subtle)
                        .bg(palette.bg_elevated)
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_primary)
                        .cursor_pointer()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(move |shell, _, _, cx| {
                                shell.load_merge_check_for(prd_mc.clone(), task_mc.clone(), cx);
                            }),
                        )
                        .child("Merge Check"),
                );
            if workflow_enabled {
                btns = btns.child(
                    div()
                        .id(("claims-renew", idx))
                        .px(px(6.0))
                        .py(px(2.0))
                        .rounded(px(palette.radius_px))
                        .bg(palette.accent)
                        .text_size(px(state.design.typography.xs))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.accent_fg)
                        .cursor_pointer()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(move |shell, _, _, cx| {
                                shell.open_claim_renew_preview_for(
                                    prd_renew.clone(),
                                    task_renew.clone(),
                                    Some(cid_renew.clone()),
                                    cx,
                                );
                            }),
                        )
                        .child("Renew"),
                );
            }

            let mut pills = div()
                .flex()
                .flex_wrap()
                .items_center()
                .gap(px(4.0))
                .child(
                    div()
                        .px(px(5.0))
                        .py(px(1.0))
                        .rounded(px(999.0))
                        .bg(palette.status_active_bg)
                        .text_size(px(state.design.typography.xs))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.status_active)
                        .child(claim.claimed_by.clone()),
                )
                .child(
                    div()
                        .px(px(5.0))
                        .py(px(1.0))
                        .rounded(px(999.0))
                        .bg(ttl_bg)
                        .text_size(px(state.design.typography.xs))
                        .text_color(ttl_fg)
                        .child(ttl.label),
                )
                .child(
                    div()
                        .px(px(5.0))
                        .py(px(1.0))
                        .rounded(px(999.0))
                        .bg(palette.bg_elevated)
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_secondary)
                        .child(format!("{}x renewed", claim.renewal_count)),
                );
            if let Some(phase) = claim
                .latest_progress_phase
                .as_deref()
                .filter(|p| !p.trim().is_empty())
            {
                pills = pills.child(
                    div()
                        .px(px(5.0))
                        .py(px(1.0))
                        .rounded(px(999.0))
                        .bg(palette.accent_soft)
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.accent)
                        .child(phase.to_string()),
                );
            }

            let meta = format!(
                "{} · hb {}{}",
                claim.claim_id,
                hb,
                claim
                    .branch
                    .as_deref()
                    .map(|b| format!(" · {b}"))
                    .unwrap_or_default()
            );

            claims_box = claims_box.child(
                div()
                    .id(("claim-card", idx))
                    .p(px(state.design.spacing.sm))
                    .rounded(px(palette.radius_px))
                    .border_1()
                    .border_color(palette.border_subtle)
                    .bg(palette.bg_card)
                    .flex()
                    .flex_col()
                    .gap(px(5.0))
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
                                    .child(format!("{} ({})", claim.local_task_id, claim.prd_id)),
                            )
                            .child(btns),
                    )
                    .child(pills)
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_muted)
                            .child(meta),
                    ),
            );
        }
        stack = stack.child(claims_box);
    }

    if !conflicts.conflict_groups.is_empty() {
        let mut groups_box = div().flex().flex_col().gap(px(6.0)).child(
            div()
                .text_size(px(state.design.typography.xs))
                .font_weight(FontWeight::SEMIBOLD)
                .text_color(palette.ink_muted)
                .child("CONFLICT GROUPS"),
        );
        for (idx, grp) in conflicts.conflict_groups.iter().enumerate() {
            let has_collision = grp.active_task_ids.len() > 1;
            groups_box = groups_box.child(
                div()
                    .id(("conflict-group-card", idx))
                    .p(px(state.design.spacing.sm))
                    .rounded(px(palette.radius_px))
                    .border_1()
                    .border_color(if has_collision {
                        palette.status_warn
                    } else {
                        palette.border_subtle
                    })
                    .bg(palette.bg_card)
                    .flex()
                    .flex_col()
                    .gap(px(3.0))
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(if has_collision {
                                palette.status_warn
                            } else {
                                palette.ink_primary
                            })
                            .child(format!("{} · {}", grp.id, grp.name)),
                    )
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_secondary)
                            .child(format!("Tasks: {}", grp.task_ids.join(", "))),
                    )
                    .when(!grp.active_task_ids.is_empty(), |d| {
                        d.child(
                            div()
                                .text_size(px(state.design.typography.xs))
                                .text_color(palette.status_active)
                                .child(format!("Active: {}", grp.active_task_ids.join(", "))),
                        )
                    })
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_muted)
                            .child(grp.reason.clone()),
                    ),
            );
        }
        stack = stack.child(groups_box);
    }

    if let Some(mc) = &state.merge_check {
        stack = stack.child(render_merge_check_card(mc, state, palette));
    }

    stack.into_any_element()
}

fn render_frontier_lens(state: &AppState, palette: &ThemePalette) -> AnyElement {
    let Some(frontier) = &state.latest_frontier else {
        return render_empty_box("Waiting for initial SSE frontier frame...", palette);
    };
    let mut list = div().flex().flex_col().gap(px(6.0)).child(
        div()
            .text_size(px(state.design.typography.xs))
            .text_color(palette.ink_muted)
            .child(format!("Observed at {}", frontier.observed_at)),
    );
    for repo in &frontier.repositories {
        list = list.child(
            div()
                .p(px(state.design.spacing.sm))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.border_subtle)
                .bg(palette.bg_card)
                .flex()
                .items_center()
                .justify_between()
                .child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_primary)
                        .child(repo.repository_id.clone()),
                )
                .child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .text_color(if repo.available {
                            palette.status_pass
                        } else {
                            palette.status_danger
                        })
                        .child(format!(
                            "events={} · available={}",
                            repo.event_count.unwrap_or(0),
                            repo.available
                        )),
                ),
        );
    }
    list.into_any_element()
}

fn render_host_lens(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let mut stack = div().flex().flex_col().gap(px(state.design.spacing.md));

    let header_bar = div()
        .flex()
        .items_center()
        .justify_between()
        .gap(px(8.0))
        .child({
            let mut filters = div().flex().flex_wrap().items_center().gap(px(4.0));
            let specs = [
                (None, "All Sources"),
                (Some(HostLogSourceV2::Controller), "Controller"),
                (Some(HostLogSourceV2::Frontier), "Frontier"),
                (Some(HostLogSourceV2::ScoreJob), "Score Job"),
            ];
            for (idx, (src, label)) in specs.into_iter().enumerate() {
                let active = state.host_log_filter == src;
                filters = filters.child(
                    div()
                        .id(("host-log-filter", idx))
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
                            cx.listener(move |shell, _, _, cx| {
                                shell.set_host_log_filter(src, cx);
                            }),
                        )
                        .child(label),
                );
            }
            filters
        })
        .child(
            div()
                .id("host-diag-refresh-btn")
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
                    cx.listener(|shell, _, _, cx| shell.refresh_host_diagnostics(cx)),
                )
                .child(if state.host_diagnostics_loading {
                    "Refreshing..."
                } else {
                    "Refresh"
                }),
        );
    stack = stack.child(header_bar);

    if let Some(err) = &state.host_diagnostics_error {
        stack = stack.child(
            div()
                .p(px(state.design.spacing.sm))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.status_danger)
                .bg(palette.status_danger_bg)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.status_danger)
                .child(err.clone()),
        );
    }

    let Some(diag) = &state.host_diagnostics else {
        return stack
            .child(render_empty_box(
                if state.host_diagnostics_loading {
                    "Loading host diagnostics from GET /api/v2/host..."
                } else {
                    "No host diagnostics loaded yet."
                },
                palette,
            ))
            .into_any_element();
    };

    let policy_mode = match diag.write_policy.mode {
        HostWriteModeV2::ReadWrite => "read_write",
        HostWriteModeV2::ReadOnly => "read_only",
    };
    let config_card = div()
        .id("host-diag-config-card")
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
                .child(
                    div()
                        .text_size(px(state.design.typography.base))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.ink_primary)
                        .child(format!(
                            "{} · {} ({})",
                            diag.host_label, diag.machine.label, diag.machine.kind
                        )),
                )
                .child(
                    div()
                        .px(px(6.0))
                        .py(px(1.0))
                        .rounded(px(999.0))
                        .bg(if diag.write_policy.allow_writes {
                            palette.status_pass_bg
                        } else {
                            palette.status_warn_bg
                        })
                        .text_size(px(state.design.typography.xs))
                        .text_color(if diag.write_policy.allow_writes {
                            palette.status_pass
                        } else {
                            palette.status_warn
                        })
                        .child(policy_mode),
                ),
        )
        .child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_secondary)
                .child(format!(
                    "machine_id={} · anvil v{} · schema v{} · {} enrolled repo(s)",
                    diag.machine.id,
                    diag.anvil_version,
                    diag.schema_version,
                    diag.enrolled_repositories
                )),
        )
        .child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_muted)
                .child(format!(
                    "actor={} · rw_repos={} · ro_repos={} · allowed_origins={} · observed {}",
                    diag.write_policy.actor.as_deref().unwrap_or("none"),
                    diag.write_policy.writable_repositories,
                    diag.write_policy.read_only_repositories,
                    diag.write_policy.allowed_origins_count,
                    diag.observed_at
                )),
        );
    stack = stack.child(config_card);

    let filtered_logs = state.filtered_host_logs();
    let mut logs_box = div().flex().flex_col().gap(px(4.0)).child(
        div()
            .flex()
            .items_center()
            .justify_between()
            .child(
                div()
                    .text_size(px(state.design.typography.xs))
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(palette.ink_muted)
                    .child(format!("REDACTED ACTIVITY LOGS ({})", filtered_logs.len())),
            )
            .when(diag.logs_truncated, |d| {
                d.child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.status_warn)
                        .child("Truncated to bounded tail"),
                )
            }),
    );

    if filtered_logs.is_empty() {
        logs_box = logs_box.child(render_empty_box(
            "No activity logs recorded for the current filter.",
            palette,
        ));
    } else {
        for (idx, entry) in filtered_logs.iter().enumerate() {
            let source_label = match entry.source {
                HostLogSourceV2::Controller => "controller",
                HostLogSourceV2::Frontier => "frontier",
                HostLogSourceV2::ScoreJob => "score_job",
            };
            let (lvl_label, lvl_color) = match entry.level {
                HostLogLevelV2::Info => ("info", palette.ink_muted),
                HostLogLevelV2::Warn => ("warn", palette.status_warn),
                HostLogLevelV2::Error => ("error", palette.status_danger),
            };
            let meta = [
                entry.repository_label.as_deref(),
                entry.target.as_deref(),
                entry.actor.as_deref(),
            ]
            .into_iter()
            .flatten()
            .collect::<Vec<_>>()
            .join(" · ");

            logs_box = logs_box.child(
                div()
                    .id(("host-log-entry", idx))
                    .p(px(state.design.spacing.sm))
                    .rounded(px(palette.radius_px))
                    .border_1()
                    .border_color(palette.border_subtle)
                    .bg(palette.bg_card)
                    .flex()
                    .flex_col()
                    .gap(px(2.0))
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .gap(px(6.0))
                            .child(
                                div()
                                    .text_size(px(state.design.typography.xs))
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .text_color(palette.ink_primary)
                                    .child(format!("[{source_label}] {}", entry.action)),
                            )
                            .child(
                                div()
                                    .text_size(px(state.design.typography.xs))
                                    .text_color(lvl_color)
                                    .child(format!("{lvl_label} · {}", entry.timestamp)),
                            ),
                    )
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_secondary)
                            .child(entry.message.clone()),
                    )
                    .when(!meta.is_empty(), |d| {
                        d.child(
                            div()
                                .text_size(px(state.design.typography.xs))
                                .text_color(palette.ink_muted)
                                .child(meta),
                        )
                    }),
            );
        }
    }

    stack = stack.child(logs_box);
    stack.into_any_element()
}

pub fn render_command_palette(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let items = state.filtered_palette_items();
    let total_matches = items.len();
    let selected_idx = if total_matches == 0 {
        0
    } else {
        state.palette_selected_idx.min(total_matches - 1)
    };
    let window_size = 12usize;
    let start = selected_idx.saturating_sub(window_size / 2).min(total_matches.saturating_sub(window_size));
    let end = (start + window_size).min(total_matches);

    let mut modal = div()
        .id("cmd-palette-modal")
        .w(px(540.0))
        .max_h(px(440.0))
        .flex()
        .flex_col()
        .rounded(px(palette.radius_px))
        .border_1()
        .border_color(palette.border_strong)
        .bg(palette.bg_elevated)
        .p(px(state.design.spacing.md))
        .gap(px(state.design.spacing.sm))
        .on_mouse_down(MouseButton::Left, |_, _, cx| {
            cx.stop_propagation();
        })
        .child(
            div()
                .flex()
                .items_center()
                .justify_between()
                .pb(px(6.0))
                .border_b_1()
                .border_color(palette.border_subtle)
                .child(
                    div()
                        .text_size(px(state.design.typography.base))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.ink_primary)
                        .child(if state.palette_query.is_empty() {
                            format!("Command Palette · {total_matches} items (type to filter)")
                        } else {
                            format!("Filter: {} ({total_matches} matches)", state.palette_query)
                        }),
                )
                .child(
                    div()
                        .id("palette-close-btn")
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_muted)
                        .cursor_pointer()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(|shell, _, _, cx| shell.close_palette(cx)),
                        )
                        .child("Esc"),
                ),
        );

    let mut list = div().flex().flex_col().gap(px(4.0)).overflow_hidden();
    if items.is_empty() {
        list = list.child(render_empty_box("No matching commands or tasks.", palette));
    } else {
        for (offset, item) in items[start..end].iter().enumerate() {
            let idx = start + offset;
            let action: PaletteAction = item.action.clone();
            let active = idx == selected_idx;
            list = list.child(
                div()
                    .id(("palette-item", idx))
                    .px(px(state.design.spacing.sm))
                    .py(px(6.0))
                    .rounded(px(palette.radius_px))
                    .bg(if active {
                        palette.accent_soft
                    } else {
                        palette.bg_card
                    })
                    .border_1()
                    .border_color(if active {
                        palette.accent
                    } else {
                        palette.border_subtle
                    })
                    .cursor_pointer()
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(move |shell, _, _, cx| {
                            shell.execute_palette_action(action.clone(), cx)
                        }),
                    )
                    .flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .text_size(px(state.design.typography.sm))
                            .text_color(palette.ink_primary)
                            .child(item.label.clone()),
                    )
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_muted)
                            .child(item.subtitle.clone()),
                    ),
            );
        }
    }

    modal = modal.child(list);

    div()
        .id("cmd-palette-backdrop")
        .absolute()
        .inset_0()
        .flex()
        .items_start()
        .justify_center()
        .pt(px(72.0))
        .on_mouse_down(
            MouseButton::Left,
            cx.listener(|shell, _, _, cx| shell.close_palette(cx)),
        )
        .child(modal)
        .into_any_element()
}

fn render_empty_box(message: &str, palette: &ThemePalette) -> AnyElement {
    div()
        .p(px(16.0))
        .rounded(px(palette.radius_px))
        .border_1()
        .border_color(palette.border_subtle)
        .bg(palette.bg_card)
        .text_size(px(13.0))
        .text_color(palette.ink_muted)
        .child(message.to_string())
        .into_any_element()
}

fn stage_accent_color(status: &str, palette: &ThemePalette) -> Rgba {
    match status {
        "needs_review" => palette.status_review,
        "claimed" | "in_progress" => palette.status_active,
        "ready" => palette.accent,
        "blocked" | "rejected" => palette.status_danger,
        "accepted" | "done" | "closed" => palette.status_pass,
        _ => palette.ink_muted,
    }
}
