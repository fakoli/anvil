//! Inline Task & PRD Word Processor with atomic local draft store and CAS Cmd+S save requests.

use crate::state::AppState;
use crate::theme::ThemePalette;
use crate::WorkbenchShell;
use anvil_client::{
    PrdDocumentResponseV2, PrdReviseRequestV2, TaskInspectionResponseV2, TaskPriority,
    TaskReviseRequestV2,
};
use gpui::{
    AnyElement, Context, FontWeight, IntoElement, MouseButton, ParentElement, Styled, div,
    prelude::*, px,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};

/// Upper bound on any single persisted local draft file (`2 MiB`).
pub const MAX_DRAFT_BYTES: usize = 2 * 1024 * 1024;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RightPaneTab {
    Document,
    ReviewEvidence,
    VersionsActivity,
}

impl RightPaneTab {
    pub fn label(self) -> &'static str {
        match self {
            Self::Document => "Document",
            Self::ReviewEvidence => "Review & Evidence",
            Self::VersionsActivity => "Versions & Activity",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EditorFocusField {
    TaskTitle,
    TaskDescription,
    TaskCriteria,
    TaskVerification,
    TaskFiles,
    TaskNote,
    PrdMarkdown,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TaskDraft {
    pub repository_id: String,
    pub prd_id: String,
    pub task_id: String,
    pub base_revision: u64,
    pub base_status: String,
    pub base_updated_at: String,
    pub title: String,
    pub description: String,
    pub priority: TaskPriority,
    pub acceptance_criteria: Vec<String>,
    pub verification_commands: Vec<String>,
    pub likely_files: Vec<String>,
    pub note: String,
    #[serde(default)]
    pub dirty: bool,
}

impl TaskDraft {
    pub fn from_inspection(insp: &TaskInspectionResponseV2) -> Self {
        let title = insp
            .task
            .get("title")
            .and_then(Value::as_str)
            .unwrap_or(&insp.task_id)
            .to_string();
        let description = insp
            .task
            .get("description")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let status = insp
            .task
            .get("status")
            .and_then(Value::as_str)
            .unwrap_or("drafted")
            .to_string();
        let updated_at = insp
            .task
            .get("updated_at")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let priority = parse_priority(
            insp.task
                .get("priority")
                .and_then(Value::as_str)
                .unwrap_or("medium"),
        );

        Self {
            repository_id: insp.repository_id.clone(),
            prd_id: insp.prd_id.clone(),
            task_id: insp.task_id.clone(),
            base_revision: insp.revision,
            base_status: status,
            base_updated_at: updated_at,
            title,
            description,
            priority,
            acceptance_criteria: extract_str_list(&insp.task, "acceptance_criteria"),
            verification_commands: extract_verification_list(&insp.task),
            likely_files: extract_str_list(&insp.task, "likely_files"),
            note: String::new(),
            dirty: false,
        }
    }

    pub fn build_revise_request(&self) -> TaskReviseRequestV2 {
        TaskReviseRequestV2 {
            expected_revision: self.base_revision,
            expected_status: self.base_status.clone(),
            expected_updated_at: self.base_updated_at.clone(),
            title: Some(self.title.clone()),
            description: Some(self.description.clone()),
            priority: Some(self.priority),
            acceptance_criteria: Some(self.acceptance_criteria.clone()),
            verification_commands: Some(self.verification_commands.clone()),
            likely_files: Some(self.likely_files.clone()),
            note: if self.note.trim().is_empty() {
                None
            } else {
                Some(self.note.clone())
            },
        }
    }

    pub fn append_char(&mut self, field: EditorFocusField, ch: char) {
        match field {
            EditorFocusField::TaskTitle => self.title.push(ch),
            EditorFocusField::TaskDescription => self.description.push(ch),
            EditorFocusField::TaskCriteria => push_char_to_list(&mut self.acceptance_criteria, ch),
            EditorFocusField::TaskVerification => {
                push_char_to_list(&mut self.verification_commands, ch)
            }
            EditorFocusField::TaskFiles => push_char_to_list(&mut self.likely_files, ch),
            EditorFocusField::TaskNote => self.note.push(ch),
            EditorFocusField::PrdMarkdown => return,
        }
        self.dirty = true;
    }

    pub fn backspace(&mut self, field: EditorFocusField) {
        match field {
            EditorFocusField::TaskTitle => {
                self.title.pop();
            }
            EditorFocusField::TaskDescription => {
                self.description.pop();
            }
            EditorFocusField::TaskCriteria => pop_char_from_list(&mut self.acceptance_criteria),
            EditorFocusField::TaskVerification => {
                pop_char_from_list(&mut self.verification_commands)
            }
            EditorFocusField::TaskFiles => pop_char_from_list(&mut self.likely_files),
            EditorFocusField::TaskNote => {
                self.note.pop();
            }
            EditorFocusField::PrdMarkdown => return,
        }
        self.dirty = true;
    }

    pub fn cycle_priority(&mut self) {
        self.priority = match self.priority {
            TaskPriority::Low => TaskPriority::Medium,
            TaskPriority::Medium => TaskPriority::High,
            TaskPriority::High => TaskPriority::Critical,
            TaskPriority::Critical => TaskPriority::Low,
        };
        self.dirty = true;
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PrdDraft {
    pub repository_id: String,
    pub prd_id: String,
    pub base_revision: u64,
    pub base_source_digest: Option<String>,
    pub markdown: String,
    #[serde(default)]
    pub dirty: bool,
}

impl PrdDraft {
    pub fn from_document(doc: &PrdDocumentResponseV2) -> Self {
        Self {
            repository_id: doc.repository_id.clone(),
            prd_id: doc.prd_id.clone(),
            base_revision: doc.revision,
            base_source_digest: doc.source_digest.clone(),
            markdown: doc.markdown.clone().unwrap_or_default(),
            dirty: false,
        }
    }

    pub fn build_revise_request(&self) -> PrdReviseRequestV2 {
        PrdReviseRequestV2 {
            expected_revision: self.base_revision,
            expected_source_digest: self.base_source_digest.clone(),
            markdown: self.markdown.clone(),
        }
    }

    pub fn append_char(&mut self, ch: char) {
        self.markdown.push(ch);
        self.dirty = true;
    }

    pub fn backspace(&mut self) {
        self.markdown.pop();
        self.dirty = true;
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DraftKey {
    Task {
        repository_id: String,
        prd_id: String,
        task_id: String,
    },
    Prd {
        repository_id: String,
        prd_id: String,
    },
}

/// Traversal-safe, atomic file-backed local draft buffer executed on the background worker thread.
#[derive(Debug, Clone)]
pub struct DraftStore {
    root: PathBuf,
}

impl DraftStore {
    pub fn new(root: impl Into<PathBuf>) -> Self {
        Self { root: root.into() }
    }

    pub fn default_os_dir() -> PathBuf {
        if let Some(dir) = std::env::var_os("XDG_STATE_HOME").filter(|v| !v.is_empty()) {
            return PathBuf::from(dir).join("anvil-desktop").join("drafts");
        }
        #[cfg(target_os = "macos")]
        if let Some(home) = std::env::var_os("HOME").filter(|v| !v.is_empty()) {
            return PathBuf::from(home)
                .join("Library")
                .join("Application Support")
                .join("Anvil")
                .join("drafts");
        }
        if let Some(home) = std::env::var_os("HOME").filter(|v| !v.is_empty()) {
            return PathBuf::from(home)
                .join(".local")
                .join("state")
                .join("anvil-desktop")
                .join("drafts");
        }
        std::env::temp_dir().join("anvil-desktop-drafts")
    }

    fn key_path(&self, key: &DraftKey) -> PathBuf {
        let raw = match key {
            DraftKey::Task {
                repository_id,
                prd_id,
                task_id,
            } => format!("task\x1f{repository_id}\x1f{prd_id}\x1f{task_id}"),
            DraftKey::Prd {
                repository_id,
                prd_id,
            } => format!("prd\x1f{repository_id}\x1f{prd_id}"),
        };
        let digest_a = fnv1a_64(raw.as_bytes(), 0xcbf2_9ce4_8422_2325);
        let digest_b = fnv1a_64(raw.as_bytes(), 0x8422_2325_cbf2_9ce4);
        let prefix = match key {
            DraftKey::Task { .. } => "task",
            DraftKey::Prd { .. } => "prd",
        };
        // Hex-only stem makes path traversal or dotfile injection impossible.
        self.root.join(format!("{prefix}_{digest_a:016x}{digest_b:016x}.json"))
    }

    pub fn save_task_draft(&self, draft: &TaskDraft) -> Result<(), String> {
        let key = DraftKey::Task {
            repository_id: draft.repository_id.clone(),
            prd_id: draft.prd_id.clone(),
            task_id: draft.task_id.clone(),
        };
        let payload = serde_json::to_vec(draft).map_err(|e| e.to_string())?;
        self.write_atomic(&key, &payload)
    }

    pub fn load_task_draft(&self, key: &DraftKey) -> Result<Option<TaskDraft>, String> {
        let Some(bytes) = self.read_bounded(key)? else {
            return Ok(None);
        };
        serde_json::from_slice::<TaskDraft>(&bytes)
            .map(Some)
            .map_err(|e| e.to_string())
    }

    pub fn save_prd_draft(&self, draft: &PrdDraft) -> Result<(), String> {
        let key = DraftKey::Prd {
            repository_id: draft.repository_id.clone(),
            prd_id: draft.prd_id.clone(),
        };
        let payload = serde_json::to_vec(draft).map_err(|e| e.to_string())?;
        self.write_atomic(&key, &payload)
    }

    pub fn load_prd_draft(&self, key: &DraftKey) -> Result<Option<PrdDraft>, String> {
        let Some(bytes) = self.read_bounded(key)? else {
            return Ok(None);
        };
        serde_json::from_slice::<PrdDraft>(&bytes)
            .map(Some)
            .map_err(|e| e.to_string())
    }

    pub fn delete(&self, key: &DraftKey) -> Result<(), String> {
        let path = self.key_path(key);
        match fs::remove_file(&path) {
            Ok(()) => Ok(()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(e) => Err(e.to_string()),
        }
    }

    fn write_atomic(&self, key: &DraftKey, bytes: &[u8]) -> Result<(), String> {
        if bytes.len() > MAX_DRAFT_BYTES {
            return Err(format!(
                "draft exceeds maximum allowed size ({MAX_DRAFT_BYTES} bytes)"
            ));
        }
        fs::create_dir_all(&self.root).map_err(|e| e.to_string())?;
        let target = self.key_path(key);
        let nonce = fnv1a_64(bytes, std::process::id() as u64);
        let tmp_name = format!(
            ".tmp_{}_{:016x}",
            std::process::id(),
            nonce
        );
        let tmp_path = self.root.join(tmp_name);
        if tmp_path.exists() {
            let _ = fs::remove_file(&tmp_path);
        }

        let mut opts = OpenOptions::new();
        opts.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            opts.mode(0o600);
        }
        let mut file = opts.open(&tmp_path).map_err(|e| e.to_string())?;
        if let Err(err) = file.write_all(bytes).and_then(|_| file.sync_all()) {
            let _ = fs::remove_file(&tmp_path);
            return Err(err.to_string());
        }
        drop(file);
        if let Err(err) = fs::rename(&tmp_path, &target) {
            let _ = fs::remove_file(&tmp_path);
            return Err(err.to_string());
        }
        Ok(())
    }

    fn read_bounded(&self, key: &DraftKey) -> Result<Option<Vec<u8>>, String> {
        let path = self.key_path(key);
        if !path.exists() {
            return Ok(None);
        }
        let meta = fs::metadata(&path).map_err(|e| e.to_string())?;
        if meta.len() > MAX_DRAFT_BYTES as u64 {
            return Err(format!(
                "stored draft exceeded byte limit ({MAX_DRAFT_BYTES} bytes)"
            ));
        }
        let bytes = fs::read(&path).map_err(|e| e.to_string())?;
        if bytes.len() > MAX_DRAFT_BYTES {
            return Err(format!(
                "stored draft exceeded byte limit ({MAX_DRAFT_BYTES} bytes)"
            ));
        }
        Ok(Some(bytes))
    }

    pub fn path_for_key(&self, key: &DraftKey) -> PathBuf {
        self.key_path(key)
    }

    pub fn root_dir(&self) -> &Path {
        &self.root
    }
}

fn fnv1a_64(bytes: &[u8], seed: u64) -> u64 {
    let mut hash = seed;
    for &b in bytes {
        hash ^= u64::from(b);
        hash = hash.wrapping_mul(0x0000_0100_0000_01B3);
    }
    hash
}

fn parse_priority(s: &str) -> TaskPriority {
    match s {
        "critical" => TaskPriority::Critical,
        "high" => TaskPriority::High,
        "low" => TaskPriority::Low,
        _ => TaskPriority::Medium,
    }
}

fn priority_label(p: TaskPriority) -> &'static str {
    match p {
        TaskPriority::Critical => "critical",
        TaskPriority::High => "high",
        TaskPriority::Medium => "medium",
        TaskPriority::Low => "low",
    }
}

fn extract_str_list(obj: &serde_json::Map<String, Value>, key: &str) -> Vec<String> {
    obj.get(key)
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(|v| v.as_str().map(ToString::to_string))
                .collect()
        })
        .unwrap_or_default()
}

fn extract_verification_list(obj: &serde_json::Map<String, Value>) -> Vec<String> {
    if let Some(arr) = obj
        .get("verification")
        .and_then(|v| v.get("commands"))
        .and_then(Value::as_array)
    {
        return arr
            .iter()
            .filter_map(|v| v.as_str().map(ToString::to_string))
            .collect();
    }
    extract_str_list(obj, "verification_commands")
}

fn push_char_to_list(list: &mut Vec<String>, ch: char) {
    if ch == '\n' {
        list.push(String::new());
    } else if let Some(last) = list.last_mut() {
        last.push(ch);
    } else {
        list.push(ch.to_string());
    }
}

fn pop_char_from_list(list: &mut Vec<String>) {
    if let Some(last) = list.last_mut() {
        if last.is_empty() {
            list.pop();
        } else {
            last.pop();
        }
    }
}

pub fn render_document_editor(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    if state.editing_prd {
        return render_prd_editor(state, palette, cx);
    }
    render_task_editor(state, palette, cx)
}

fn render_prd_editor(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let Some(draft) = &state.prd_draft else {
        return render_empty_doc("Select a PRD to view or edit markdown.", palette);
    };
    let focused = state.editor_focus == Some(EditorFocusField::PrdMarkdown);
    let dirty_badge = if draft.dirty {
        format!("Unsaved draft (base v{}) · Cmd+S to save", draft.base_revision)
    } else {
        format!("v{} synced", draft.base_revision)
    };

    let mut container = div().flex().flex_col().gap(px(state.design.spacing.md));

    if let Some(conflict) = &state.editor_conflict {
        container = container.child(
            div()
                .p(px(state.design.spacing.sm))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.status_danger)
                .bg(palette.status_danger_bg)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.status_danger)
                .child(conflict.clone()),
        );
    }

    container = container.child(
        div()
            .flex()
            .items_center()
            .justify_between()
            .child(
                div()
                    .text_size(px(state.design.typography.xs))
                    .text_color(if draft.dirty {
                        palette.status_warn
                    } else {
                        palette.ink_muted
                    })
                    .child(dirty_badge),
            )
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap(px(6.0))
                    .child(
                        div()
                            .id("prd-discard-draft-btn")
                            .px(px(8.0))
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
                                cx.listener(|shell, _, _, cx| shell.discard_active_draft(cx)),
                            )
                            .child("Discard Draft"),
                    )
                    .child(
                        div()
                            .id("prd-save-version-btn")
                            .px(px(10.0))
                            .py(px(4.0))
                            .rounded(px(palette.radius_px))
                            .bg(palette.accent)
                            .text_size(px(state.design.typography.xs))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(palette.accent_fg)
                            .cursor_pointer()
                            .on_mouse_down(
                                MouseButton::Left,
                                cx.listener(|shell, _, _, cx| shell.save_active_draft(cx)),
                            )
                            .child(format!(
                                "Save New Version (v{} -> v{})",
                                draft.base_revision,
                                draft.base_revision + 1
                            )),
                    ),
            ),
    );

    container = container.child(
        div()
            .id("prd-markdown-field")
            .p(px(state.design.spacing.md))
            .rounded(px(palette.radius_px))
            .border_1()
            .border_color(if focused {
                palette.accent
            } else {
                palette.border_subtle
            })
            .bg(palette.bg_input)
            .cursor_text()
            .on_mouse_down(
                MouseButton::Left,
                cx.listener(|shell, _, _, cx| {
                    shell.set_editor_focus(Some(EditorFocusField::PrdMarkdown), cx);
                }),
            )
            .text_size(px(state.design.typography.base))
            .text_color(palette.ink_primary)
            .child(if draft.markdown.is_empty() {
                "Click here and type PRD markdown...".to_string()
            } else {
                draft.markdown.clone()
            }),
    );

    container.into_any_element()
}

fn render_task_editor(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let Some(draft) = &state.task_draft else {
        return render_empty_doc("Select a task from the Left Pane to inspect and edit.", palette);
    };
    let editable = state
        .active_inspection
        .as_ref()
        .map(|i| i.editable)
        .unwrap_or(true);
    let edit_reason = state
        .active_inspection
        .as_ref()
        .and_then(|i| i.editability_reason.clone());

    let mut container = div().flex().flex_col().gap(px(state.design.spacing.md));

    if let Some(reason) = edit_reason
        && !editable
    {
        container = container.child(
            div()
                .p(px(state.design.spacing.sm))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.status_warn)
                .bg(palette.status_warn_bg)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.status_warn)
                .child(format!("Read-only state: {reason}")),
        );
    }

    if let Some(conflict) = &state.editor_conflict {
        container = container.child(
            div()
                .p(px(state.design.spacing.sm))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.status_danger)
                .bg(palette.status_danger_bg)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.status_danger)
                .child(conflict.clone()),
        );
    }

    // Header actions: dirty status + priority pill + Discard Draft + Save vN -> vN+1
    let status_text = if draft.dirty {
        format!(
            "Local draft unsaved (base v{}) · Cmd+S",
            draft.base_revision
        )
    } else {
        format!("v{} · {}", draft.base_revision, draft.base_status)
    };
    container = container.child(
        div()
            .flex()
            .flex_wrap()
            .items_center()
            .justify_between()
            .gap(px(8.0))
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap(px(8.0))
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(if draft.dirty {
                                palette.status_warn
                            } else {
                                palette.ink_muted
                            })
                            .child(status_text),
                    )
                    .child(
                        div()
                            .id("task-priority-cycle")
                            .px(px(8.0))
                            .py(px(2.0))
                            .rounded(px(palette.radius_px))
                            .border_1()
                            .border_color(palette.border_strong)
                            .bg(palette.bg_card)
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_primary)
                            .cursor_pointer()
                            .on_mouse_down(
                                MouseButton::Left,
                                cx.listener(|shell, _, _, cx| shell.cycle_task_priority(cx)),
                            )
                            .child(format!("priority: {}", priority_label(draft.priority))),
                    ),
            )
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap(px(6.0))
                    .child(
                        div()
                            .id("task-discard-draft-btn")
                            .px(px(8.0))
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
                                cx.listener(|shell, _, _, cx| shell.discard_active_draft(cx)),
                            )
                            .child("Discard Draft"),
                    )
                    .child(
                        div()
                            .id("task-save-version-btn")
                            .px(px(10.0))
                            .py(px(4.0))
                            .rounded(px(palette.radius_px))
                            .bg(palette.accent)
                            .text_size(px(state.design.typography.xs))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(palette.accent_fg)
                            .cursor_pointer()
                            .on_mouse_down(
                                MouseButton::Left,
                                cx.listener(|shell, _, _, cx| shell.save_active_draft(cx)),
                            )
                            .child(format!(
                                "Save New Version (v{} -> v{})",
                                draft.base_revision,
                                draft.base_revision + 1
                            )),
                    ),
            ),
    );

    container = container
        .child(render_editable_section(
            "Title",
            draft.title.clone(),
            EditorFocusField::TaskTitle,
            state,
            palette,
            cx,
        ))
        .child(render_editable_section(
            "Specification",
            if draft.description.is_empty() {
                "Click to edit task specification...".to_string()
            } else {
                draft.description.clone()
            },
            EditorFocusField::TaskDescription,
            state,
            palette,
            cx,
        ))
        .child(render_editable_section(
            "Acceptance Criteria (one per line)",
            if draft.acceptance_criteria.is_empty() {
                "Click to add acceptance criterion...".to_string()
            } else {
                draft.acceptance_criteria.join("\n")
            },
            EditorFocusField::TaskCriteria,
            state,
            palette,
            cx,
        ))
        .child(render_editable_section(
            "Verification Commands",
            if draft.verification_commands.is_empty() {
                "Click to add verification command...".to_string()
            } else {
                draft.verification_commands.join("\n")
            },
            EditorFocusField::TaskVerification,
            state,
            palette,
            cx,
        ))
        .child(render_editable_section(
            "Likely Files",
            if draft.likely_files.is_empty() {
                "Click to add file path...".to_string()
            } else {
                draft.likely_files.join("\n")
            },
            EditorFocusField::TaskFiles,
            state,
            palette,
            cx,
        ))
        .child(render_editable_section(
            "Revision Note",
            if draft.note.is_empty() {
                "Optional revision summary note...".to_string()
            } else {
                draft.note.clone()
            },
            EditorFocusField::TaskNote,
            state,
            palette,
            cx,
        ));

    container.into_any_element()
}

fn render_editable_section(
    label: &str,
    content: String,
    field: EditorFocusField,
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let focused = state.editor_focus == Some(field);
    let field_idx = match field {
        EditorFocusField::TaskTitle => 0usize,
        EditorFocusField::TaskDescription => 1,
        EditorFocusField::TaskCriteria => 2,
        EditorFocusField::TaskVerification => 3,
        EditorFocusField::TaskFiles => 4,
        EditorFocusField::TaskNote => 5,
        EditorFocusField::PrdMarkdown => 6,
    };

    div()
        .flex()
        .flex_col()
        .gap(px(4.0))
        .child(
            div()
                .text_size(px(state.design.typography.xs))
                .font_weight(FontWeight::SEMIBOLD)
                .text_color(if focused {
                    palette.accent
                } else {
                    palette.ink_muted
                })
                .child(label.to_string()),
        )
        .child(
            div()
                .id(("editor-field", field_idx))
                .p(px(state.design.spacing.sm))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(if focused {
                    palette.accent
                } else {
                    palette.border_subtle
                })
                .bg(palette.bg_input)
                .cursor_text()
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(move |shell, _, _, cx| shell.set_editor_focus(Some(field), cx)),
                )
                .text_size(px(state.design.typography.base))
                .text_color(palette.ink_primary)
                .child(content),
        )
        .into_any_element()
}

fn render_empty_doc(msg: &str, palette: &ThemePalette) -> AnyElement {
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
