//! Native GPUI desktop shell for Anvil State.

pub mod left_pane;
pub mod rail;
pub mod runtime;
pub mod state;
pub mod theme;

use crate::runtime::{AnvilRuntimeBridge, RuntimeCommand, RuntimeEvent};
use crate::state::{ActiveLens, AppState, LeftViewMode, PaletteAction};
use crate::theme::DesignSystem;
use anvil_client::AnvilClientConfig;
use gpui::{
    AnyElement, App, AppContext, Bounds, Context, DispatchPhase, Entity, FocusHandle, Focusable,
    FontWeight, IntoElement, KeyBinding, KeyDownEvent, MouseButton, ParentElement, Render, Styled,
    TitlebarOptions, Window, WindowBounds, WindowOptions, actions, div, point, prelude::*, px,
    size,
};
use std::sync::Arc;

pub const WORKBENCH_KEY_CONTEXT: &str = "AnvilWorkbench";
pub const PALETTE_KEY_CONTEXT: &str = "AnvilPalette";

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
    focus_handle: FocusHandle,
}

impl WorkbenchShell {
    pub fn new(
        design: DesignSystem,
        bridge: Option<Arc<AnvilRuntimeBridge>>,
        cx: &mut Context<Self>,
    ) -> Self {
        let state = cx.new(|_| AppState::new(design));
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
            focus_handle,
        }
    }

    pub fn handle_runtime_event(&mut self, event: RuntimeEvent, cx: &mut Context<Self>) {
        self.state.update(cx, |state, cx| {
            match event {
                RuntimeEvent::CatalogLoaded(cat) => {
                    state.last_error = None;
                    state.apply_catalog(cat);
                }
                RuntimeEvent::InboxLoaded(inbox) => {
                    state.inbox = Some(inbox);
                }
                RuntimeEvent::SnapshotLoaded(snap) => {
                    if state.selected_repo_id.as_deref() == Some(snap.repository.id.as_str()) {
                        state.last_error = None;
                        state.apply_snapshot(snap);
                    }
                }
                RuntimeEvent::PrdLoaded(doc) => {
                    if state.selected_repo_id.as_deref() == Some(doc.repository_id.as_str())
                        && doc.prd_id == state.selected_prd_id
                    {
                        state.active_prd = Some(doc);
                    }
                }
                RuntimeEvent::BundlesLoaded(bundles) => {
                    if state.selected_repo_id.as_deref() == Some(bundles.repository_id.as_str()) {
                        state.bundles = Some(bundles);
                    }
                }
                RuntimeEvent::Frontier(update) => {
                    state.apply_frontier_update(update);
                }
                RuntimeEvent::Error(err) => {
                    state.last_error = Some(err);
                }
            }
            cx.notify();
        });
        cx.notify();
    }

    pub fn switch_lens(&mut self, lens: ActiveLens, cx: &mut Context<Self>) {
        let (repo, prd) = self.state.update(cx, |s, cx| {
            s.active_lens = lens;
            s.palette_open = false;
            cx.notify();
            (s.selected_repo_id.clone(), s.selected_prd_id.clone())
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
                _ => {}
            }
        }
        cx.notify();
    }

    pub fn switch_view(&mut self, mode: LeftViewMode, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.active_lens = ActiveLens::Workspace;
            s.left_view = mode;
            s.palette_open = false;
            cx.notify();
        });
        cx.notify();
    }

    pub fn select_repo(&mut self, repository_id: String, cx: &mut Context<Self>) {
        let prd_id = self.state.update(cx, |s, cx| {
            if s.selected_repo_id.as_deref() != Some(repository_id.as_str()) {
                s.snapshot = None;
                s.active_prd = None;
                s.bundles = None;
                s.selected_task_id = None;
                s.editing_prd = false;
                s.selected_prd_id = "default".to_string();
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
        let repo = self.state.update(cx, |s, cx| {
            if s.selected_prd_id != prd_id {
                s.active_prd = None;
                s.bundles = None;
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
            s.selected_repo_id.clone()
        });
        if let (Some(bridge), Some(repository_id)) = (&self.bridge, repo) {
            bridge.send(RuntimeCommand::LoadPrd {
                repository_id,
                prd_id,
            });
        }
        cx.notify();
    }

    pub fn select_task(&mut self, task_id: String, cx: &mut Context<Self>) {
        self.state.update(cx, |s, cx| {
            s.selected_task_id = Some(task_id);
            s.editing_prd = false;
            s.palette_open = false;
            cx.notify();
        });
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
            } else if s.selected_prd_id != prd_id {
                s.active_prd = None;
                s.bundles = None;
            }
            s.selected_repo_id = Some(repository_id.clone());
            s.selected_prd_id = prd_id.clone();
            s.selected_task_id = Some(task_id);
            s.active_lens = ActiveLens::Workspace;
            s.editing_prd = false;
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
                s.selected_task_id = None;
            } else if s.selected_prd_id != prd_id {
                s.active_prd = None;
                s.bundles = None;
            }
            s.selected_repo_id = Some(repository_id.clone());
            s.selected_prd_id = prd_id.clone();
            s.active_lens = ActiveLens::Workspace;
            s.editing_prd = true;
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
            s.palette_open = false;
            cx.notify();
        });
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
        let palette_open = self.state.read(cx).palette_open;
        if !palette_open {
            return;
        }
        let mods = &ev.keystroke.modifiers;
        if mods.control || mods.platform || mods.alt || mods.function {
            return;
        }
        if ev.keystroke.key == "backspace" {
            self.state.update(cx, |s, cx| {
                s.pop_palette_char();
                cx.notify();
            });
            cx.notify();
            return;
        }
        let raw_text = ev
            .keystroke
            .key_char
            .as_deref()
            .unwrap_or(ev.keystroke.key.as_str());
        let mut chars = raw_text.chars();
        if let (Some(ch), None) = (chars.next(), chars.next())
            && !ch.is_control()
        {
            self.state.update(cx, |s, cx| {
                s.push_palette_char(ch);
                cx.notify();
            });
            cx.notify();
        }
    }

    pub fn refresh_state(&mut self, cx: &mut Context<Self>) {
        let (repository_id, prd_id) = self.state.read_with(cx, |s, _| {
            (s.selected_repo_id.clone(), s.selected_prd_id.clone())
        });
        if let Some(bridge) = &self.bridge {
            bridge.send(RuntimeCommand::RefreshAll {
                repository_id,
                prd_id,
            });
        }
    }

    pub fn execute_palette_action(&mut self, action: PaletteAction, cx: &mut Context<Self>) {
        match action {
            PaletteAction::SwitchLens(lens) => self.switch_lens(lens, cx),
            PaletteAction::SwitchView(view) => self.switch_view(view, cx),
            PaletteAction::ToggleTheme => self.toggle_theme(cx),
            PaletteAction::ToggleRail => self.toggle_rail(cx),
            PaletteAction::SelectRepository(repo) => self.select_repo(repo, cx),
            PaletteAction::SelectTask(task) => self.select_task(task, cx),
            PaletteAction::OpenPrdEditor => self.open_prd_editor(cx),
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
        let right_elem = render_right_placeholder(&state, palette);
        let palette_overlay = if state.palette_open {
            Some(left_pane::render_command_palette(&state, palette, cx))
        } else {
            None
        };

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

        split_container = split_container
            .child(div().w(px(left_width)).flex_shrink_0().h_full().child(left_elem))
            .child(divider)
            .child(div().flex_1().min_w_0().h_full().overflow_hidden().child(right_elem));

        let key_ctx = if state.palette_open {
            PALETTE_KEY_CONTEXT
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
                shell.state.update(cx, |s, cx| {
                    if !s.palette_open {
                        s.select_next_task();
                        cx.notify();
                    }
                });
                cx.notify();
            }))
            .on_action(cx.listener(|shell, _: &PrevTask, _, cx| {
                shell.state.update(cx, |s, cx| {
                    if !s.palette_open {
                        s.select_prev_task();
                        cx.notify();
                    }
                });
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
            .on_action(cx.listener(|shell, _: &ToggleTheme, _, cx| {
                shell.toggle_theme(cx);
            }))
            .on_action(cx.listener(|shell, _: &ToggleRail, _, cx| {
                shell.toggle_rail(cx);
            }))
            .on_action(cx.listener(|shell, _: &ViewStages, _, cx| {
                if !shell.state.read(cx).palette_open {
                    shell.switch_view(LeftViewMode::Stages, cx);
                }
            }))
            .on_action(cx.listener(|shell, _: &ViewColumns, _, cx| {
                if !shell.state.read(cx).palette_open {
                    shell.switch_view(LeftViewMode::Columns, cx);
                }
            }))
            .on_action(cx.listener(|shell, _: &ViewGraph, _, cx| {
                if !shell.state.read(cx).palette_open {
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

        shell_div
    }
}

fn render_right_placeholder(state: &AppState, palette: &crate::theme::ThemePalette) -> AnyElement {
    let heading = if state.editing_prd {
        format!("PRD Editor · {}", state.selected_prd_id)
    } else if let Some(task_id) = &state.selected_task_id {
        format!("Selected Task · {task_id}")
    } else {
        "Select a task or PRD".to_string()
    };

    let subtitle = state
        .active_prd
        .as_ref()
        .map(|p| format!("PRD {} (v{}, {})", p.title, p.revision, p.status))
        .unwrap_or_else(|| "Right Pane cockpit mounts in T010".to_string());

    div()
        .id("right-pane-placeholder")
        .size_full()
        .flex()
        .flex_col()
        .justify_between()
        .p(px(state.design.spacing.lg))
        .bg(palette.bg_pane)
        .child(
            div()
                .flex()
                .flex_col()
                .gap(px(state.design.spacing.sm))
                .child(
                    div()
                        .text_size(px(state.design.typography.lg))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.ink_primary)
                        .child(heading),
                )
                .child(
                    div()
                        .text_size(px(state.design.typography.base))
                        .text_color(palette.ink_secondary)
                        .child(subtitle),
                ),
        )
        .child(
            div()
                .p(px(state.design.spacing.sm))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.border_subtle)
                .bg(palette.bg_card)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_muted)
                .child(
                    state
                        .last_error
                        .clone()
                        .unwrap_or_else(|| "Ready for T010 Right Pane Word Processor + Review Cockpit".to_string()),
                ),
        )
        .into_any_element()
}

pub fn register_keybindings(cx: &mut App) {
    cx.bind_keys([
        KeyBinding::new("j", NextTask, Some(WORKBENCH_KEY_CONTEXT)),
        KeyBinding::new("k", PrevTask, Some(WORKBENCH_KEY_CONTEXT)),
        KeyBinding::new("cmd-k", TogglePalette, None),
        KeyBinding::new("ctrl-k", TogglePalette, None),
        KeyBinding::new("escape", ClosePalette, Some(PALETTE_KEY_CONTEXT)),
        KeyBinding::new("up", PaletteUp, Some(PALETTE_KEY_CONTEXT)),
        KeyBinding::new("down", PaletteDown, Some(PALETTE_KEY_CONTEXT)),
        KeyBinding::new("enter", PaletteConfirm, Some(PALETTE_KEY_CONTEXT)),
        KeyBinding::new("cmd-shift-t", ToggleTheme, Some(WORKBENCH_KEY_CONTEXT)),
        KeyBinding::new("ctrl-shift-t", ToggleTheme, Some(WORKBENCH_KEY_CONTEXT)),
        KeyBinding::new("cmd-\\", ToggleRail, Some(WORKBENCH_KEY_CONTEXT)),
        KeyBinding::new("ctrl-\\", ToggleRail, Some(WORKBENCH_KEY_CONTEXT)),
        KeyBinding::new("1", ViewStages, Some(WORKBENCH_KEY_CONTEXT)),
        KeyBinding::new("2", ViewColumns, Some(WORKBENCH_KEY_CONTEXT)),
        KeyBinding::new("3", ViewGraph, Some(WORKBENCH_KEY_CONTEXT)),
        KeyBinding::new("cmd-r", RefreshState, Some(WORKBENCH_KEY_CONTEXT)),
        KeyBinding::new("ctrl-r", RefreshState, Some(WORKBENCH_KEY_CONTEXT)),
        KeyBinding::new("cmd-q", Quit, None),
    ]);
}

pub fn open_workbench(cx: &mut App, config: DesktopLaunchConfig) {
    register_keybindings(cx);
    let design = DesignSystem::from_embedded().expect("embedded design tokens valid");
    let bridge = Arc::new(
        AnvilRuntimeBridge::start(config.to_client_config())
            .expect("validated anvil-web endpoint configuration"),
    );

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
            let view = cx.new(|cx| WorkbenchShell::new(design, Some(bridge), cx));
            let focus = view.read(cx).focus_handle(cx);
            window.focus(&focus, cx);
            view
        },
    )
    .expect("open Anvil desktop window");

    cx.activate(true);
}
