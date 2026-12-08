//! Far-left navigation rail: cross-repo Review Inbox, enrolled repositories, lenses, and theme toggle.

use crate::state::{ActiveLens, AppState, ConnectionStatus};
use crate::theme::ThemePalette;
use crate::WorkbenchShell;
use gpui::{
    AnyElement, Context, FontWeight, IntoElement, MouseButton, ParentElement, Styled, div,
    prelude::*, px,
};

pub fn render_rail(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let inbox_count = state
        .inbox
        .as_ref()
        .map(|i| i.summary.needs_review_count.saturating_add(i.summary.decision_count))
        .unwrap_or(0);

    let (conn_label, conn_color) = match &state.connection_status {
        ConnectionStatus::Connected => ("Live SSE", palette.status_pass),
        ConnectionStatus::Connecting => ("Connecting", palette.status_warn),
        ConnectionStatus::Reconnecting { attempt, .. } => {
            if *attempt > 0 {
                ("Reconnecting", palette.status_danger)
            } else {
                ("Connecting", palette.status_warn)
            }
        }
    };

    let rail_width = state.design.layout.rail_width;

    let mut root = div()
        .id("workbench-rail")
        .w(px(rail_width))
        .flex_shrink_0()
        .h_full()
        .flex()
        .flex_col()
        .justify_between()
        .bg(palette.bg_rail)
        .border_r_1()
        .border_color(palette.border_subtle)
        .p(px(state.design.spacing.md))
        .gap(px(state.design.spacing.md));

    let mut top = div().flex().flex_col().gap(px(state.design.spacing.md));

    // Host Switcher dropdown selector
    let active_host = state.host_switcher.active_profile();
    let host_label = active_host
        .map(|h| h.label.as_str())
        .unwrap_or("Local Controller");
    let host_url = active_host
        .map(|h| h.base_url.as_str())
        .unwrap_or("http://127.0.0.1:8780");

    let mut host_section = div().flex().flex_col().gap(px(4.0)).child(
        div()
            .flex()
            .items_center()
            .justify_between()
            .child(
                div()
                    .text_size(px(state.design.typography.xs))
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(palette.ink_muted)
                    .child("HOST"),
            )
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap(px(4.0))
                    .child(
                        div()
                            .id("rail-host-logs-btn")
                            .px(px(6.0))
                            .py(px(1.0))
                            .rounded(px(palette.radius_px))
                            .border_1()
                            .border_color(if state.active_lens == ActiveLens::Host {
                                palette.accent
                            } else {
                                palette.border_subtle
                            })
                            .bg(if state.active_lens == ActiveLens::Host {
                                palette.accent_soft
                            } else {
                                palette.bg_card
                            })
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_secondary)
                            .cursor_pointer()
                            .on_mouse_down(
                                MouseButton::Left,
                                cx.listener(|shell, _, _, cx| shell.open_host_diagnostics(cx)),
                            )
                            .child("Logs"),
                    )
                    .child(
                        div()
                            .id("rail-host-manage-btn")
                            .px(px(6.0))
                            .py(px(1.0))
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
                            .child("Manage"),
                    ),
            ),
    );

    host_section = host_section.child(
        div()
            .id("rail-host-dropdown")
            .w_full()
            .overflow_hidden()
            .flex()
            .items_center()
            .justify_between()
            .gap(px(6.0))
            .px(px(state.design.spacing.sm))
            .py(px(6.0))
            .rounded(px(palette.radius_px))
            .border_1()
            .border_color(if state.host_dropdown_open {
                palette.accent
            } else {
                palette.border_strong
            })
            .bg(palette.bg_card)
            .cursor_pointer()
            .on_mouse_down(
                MouseButton::Left,
                cx.listener(|shell, _, _, cx| shell.toggle_host_dropdown(cx)),
            )
            .child(
                div()
                    .flex_1()
                    .min_w_0()
                    .overflow_hidden()
                    .flex()
                    .flex_col()
                    .gap(px(1.0))
                    .child(
                        div()
                            .w_full()
                            .overflow_hidden()
                            .text_size(px(state.design.typography.sm))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(palette.ink_primary)
                            .child(host_label.to_string()),
                    )
                    .child(
                        div()
                            .w_full()
                            .overflow_hidden()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_muted)
                            .child(host_url.to_string()),
                    ),
            )
            .child(
                div()
                    .flex_shrink_0()
                    .text_size(px(state.design.typography.xs))
                    .text_color(palette.ink_muted)
                    .child(if state.host_dropdown_open { "^" } else { "v" }),
            ),
    );

    if state.host_dropdown_open {
        let mut menu = div()
            .id("rail-host-menu")
            .w_full()
            .flex()
            .flex_col()
            .gap(px(2.0))
            .p(px(4.0))
            .rounded(px(palette.radius_px))
            .border_1()
            .border_color(palette.border_strong)
            .bg(palette.bg_elevated);

        for (idx, host) in state.host_switcher.hosts.iter().enumerate() {
            let host_id = host.id.clone();
            let is_current = state.host_switcher.active_host_id.as_deref() == Some(host_id.as_str());
            menu = menu.child(
                div()
                    .id(("rail-host", idx))
                    .w_full()
                    .overflow_hidden()
                    .flex()
                    .flex_col()
                    .gap(px(1.0))
                    .px(px(6.0))
                    .py(px(5.0))
                    .rounded(px(palette.radius_px))
                    .bg(if is_current {
                        palette.accent_soft
                    } else {
                        palette.bg_elevated
                    })
                    .cursor_pointer()
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(move |shell, _, _, cx| shell.switch_to_host(host_id.clone(), cx)),
                    )
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .font_weight(if is_current {
                                FontWeight::SEMIBOLD
                            } else {
                                FontWeight::NORMAL
                            })
                            .text_color(palette.ink_primary)
                            .child(host.label.clone()),
                    )
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_muted)
                            .child(host.base_url.clone()),
                    ),
            );
        }

        menu = menu.child(
            div()
                .id("rail-host-add-btn")
                .w_full()
                .px(px(6.0))
                .py(px(5.0))
                .mt(px(2.0))
                .border_t_1()
                .border_color(palette.border_subtle)
                .text_size(px(state.design.typography.xs))
                .font_weight(FontWeight::SEMIBOLD)
                .text_color(palette.accent)
                .cursor_pointer()
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(|shell, _, _, cx| shell.open_host_modal(cx)),
                )
                .child("+ Add / Manage Hosts..."),
        );

        host_section = host_section.child(menu);
    }
    if let Some(diag) = &state.host_diagnostics {
        let mode_label = if diag.write_policy.allow_writes {
            "rw"
        } else {
            "ro"
        };
        host_section = host_section.child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_muted)
                .child(format!(
                    "{} · v{} · s{} · {} repo(s) · {mode_label}",
                    diag.host_label,
                    diag.anvil_version,
                    diag.schema_version,
                    diag.enrolled_repositories
                )),
        );
    }
    top = top.child(host_section);

    // Review Inbox card button
    let inbox_active = state.active_lens == ActiveLens::Inbox;
    let inbox_bg = if inbox_active {
        palette.accent_soft
    } else {
        palette.bg_card
    };
    let inbox_border = if inbox_active {
        palette.accent
    } else {
        palette.border_subtle
    };
    top = top.child(
        div()
            .id("rail-inbox-btn")
            .flex()
            .items_center()
            .justify_between()
            .px(px(state.design.spacing.sm))
            .py(px(state.design.spacing.sm))
            .rounded(px(palette.radius_px))
            .border_1()
            .border_color(inbox_border)
            .bg(inbox_bg)
            .cursor_pointer()
            .on_mouse_down(
                MouseButton::Left,
                cx.listener(|shell, _, _, cx| shell.switch_lens(ActiveLens::Inbox, cx)),
            )
            .child(
                div()
                    .text_size(px(state.design.typography.base))
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(palette.ink_primary)
                    .child("Review Inbox"),
            )
            .child(
                div()
                    .px(px(6.0))
                    .py(px(2.0))
                    .rounded(px(999.0))
                    .bg(if inbox_count > 0 {
                        palette.status_review_bg
                    } else {
                        palette.bg_elevated
                    })
                    .text_size(px(state.design.typography.xs))
                    .text_color(if inbox_count > 0 {
                        palette.status_review
                    } else {
                        palette.ink_muted
                    })
                    .child(format!("{inbox_count}")),
            ),
    );

    // Repository dropdown selector
    let mut repo_section = div().flex().flex_col().gap(px(4.0)).child(
        div()
            .text_size(px(state.design.typography.xs))
            .font_weight(FontWeight::SEMIBOLD)
            .text_color(palette.ink_muted)
            .child("REPOSITORY"),
    );

    if let Some(catalog) = &state.catalog {
        let active_repo = state
            .selected_repo_id
            .as_ref()
            .and_then(|id| catalog.repositories.iter().find(|r| &r.id == id))
            .or_else(|| catalog.repositories.first());

        if let Some(repo) = active_repo {
            repo_section = repo_section.child(
                div()
                    .id("rail-repo-dropdown")
                    .w_full()
                    .overflow_hidden()
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap(px(6.0))
                    .px(px(state.design.spacing.sm))
                    .py(px(6.0))
                    .rounded(px(palette.radius_px))
                    .border_1()
                    .border_color(if state.repo_dropdown_open {
                        palette.accent
                    } else {
                        palette.border_strong
                    })
                    .bg(palette.bg_card)
                    .cursor_pointer()
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(|shell, _, _, cx| shell.toggle_repo_dropdown(cx)),
                    )
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
                            .overflow_hidden()
                            .flex()
                            .flex_col()
                            .gap(px(1.0))
                            .child(
                                div()
                                    .w_full()
                                    .overflow_hidden()
                                    .text_size(px(state.design.typography.sm))
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .text_color(palette.ink_primary)
                                    .child(repo.label.clone()),
                            )
                            .child(
                                div()
                                    .w_full()
                                    .overflow_hidden()
                                    .text_size(px(state.design.typography.xs))
                                    .text_color(palette.ink_muted)
                                    .child(repo.project_id.clone()),
                            ),
                    )
                    .child(
                        div()
                            .flex_shrink_0()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_muted)
                            .child(if state.repo_dropdown_open { "^" } else { "v" }),
                    ),
            );
        }

        if state.repo_dropdown_open && !catalog.repositories.is_empty() {
            let mut menu = div()
                .id("rail-repo-menu")
                .w_full()
                .flex()
                .flex_col()
                .gap(px(2.0))
                .p(px(4.0))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.border_strong)
                .bg(palette.bg_elevated);
            for (idx, repo) in catalog.repositories.iter().enumerate() {
                let repo_id = repo.id.clone();
                let is_current = state.selected_repo_id.as_deref() == Some(repo_id.as_str());
                menu = menu.child(
                    div()
                        .id(("rail-repo", idx))
                        .w_full()
                        .overflow_hidden()
                        .flex()
                        .flex_col()
                        .gap(px(1.0))
                        .px(px(6.0))
                        .py(px(5.0))
                        .rounded(px(palette.radius_px))
                        .bg(if is_current {
                            palette.accent_soft
                        } else {
                            palette.bg_elevated
                        })
                        .cursor_pointer()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(move |shell, _, _, cx| shell.select_repo(repo_id.clone(), cx)),
                        )
                        .child(
                            div()
                                .text_size(px(state.design.typography.xs))
                                .font_weight(if is_current {
                                    FontWeight::SEMIBOLD
                                } else {
                                    FontWeight::NORMAL
                                })
                                .text_color(palette.ink_primary)
                                .child(repo.label.clone()),
                        )
                        .child(
                            div()
                                .text_size(px(state.design.typography.xs))
                                .text_color(palette.ink_muted)
                                .child(repo.project_id.clone()),
                        ),
                );
            }
            repo_section = repo_section.child(menu);
        }
    } else {
        repo_section = repo_section.child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_muted)
                .px(px(state.design.spacing.sm))
                .child("Loading catalog..."),
        );
    }
    top = top.child(repo_section);

    // Lenses
    let mut lens_section = div().flex().flex_col().gap(px(4.0)).child(
        div()
            .text_size(px(state.design.typography.xs))
            .font_weight(FontWeight::SEMIBOLD)
            .text_color(palette.ink_muted)
            .child("LENSES"),
    );
    for (idx, lens) in [
        ActiveLens::Workspace,
        ActiveLens::Bundles,
        ActiveLens::Claims,
        ActiveLens::Frontier,
        ActiveLens::Host,
    ]
    .into_iter()
    .enumerate()
    {
        let active = state.active_lens == lens;
        lens_section = lens_section.child(
            div()
                .id(("rail-lens", idx))
                .px(px(state.design.spacing.sm))
                .py(px(6.0))
                .rounded(px(palette.radius_px))
                .bg(if active {
                    palette.bg_elevated
                } else {
                    palette.bg_rail
                })
                .text_size(px(state.design.typography.base))
                .text_color(if active {
                    palette.ink_primary
                } else {
                    palette.ink_secondary
                })
                .cursor_pointer()
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(move |shell, _, _, cx| shell.switch_lens(lens, cx)),
                )
                .child(lens.label()),
        );
    }
    top = top.child(lens_section);

    // Bottom status + theme switcher
    let bottom = div()
        .flex()
        .flex_col()
        .gap(px(state.design.spacing.sm))
        .pt(px(state.design.spacing.sm))
        .border_t_1()
        .border_color(palette.border_subtle)
        .child(
            div()
                .flex()
                .items_center()
                .justify_between()
                .child(
                    div()
                        .flex()
                        .items_center()
                        .gap(px(6.0))
                        .child(div().w(px(7.0)).h(px(7.0)).rounded(px(999.0)).bg(conn_color))
                        .child(
                            div()
                                .text_size(px(state.design.typography.xs))
                                .text_color(palette.ink_secondary)
                                .child(conn_label),
                        ),
                )
                .child(
                    div()
                        .id("rail-theme-toggle")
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
                            cx.listener(|shell, _, _, cx| shell.toggle_theme(cx)),
                        )
                        .child(state.theme.label()),
                ),
        )
        .child(
            div()
                .id("rail-settings-btn")
                .flex()
                .items_center()
                .justify_between()
                .px(px(8.0))
                .py(px(4.0))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.border_subtle)
                .bg(palette.bg_card)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_primary)
                .cursor_pointer()
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(|shell, _, _, cx| shell.open_settings_modal(cx)),
                )
                .child("Settings")
                .child(
                    div()
                        .text_color(palette.ink_muted)
                        .child("Harnesses"),
                ),
        )
        .child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_muted)
                .child("j/k navigate · Cmd+K palette"),
        );

    root = root.child(top).child(bottom);
    root.into_any_element()
}
