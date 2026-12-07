//! macOS menu bar pending-review model and deduplicated `needs_review` native notifications.

use crate::{OpenInbox, RefreshState, ToggleTheme};
use anvil_client::InboxResponseV2;
use gpui::{App, Menu, MenuItem};
use std::collections::{HashSet, VecDeque};
use std::sync::{Arc, Mutex};

const MAX_NOTIFIED_KEYS: usize = 1024;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PendingReviewMenuItem {
    pub repository_id: String,
    pub repository_label: String,
    pub prd_id: String,
    pub task_id: String,
    pub title: String,
    pub revision: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct PendingReviewMenuModel {
    pub pending_count: u64,
    pub decision_count: u64,
    pub items: Vec<PendingReviewMenuItem>,
}

impl PendingReviewMenuModel {
    pub fn from_inbox(inbox: &InboxResponseV2) -> Self {
        let items = inbox
            .tasks
            .iter()
            .map(|t| PendingReviewMenuItem {
                repository_id: t.repository_id.clone(),
                repository_label: t.repository_label.clone(),
                prd_id: t.prd_id.clone(),
                task_id: t.task_id.clone(),
                title: t.title.clone(),
                revision: t.revision,
            })
            .collect();
        Self {
            pending_count: inbox.summary.needs_review_count,
            decision_count: inbox.summary.decision_count,
            items,
        }
    }

    pub fn menu_bar_title(&self) -> String {
        let total = self.pending_count.saturating_add(self.decision_count);
        if total == 0 {
            "Anvil (0)".to_string()
        } else {
            format!("Anvil ({total})")
        }
    }
}

pub fn build_app_menus(model: &PendingReviewMenuModel) -> Vec<Menu> {
    let mut review_items = vec![
        MenuItem::action(
            format!(
                "Open Review Inbox ({} pending · {} decisions)",
                model.pending_count, model.decision_count
            ),
            OpenInbox,
        ),
        MenuItem::action("Refresh Canonical State", RefreshState),
        MenuItem::action("Switch Theme (Forge Dark / Drafting Table)", ToggleTheme),
        MenuItem::separator(),
    ];
    for item in model.items.iter().take(8) {
        review_items.push(MenuItem::action(
            format!(
                "{} / {} v{} — {}",
                item.repository_label, item.task_id, item.revision, item.title
            ),
            OpenInbox,
        ));
    }

    vec![
        Menu::new("Anvil").items([
            MenuItem::action("Open Review Inbox", OpenInbox),
            MenuItem::action("Refresh", RefreshState),
        ]),
        Menu::new(model.menu_bar_title()).items(review_items),
    ]
}

/// Synchronize application menus cleanly across macOS menu bar and GPUI test harnesses.
pub fn sync_app_menus(cx: &mut App, model: &PendingReviewMenuModel) {
    cx.set_menus(build_app_menus(model));
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NotificationPayload {
    pub key: (String, String, String, u64),
    pub title: String,
    pub subtitle: String,
    pub body: String,
}

pub trait NotificationBackend: Send + Sync {
    fn send(&self, payload: &NotificationPayload);
}

/// Deterministic in-memory notification recorder used in tests and non-macOS hosts.
#[derive(Debug, Default)]
pub struct RecordingNotificationBackend {
    pub sent: Mutex<Vec<NotificationPayload>>,
}

impl RecordingNotificationBackend {
    pub fn snapshot(&self) -> Vec<NotificationPayload> {
        self.sent.lock().map(|g| g.clone()).unwrap_or_default()
    }
}

impl NotificationBackend for RecordingNotificationBackend {
    fn send(&self, payload: &NotificationPayload) {
        if let Ok(mut guard) = self.sent.lock() {
            guard.push(payload.clone());
        }
    }
}

pub const APPLESCRIPT_NOTIFY: &str =
    "on run argv\n  display notification (item 1 of argv) with title (item 2 of argv) subtitle (item 3 of argv)\nend run";

/// Build the argv vector for `/usr/bin/osascript` with explicit `--` end-of-options separator.
pub fn build_osascript_args(payload: &NotificationPayload) -> [String; 6] {
    [
        "-e".to_string(),
        APPLESCRIPT_NOTIFY.to_string(),
        "--".to_string(),
        sanitize_notification_text(&payload.body),
        sanitize_notification_text(&payload.title),
        sanitize_notification_text(&payload.subtitle),
    ]
}

/// macOS native notification dispatcher via argument-vector `osascript` (zero shell interpolation).
#[derive(Debug, Default)]
pub struct OsNotificationBackend;

impl OsNotificationBackend {
    #[cfg(target_os = "macos")]
    fn dispatch_macos(payload: &NotificationPayload) {
        let args = build_osascript_args(payload);
        let _ = std::thread::Builder::new()
            .name("anvil-macos-notify".to_string())
            .spawn(move || {
                let _ = std::process::Command::new("/usr/bin/osascript")
                    .args(args.iter().map(String::as_str))
                    .stdout(std::process::Stdio::null())
                    .stderr(std::process::Stdio::null())
                    .status();
            });
    }
}

impl NotificationBackend for OsNotificationBackend {
    fn send(&self, payload: &NotificationPayload) {
        #[cfg(target_os = "macos")]
        Self::dispatch_macos(payload);
        #[cfg(not(target_os = "macos"))]
        let _ = payload;
    }
}

pub fn sanitize_notification_text(raw: &str) -> String {
    raw.chars()
        .filter(|ch| !ch.is_control() || *ch == ' ')
        .take(240)
        .collect()
}

/// Deduplicates `needs_review` notifications across SSE reconnects and periodic refreshes.
pub struct NotificationDispatcher {
    seen: HashSet<(String, String, String, u64)>,
    order: VecDeque<(String, String, String, u64)>,
    backend: Arc<dyn NotificationBackend>,
}

impl NotificationDispatcher {
    pub fn with_backend(backend: Arc<dyn NotificationBackend>) -> Self {
        Self {
            seen: HashSet::new(),
            order: VecDeque::new(),
            backend,
        }
    }

    pub fn os_default() -> Self {
        Self::with_backend(Arc::new(OsNotificationBackend))
    }

    /// Emit notifications for unseen `(repository_id, prd_id, task_id, revision)` items only.
    pub fn notify_unseen(&mut self, inbox: &InboxResponseV2) -> Vec<NotificationPayload> {
        let mut emitted = Vec::new();
        for item in &inbox.tasks {
            let key = (
                item.repository_id.clone(),
                item.prd_id.clone(),
                item.task_id.clone(),
                item.revision,
            );
            if self.seen.contains(&key) {
                continue;
            }
            if self.seen.len() >= MAX_NOTIFIED_KEYS
                && let Some(oldest) = self.order.pop_front()
            {
                self.seen.remove(&oldest);
            }
            self.seen.insert(key.clone());
            self.order.push_back(key.clone());

            let payload = NotificationPayload {
                key,
                title: "Anvil Review Required".to_string(),
                subtitle: format!(
                    "{} · {}/{} (v{})",
                    item.repository_label, item.prd_id, item.task_id, item.revision
                ),
                body: sanitize_notification_text(&item.title),
            };
            self.backend.send(&payload);
            emitted.push(payload);
        }
        emitted
    }
}
