use anvil_client::{AnvilClientConfig, HostLogSourceV2, PrdActionKind, ScoreJobStateV2, TaskActionKind};
use anvil_desktop::cas_modal::{CasModalState, CasPreviewTarget};
use anvil_desktop::editor::DraftStore;
use anvil_desktop::hosts::{HostProfile, HostProfileStore, WorkbenchHostsFile};
use anvil_desktop::macos::{NotificationDispatcher, RecordingNotificationBackend};
use anvil_desktop::runtime::{AnvilRuntimeBridge, RuntimeCommand};
use anvil_desktop::state::{ActiveLens, AppState, ConnectionStatus, LeftViewMode};
use anvil_desktop::theme::{DesignSystem, ThemeId};
use anvil_desktop::{
    ExitEditor, WorkbenchShell, legal_task_actions, register_keybindings,
};
use gpui::{Entity, TestAppContext, VisualContext};
use serde_json::Value;
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::Arc;
use std::time::{Duration, Instant};

struct FixtureServerGuard {
    base_url: String,
    child: Child,
}

impl FixtureServerGuard {
    fn spawn() -> Self {
        let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let repo_root = manifest_dir
            .join("../../../..")
            .canonicalize()
            .expect("canonicalize anvil repo root");
        let fixture_script = repo_root.join("apps/web/e2e/fixture_server.py");
        assert!(
            fixture_script.is_file(),
            "missing fixture_server.py at {}",
            fixture_script.display()
        );

        let venv_py = repo_root.join("bin/.venv/bin/python3");
        let mut cmd = if venv_py.is_file() {
            let mut c = Command::new(&venv_py);
            c.arg(&fixture_script).arg("--port").arg("0");
            c
        } else {
            let uv_bin = find_uv_executable().unwrap_or_else(|| PathBuf::from("uv"));
            let mut c = Command::new(uv_bin);
            c.arg("run")
                .arg("--quiet")
                .arg("--project")
                .arg(repo_root.join("bin"))
                .arg("python3")
                .arg(&fixture_script)
                .arg("--port")
                .arg("0");
            c
        };

        cmd.current_dir(&repo_root)
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit());

        let mut child = cmd.spawn().expect("spawn fixture_server.py");
        let stdout = child.stdout.take().expect("capture fixture stdout");
        let mut reader = BufReader::new(stdout);
        let mut line = String::new();
        let deadline = Instant::now() + Duration::from_secs(30);
        let base_url = loop {
            line.clear();
            let n = reader.read_line(&mut line).expect("read fixture line");
            assert!(n > 0, "fixture_server.py exited before ANVIL_E2E_READY");
            if let Some(rest) = line.trim().strip_prefix("ANVIL_E2E_READY ") {
                let v: Value = serde_json::from_str(rest).expect("parse ready JSON");
                break v["base_url"]
                    .as_str()
                    .expect("base_url string")
                    .to_string();
            }
            assert!(
                Instant::now() < deadline,
                "timed out waiting for fixture_server.py readiness"
            );
        };

        // Drain stdout in background so server print statements never block pipe
        std::thread::spawn(move || {
            let mut sink = String::new();
            while reader.read_line(&mut sink).unwrap_or(0) > 0 {
                sink.clear();
            }
        });

        Self { base_url, child }
    }
}

impl Drop for FixtureServerGuard {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn find_uv_executable() -> Option<PathBuf> {
    if let Some(home) = std::env::var_os("HOME") {
        let local_uv = Path::new(&home).join(".local/bin/uv");
        if local_uv.is_file() {
            return Some(local_uv);
        }
    }
    for candidate in ["/opt/homebrew/bin/uv", "/usr/local/bin/uv", "/usr/bin/uv"] {
        let p = Path::new(candidate);
        if p.is_file() {
            return Some(p.to_path_buf());
        }
    }
    None
}

async fn pump_until<F>(
    cx: &mut TestAppContext,
    shell_entity: &Entity<WorkbenchShell>,
    bridge: &AnvilRuntimeBridge,
    timeout: Duration,
    label: &str,
    mut predicate: F,
) where
    F: FnMut(&AppState) -> bool,
{
    let start = Instant::now();
    let executor = cx.background_executor.clone();
    while start.elapsed() < timeout {
        executor.timer(Duration::from_millis(25)).await;
        cx.update(|app| {
            shell_entity.update(app, |shell, cx| {
                while let Ok(ev) = bridge.events_rx.try_recv() {
                    shell.handle_runtime_event(ev, cx);
                }
            });
        });
        cx.run_until_parked();
        let matched = cx.read(|app| {
            let state = shell_entity.read(app).state.read(app);
            predicate(state)
        });
        if matched {
            return;
        }
    }
    let snapshot_diag = cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        format!(
            "repo={:?} prd={} task={:?} view={:?} editing_prd={} error={:?} notice={:?}",
            s.selected_repo_id,
            s.selected_prd_id,
            s.selected_task_id,
            s.left_view,
            s.editing_prd,
            s.last_error,
            s.status_notice
        )
    });
    panic!("timed out waiting for '{label}': {snapshot_diag}");
}

#[gpui::test]
async fn desktop_live_user_journeys_end_to_end(cx: &mut TestAppContext) {
    let fixture = FixtureServerGuard::spawn();
    let bridge = Arc::new(
        AnvilRuntimeBridge::start(AnvilClientConfig::local(&fixture.base_url))
            .expect("start desktop runtime bridge"),
    );
    let design = DesignSystem::from_embedded().expect("embedded tokens");
    let recorder = Arc::new(RecordingNotificationBackend::default());
    let notifier = NotificationDispatcher::with_backend(recorder.clone());

    cx.update(register_keybindings);
    let bridge_for_view = bridge.clone();
    let (shell_entity, window_cx) = cx.add_window_view(|window, cx| {
        let view = WorkbenchShell::with_bridge_manual_pump(design, bridge_for_view, notifier, cx);
        let focus = gpui::Focusable::focus_handle(&view, cx);
        window.focus(&focus, cx);
        view
    });
    let window = window_cx.window_handle();

    // J01: Initial catalog + live SSE + snapshot + T001 inspection + 2 enrolled repositories
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(12),
        "initial catalog, connected SSE, snapshot, and T001 inspection",
        |s| {
            matches!(s.connection_status, ConnectionStatus::Connected)
                && s.catalog
                    .as_ref()
                    .is_some_and(|c| c.repositories.len() == 2)
                && s.snapshot.is_some()
                && s.active_inspection
                    .as_ref()
                    .is_some_and(|i| i.task_id == "T001")
        },
    )
    .await;

    let (alpha_id, beta_id) = cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        let repos = &s.catalog.as_ref().unwrap().repositories;
        let alpha = repos
            .iter()
            .find(|r| r.label == "Alpha App")
            .unwrap()
            .id
            .clone();
        let beta = repos
            .iter()
            .find(|r| r.label == "Beta Service")
            .unwrap()
            .id
            .clone();
        // Native macOS notification deduplication recorded unseen needs_review T001
        assert_eq!(recorder.snapshot().len(), 1);
        (alpha, beta)
    });

    // J01b: Repository dropdown toggle & switching Alpha <-> Beta
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.toggle_repo_dropdown(cx);
            assert!(shell.state.read(cx).repo_dropdown_open);
            shell.select_repo(beta_id.clone(), cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "switched snapshot to Beta Service",
        |s| {
            !s.repo_dropdown_open
                && s.selected_repo_id.as_deref() == Some(beta_id.as_str())
                && s.snapshot
                    .as_ref()
                    .is_some_and(|sn| sn.repository.label == "Beta Service")
                && s.tasks_for_active_prd()
                    .iter()
                    .any(|t| t.title == "Implement health check handler")
        },
    )
    .await;

    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.select_repo(alpha_id.clone(), cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "switched snapshot back to Alpha App",
        |s| {
            s.selected_repo_id.as_deref() == Some(alpha_id.as_str())
                && s.active_inspection
                    .as_ref()
                    .is_some_and(|i| i.task_id == "T001")
        },
    )
    .await;

    // J02: Lens switching (Inbox -> Bundles -> Frontier -> Workspace)
    for lens in [
        ActiveLens::Inbox,
        ActiveLens::Bundles,
        ActiveLens::Frontier,
        ActiveLens::Workspace,
    ] {
        cx.update(|app| {
            shell_entity.update(app, |shell, cx| shell.switch_lens(lens, cx));
        });
        pump_until(
            cx,
            &shell_entity,
            &bridge,
            Duration::from_secs(5),
            "lens switch settled",
            |s| s.active_lens == lens,
        )
        .await;
    }

    // J03a: Legal-only action bar for T001 (needs_review) omits claim/start/ready & locks edits
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(!s.active_task_editable());
        let kinds: Vec<TaskActionKind> = legal_task_actions(s)
            .into_iter()
            .map(|(_, k, _)| k)
            .collect();
        assert!(kinds.contains(&TaskActionKind::Approve));
        assert!(kinds.contains(&TaskActionKind::Reject));
        assert!(kinds.contains(&TaskActionKind::Close));
        assert!(!kinds.contains(&TaskActionKind::Claim));
        assert!(!kinds.contains(&TaskActionKind::Start));
        assert!(!kinds.contains(&TaskActionKind::Ready));
    });

    // J03b: Inline Task Word Processor on ready task T004 -> save CAS v1 -> v2
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.select_task("T004".into(), cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "T004 inspection loaded editable",
        |s| {
            s.active_inspection
                .as_ref()
                .is_some_and(|i| i.task_id == "T004" && i.revision == 1 && i.editable)
                && s.task_draft.as_ref().is_some_and(|d| d.task_id == "T004")
        },
    )
    .await;

    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.state.update(cx, |s, _| {
                if let Some(d) = &mut s.task_draft {
                    d.title = "Document public math API (desktop e2e)".to_string();
                    d.note = "Desktop GPUI E2E revision".to_string();
                    d.dirty = true;
                }
            });
            shell.save_active_draft(cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "T004 revised to v2",
        |s| {
            !s.save_in_flight
                && s.active_inspection
                    .as_ref()
                    .is_some_and(|i| i.task_id == "T004" && i.revision == 2)
                && s.tasks_for_active_prd()
                    .iter()
                    .any(|t| t.task_id == "T004" && t.title == "Document public math API (desktop e2e)")
        },
    )
    .await;

    // J04: Mutating Review Transition on T001 (needs_review -> Request changes / Reject -> drafted)
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.select_task("T001".into(), cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "T001 inspection loaded before reject",
        |s| {
            s.active_inspection
                .as_ref()
                .is_some_and(|i| i.task_id == "T001")
        },
    )
    .await;

    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.open_task_action_preview(TaskActionKind::Reject, cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "T001 reject preview modal ready",
        |s| matches!(s.cas_modal, Some(CasModalState::Ready(_))),
    )
    .await;

    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.state.update(cx, |s, _| {
                if let Some(CasModalState::Ready(ready)) = &mut s.cas_modal {
                    ready.reason = "Add negative input edge case".to_string();
                }
            });
            shell.confirm_cas_modal(cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "T001 transitioned to drafted",
        |s| {
            s.cas_modal.is_none()
                && s.tasks_for_active_prd()
                    .iter()
                    .any(|t| t.task_id == "T001" && t.status == "drafted")
        },
    )
    .await;

    // J05 & J06: Board View, Expand Board <-> Collapse Board + Escape, & Board Transition on T003 (Backlog)
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.toggle_board_expanded(cx);
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert_eq!(s.left_view, LeftViewMode::Columns);
        assert!(s.board_expanded);
    });
    cx.dispatch_action(window, ExitEditor);
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(!s.board_expanded);
    });

    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.select_task("T003".into(), cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "T003 inspection loaded before Backlog move",
        |s| {
            s.active_inspection
                .as_ref()
                .is_some_and(|i| i.task_id == "T003")
        },
    )
    .await;
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.open_task_action_preview(TaskActionKind::Backlog, cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "T003 backlog preview ready",
        |s| matches!(s.cas_modal, Some(CasModalState::Ready(_))),
    )
    .await;
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.confirm_cas_modal(cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "T003 moved to drafted/backlog",
        |s| {
            s.cas_modal.is_none()
                && s.tasks_for_active_prd()
                    .iter()
                    .any(|t| t.task_id == "T003" && t.status == "drafted")
        },
    )
    .await;

    // J07: Dependencies DAG multi-layer computation (T003 depends on T001)
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.switch_view(LeftViewMode::Graph, cx));
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        let layers = s.dependency_layers();
        assert!(layers.len() >= 2, "expected >=2 DAG layers for T003->T001");
        assert!(layers[0].tasks.iter().any(|t| t.task_id == "T001"));
        assert!(layers[1].tasks.iter().any(|t| t.task_id == "T003"));
    });

    // J08: PRD Word Processor & Decision Resolution on mobile-companion PRD
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.select_prd("mobile-companion".into(), cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "mobile-companion PRD loaded",
        |s| {
            s.active_prd
                .as_ref()
                .is_some_and(|p| p.prd_id == "mobile-companion" && !p.decisions.is_empty())
        },
    )
    .await;

    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.open_prd_editor(cx);
            shell.focus_decision_input("OQ001".into(), cx);
            shell.state.update(cx, |s, _| {
                s.decision_inputs.insert(
                    (alpha_id.clone(), "mobile-companion".into(), "OQ001".into()),
                    "Persist history in ~/.anvil/history".into(),
                );
            });
            shell.open_prd_action_preview(
                PrdActionKind::ResolveDecision,
                Some("OQ001".into()),
                cx,
            );
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "OQ001 resolve preview modal ready",
        |s| matches!(s.cas_modal, Some(CasModalState::Ready(_))),
    )
    .await;
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.confirm_cas_modal(cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "OQ001 resolved on live PRD",
        |s| {
            s.cas_modal.is_none()
                && s.active_prd
                    .as_ref()
                    .is_some_and(|p| p.prd_id == "mobile-companion" && !p.decisions.iter().any(|d| d.id == "OQ001"))
        },
    )
    .await;

    // J09: Theme toggle works cleanly without errors
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.toggle_theme(cx));
    });
    cx.read(|app| {
        assert_eq!(
            shell_entity.read(app).state.read(app).theme,
            ThemeId::DraftingTable
        );
    });

    // J10: Create Named PRD -> Revise -> Parse/Review/Approve -> Plan -> Score (Deterministic) -> Promote Ready
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.open_prd_create_modal(cx);
            shell.state.update(cx, |s, _| {
                s.prd_create_modal.prd_id = "payments-v2".into();
                s.prd_create_modal.title = "Payments V2".into();
                s.prd_create_modal.summary = "Ledger settlement module".into();
            });
            shell.request_prd_create_preview(cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "payments-v2 create preview modal ready",
        |s| matches!(&s.cas_modal, Some(CasModalState::Ready(r)) if matches!(r.target, CasPreviewTarget::PrdCreate { .. })),
    )
    .await;
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.confirm_cas_modal(cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "payments-v2 PRD created and active",
        |s| {
            s.cas_modal.is_none()
                && s.selected_prd_id == "payments-v2"
                && s.active_prd.as_ref().is_some_and(|p| p.prd_id == "payments-v2")
        },
    )
    .await;

    // Revise payments-v2 markdown with F001 + T001, then Parse -> Review -> Approve -> Plan -> Score -> Promote Ready
    let payments_md = "\
# Project: Payments V2

## Summary
Ledger settlement module.

## Goals
- Provide deterministic ledger checks.

## Requirements
- R001: Verify ledger balances cleanly.

## Features
### F001: Ledger Core
**Requirements:** R001

## Tasks
### T001: Implement balance check
**Feature:** F001
**Priority:** high
**Likely files:** src/math_ops.py

Check ledger balances cleanly.

**Acceptance criteria:**
- Returns accurate balance

**Verification:**
- `python3 -m unittest discover -s tests`
";
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.state.update(cx, |s, _| {
                if let Some(pd) = &mut s.prd_draft {
                    pd.markdown = payments_md.to_string();
                    pd.dirty = true;
                }
            });
            shell.save_active_draft(cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "payments-v2 markdown saved",
        |s| {
            !s.save_in_flight
                && s.active_prd
                    .as_ref()
                    .is_some_and(|p| p.prd_id == "payments-v2" && p.revision >= 2)
        },
    )
    .await;

    for action in [PrdActionKind::Review, PrdActionKind::Approve] {
        cx.update(|app| {
            shell_entity.update(app, |shell, cx| {
                shell.open_prd_action_preview(action, None, cx);
            });
        });
        pump_until(
            cx,
            &shell_entity,
            &bridge,
            Duration::from_secs(10),
            "PRD action preview ready",
            |s| matches!(&s.cas_modal, Some(CasModalState::Ready(r)) if matches!(r.target, CasPreviewTarget::PrdAction { .. })),
        )
        .await;
        cx.update(|app| {
            shell_entity.update(app, |shell, cx| shell.confirm_cas_modal(cx));
        });
        pump_until(
            cx,
            &shell_entity,
            &bridge,
            Duration::from_secs(10),
            "PRD action confirmed",
            |s| s.cas_modal.is_none() && s.last_error.is_none(),
        )
        .await;
    }

    // Plan payments-v2
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.request_plan_preview(cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "plan preview ready",
        |s| matches!(&s.cas_modal, Some(CasModalState::Ready(r)) if matches!(r.target, CasPreviewTarget::Plan { .. })),
    )
    .await;
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.confirm_cas_modal(cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "payments-v2 planned T001 drafted",
        |s| {
            s.cas_modal.is_none()
                && s.last_error.is_none()
                && s.tasks_for_active_prd()
                    .iter()
                    .any(|t| t.task_id == "T001" && t.status == "drafted")
        },
    )
    .await;

    // Score payments-v2 deterministically -> queued 202 -> Succeeded
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.open_score_modal(cx);
            shell.set_score_mode(false, None, cx);
            shell.request_score_preview(cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "score preview ready",
        |s| matches!(&s.cas_modal, Some(CasModalState::Ready(r)) if matches!(r.target, CasPreviewTarget::Score { .. })),
    )
    .await;
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.confirm_cas_modal(cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(15),
        "deterministic score job completed",
        |s| {
            s.cas_modal.is_none()
                && s.last_error.is_none()
                && s.active_score_job
                    .as_ref()
                    .is_some_and(|j| j.state == ScoreJobStateV2::Succeeded && j.scored_count >= 1)
        },
    )
    .await;

    // Promote Ready (review-tasks) on payments-v2
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.request_review_tasks_preview(cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "promote ready preview ready",
        |s| matches!(&s.cas_modal, Some(CasModalState::Ready(r)) if matches!(r.target, CasPreviewTarget::ReviewTasks { .. })),
    )
    .await;
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.confirm_cas_modal(cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "payments-v2 T001 promoted to ready",
        |s| {
            s.cas_modal.is_none()
                && s.last_error.is_none()
                && s.tasks_for_active_prd()
                    .iter()
                    .any(|t| t.task_id == "T001" && t.status == "ready")
        },
    )
    .await;

    // J11: Bundles lens Create Bundle B:001 on payments-v2 ready task T001 -> Checkpoint Bundle
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.switch_lens(ActiveLens::Bundles, cx);
            shell.open_bundle_create_modal(cx);
            shell.state.update(cx, |s, _| {
                s.bundle_create_modal.bundle_id = "B:001".into();
                s.bundle_create_modal.selected_task_ids.clear();
                s.bundle_create_modal.selected_task_ids.insert("T001".into());
            });
            shell.request_bundle_create_preview(cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "bundle create preview ready",
        |s| matches!(&s.cas_modal, Some(CasModalState::Ready(r)) if matches!(r.target, CasPreviewTarget::BundleCreate { .. })),
    )
    .await;
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.confirm_cas_modal(cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "bundle B:001 created",
        |s| {
            s.cas_modal.is_none()
                && s.last_error.is_none()
                && s.bundles.as_ref().is_some_and(|b| {
                    b.plans.iter().any(|p| {
                        p.get("bundle_id")
                            .or_else(|| p.get("id"))
                            .and_then(|v| v.as_str())
                            == Some("B:001")
                    })
                })
        },
    )
    .await;

    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.open_bundle_checkpoint_modal("B:001".into(), cx);
            shell.state.update(cx, |s, _| {
                s.bundle_checkpoint_modal.commit_sha = "abcdef123456".into();
                s.bundle_checkpoint_modal.pr_url = "https://example.test/pr/1".into();
            });
            shell.request_bundle_checkpoint_preview(cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "bundle checkpoint preview ready",
        |s| matches!(&s.cas_modal, Some(CasModalState::Ready(r)) if matches!(r.target, CasPreviewTarget::BundleCheckpoint { .. })),
    )
    .await;
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.confirm_cas_modal(cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "bundle B:001 checkpointed",
        |s| {
            s.cas_modal.is_none()
                && s.last_error.is_none()
                && s.status_notice
                    .as_deref()
                    .is_some_and(|n| n.contains("Checkpointed bundle B:001"))
        },
    )
    .await;

    bridge.send(RuntimeCommand::Shutdown);
}

#[gpui::test]
async fn desktop_dual_host_diagnostics_and_isolation_e2e(cx: &mut TestAppContext) {
    let host_a = FixtureServerGuard::spawn();
    let host_b = FixtureServerGuard::spawn();

    let tmp_dir = std::env::temp_dir().join(format!(
        "anvil-desktop-dual-host-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0)
    ));
    std::fs::create_dir_all(&tmp_dir).expect("create temp host dir");
    let hosts_path = tmp_dir.join("config").join("anvil").join("workbench-hosts.json");
    let host_store = HostProfileStore::new(&hosts_path).expect("create host profile store");
    let profile_a = HostProfile::new("host-a", "Fixture Host A", &host_a.base_url, None).unwrap();
    let profile_b = HostProfile::new("host-b", "Fixture Host B", &host_b.base_url, None).unwrap();
    host_store
        .save(&WorkbenchHostsFile {
            schema_version: 1,
            active_host_id: Some("host-a".to_string()),
            hosts: vec![profile_a, profile_b],
        })
        .expect("save host profiles");

    let bridge = Arc::new(
        AnvilRuntimeBridge::start_with_drafts(
            AnvilClientConfig::local(&host_a.base_url),
            DraftStore::new(tmp_dir.join("drafts")),
        )
        .expect("start desktop runtime bridge on host A"),
    );

    let design = DesignSystem::from_embedded().expect("valid embedded design tokens");
    let recorder = Arc::new(RecordingNotificationBackend::default());
    let notifier = NotificationDispatcher::with_backend(recorder);
    cx.update(register_keybindings);

    let bridge_view = Arc::clone(&bridge);
    let store_view = host_store.clone();
    let (shell_entity, _window) = cx.add_window_view(|window, cx| {
        let view = WorkbenchShell::with_bridge_and_host_store_manual_pump(
            design,
            bridge_view,
            notifier,
            Some(store_view),
            cx,
        );
        let focus = gpui::Focusable::focus_handle(&view, cx);
        window.focus(&focus, cx);
        view
    });

    // 1. Host A bootstraps catalog + host_diagnostics (schema 28, 2 repos, read_write).
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(12),
        "Host A catalog & diagnostics loaded",
        |s| {
            s.catalog.is_some()
                && s.selected_repo_id.is_some()
                && s.host_diagnostics.is_some()
                && s.last_error.is_none()
        },
    )
    .await;

    let alpha_a_id = cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        let diag = s.host_diagnostics.as_ref().unwrap();
        assert_eq!(diag.schema_version, 28);
        assert_eq!(diag.enrolled_repositories, 2);
        assert!(diag.write_policy.allow_writes);
        s.selected_repo_id.clone().unwrap()
    });

    // Mutate Host A (create named PRD host-a-only & set auto_expand_threshold=2) to generate distinct state & controller logs.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.open_prd_create_modal(cx);
            shell.state.update(cx, |s, _| {
                s.prd_create_modal.prd_id = "host-a-only".into();
                s.prd_create_modal.title = "Host A Only PRD".into();
            });
            shell.request_prd_create_preview(cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "host-a-only PRD preview ready",
        |s| matches!(&s.cas_modal, Some(CasModalState::Ready(r)) if matches!(r.target, CasPreviewTarget::PrdCreate { .. })),
    )
    .await;
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.confirm_cas_modal(cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "host-a-only PRD created on Host A",
        |s| {
            s.cas_modal.is_none()
                && s.prds_in_snapshot().iter().any(|p| p.prd_id == "host-a-only")
                && s.active_prd
                    .as_ref()
                    .is_some_and(|p| p.prd_id == "host-a-only")
                && s.prd_draft.is_some()
                && s.last_error.is_none()
        },
    )
    .await;

    // Save a revision on host-a-only so events.jsonl records target=prd:host-a-only, then run a deterministic Score job on default PRD.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.state.update(cx, |s, _| {
                if let Some(pd) = &mut s.prd_draft {
                    pd.markdown.push_str("\n## Host Marker\n- Host A log marker.\n");
                    pd.dirty = true;
                }
            });
            shell.save_active_draft(cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "host-a-only PRD revised",
        |s| {
            !s.save_in_flight
                && s.active_prd
                    .as_ref()
                    .is_some_and(|p| p.prd_id == "host-a-only" && p.revision >= 2)
        },
    )
    .await;

    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.select_prd("default".into(), cx);
            shell.open_score_modal(cx);
            shell.set_score_mode(false, None, cx);
            shell.request_score_preview(cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "Host A score preview ready",
        |s| matches!(&s.cas_modal, Some(CasModalState::Ready(r)) if matches!(r.target, CasPreviewTarget::Score { .. })),
    )
    .await;
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.confirm_cas_modal(cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(15),
        "Host A deterministic score job succeeded",
        |s| {
            s.cas_modal.is_none()
                && s.active_score_job
                    .as_ref()
                    .is_some_and(|j| j.state == ScoreJobStateV2::Succeeded)
        },
    )
    .await;

    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.open_settings_modal(cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "Host A settings loaded",
        |s| s.settings.is_open && !s.settings.loading && s.settings.settings.is_some(),
    )
    .await;
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.set_settings_auto_expand_threshold(2, cx);
            shell.preview_settings_update(cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "Host A settings preview ready",
        |s| s.settings.pending_preview.is_some(),
    )
    .await;
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.confirm_settings_update(cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "Host A settings confirmed (threshold=2)",
        |s| {
            !s.settings.busy
                && s.settings.pending_preview.is_none()
                && s.settings
                    .settings
                    .as_ref()
                    .is_some_and(|cfg| cfg.auto_expand_threshold == 2)
        },
    )
    .await;
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.close_settings_modal(cx);
            shell.open_host_diagnostics(cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "Host A logs include host-a-only activity and score_job entry",
        |s| {
            s.active_lens == ActiveLens::Host
                && !s.host_diagnostics_loading
                && s.host_diagnostics.as_ref().is_some_and(|d| {
                    let has_host_a_marker = d.logs.iter().any(|l| {
                        l.message.contains("host-a-only")
                            || l.target
                                .as_deref()
                                .is_some_and(|t| t.contains("host-a-only"))
                    });
                    let has_score_job = d.logs.iter().any(|l| l.source == HostLogSourceV2::ScoreJob);
                    let has_controller = d.logs.iter().any(|l| l.source == HostLogSourceV2::Controller);
                    has_host_a_marker && has_score_job && has_controller
                })
        },
    )
    .await;

    // Exercise log filter in Host Config & Logs lens
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.set_host_log_filter(Some(HostLogSourceV2::Controller), cx);
        });
    });
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert!(
            s.filtered_host_logs()
                .iter()
                .all(|l| l.source == HostLogSourceV2::Controller)
        );
    });

    // 2. Switch to Host B -> zero cross-contamination of repos, settings, PRDs, or logs.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.switch_to_host("host-b".to_string(), cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(15),
        "Host B catalog & diagnostics loaded cleanly",
        |s| {
            !s.pending_host_switch
                && s.catalog.is_some()
                && s.snapshot.is_some()
                && s.host_diagnostics.is_some()
                && s.selected_repo_id.as_deref() != Some(alpha_a_id.as_str())
                && s.last_error.is_none()
        },
    )
    .await;

    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert_eq!(s.host_switcher.active_host_id.as_deref(), Some("host-b"));
        assert!(!s.prds_in_snapshot().iter().any(|p| p.prd_id == "host-a-only"));
        let diag_b = s.host_diagnostics.as_ref().unwrap();
        assert_eq!(diag_b.enrolled_repositories, 2);
        assert_eq!(diag_b.schema_version, 28);
        assert!(
            !diag_b.logs.iter().any(|l| {
                l.source == HostLogSourceV2::ScoreJob
                    || l.message.contains("host-a-only")
                    || l.target
                        .as_deref()
                        .is_some_and(|t| t.contains("host-a-only"))
            }),
            "Host B logs must not contain Host A score_job or host-a-only activity"
        );
    });

    cx.update(|app| {
        shell_entity.update(app, |shell, cx| shell.open_settings_modal(cx));
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(10),
        "Host B untouched settings loaded",
        |s| s.settings.is_open && !s.settings.loading && s.settings.settings.is_some(),
    )
    .await;
    cx.read(|app| {
        let s = shell_entity.read(app).state.read(app);
        assert_eq!(
            s.settings.settings.as_ref().unwrap().auto_expand_threshold,
            4
        );
    });

    // 3. Switch back to Host A -> Host A PRDs, settings (threshold=2), and logs return cleanly.
    cx.update(|app| {
        shell_entity.update(app, |shell, cx| {
            shell.close_settings_modal(cx);
            shell.switch_to_host("host-a".to_string(), cx);
        });
    });
    pump_until(
        cx,
        &shell_entity,
        &bridge,
        Duration::from_secs(15),
        "Switched back to Host A cleanly",
        |s| {
            !s.pending_host_switch
                && s.selected_repo_id.as_deref() == Some(alpha_a_id.as_str())
                && s.prds_in_snapshot().iter().any(|p| p.prd_id == "host-a-only")
                && s.host_diagnostics.is_some()
                && s.last_error.is_none()
        },
    )
    .await;

    bridge.send(RuntimeCommand::Shutdown);
    drop(bridge);
    let _ = std::fs::remove_dir_all(&tmp_dir);
}
