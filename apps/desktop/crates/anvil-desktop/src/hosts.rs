//! Per-host Workbench profile storage (`~/.config/anvil/workbench-hosts.json`, mode `0600`)
//! and Host Manager modal UI.

use crate::WorkbenchShell;
use crate::state::AppState;
use crate::theme::ThemePalette;
use anvil_client::{AnvilClientConfig, is_valid_header_token, validate_endpoint};
use gpui::{
    AnyElement, ColorExt, Context, FontWeight, IntoElement, MouseButton, ParentElement, Styled,
    div, prelude::*, px,
};
use serde::{Deserialize, Serialize};
use std::collections::HashSet;
use std::fmt;
use std::fs::{self, DirBuilder, OpenOptions};
use std::io::{Read, Write};
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

static TMP_HOST_SEQ: AtomicU64 = AtomicU64::new(1);

pub const HOSTS_SCHEMA_VERSION: u32 = 1;
pub const MAX_HOSTS_FILE_BYTES: usize = 256 * 1024;
pub const MAX_HOST_PROFILES: usize = 64;

#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct HostProfile {
    pub id: String,
    pub label: String,
    pub base_url: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bearer_token: Option<String>,
}

impl fmt::Debug for HostProfile {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("HostProfile")
            .field("id", &self.id)
            .field("label", &self.label)
            .field("base_url", &self.base_url)
            .field(
                "bearer_token",
                &self.bearer_token.as_ref().map(|_| "[REDACTED]"),
            )
            .finish()
    }
}

impl HostProfile {
    pub fn new(
        id: impl Into<String>,
        label: impl Into<String>,
        base_url: impl Into<String>,
        bearer_token: Option<String>,
    ) -> Result<Self, String> {
        let profile = Self {
            id: id.into(),
            label: label.into(),
            base_url: base_url.into(),
            bearer_token,
        };
        profile.validate()
    }

    pub fn validate(&self) -> Result<Self, String> {
        let id = self.id.trim();
        if !is_valid_host_id(id) {
            return Err(format!(
                "invalid host profile id {id:?}; expected 1..=64 ASCII [a-zA-Z0-9_-]"
            ));
        }

        let label = self.label.trim();
        if label.is_empty() || label.chars().count() > 80 || label.chars().any(|c| c.is_control()) {
            return Err("host profile label must be 1..=80 printable characters".to_string());
        }

        let canonical_url = validate_endpoint(&self.base_url).map_err(|e| e.to_string())?;

        let token = match &self.bearer_token {
            Some(raw) if !raw.is_empty() => {
                if !is_valid_header_token(raw) {
                    return Err(
                        "bearer_token must be non-empty printable ASCII without whitespace"
                            .to_string(),
                    );
                }
                Some(raw.clone())
            }
            _ => None,
        };

        Ok(Self {
            id: id.to_string(),
            label: label.to_string(),
            base_url: canonical_url,
            bearer_token: token,
        })
    }

    pub fn to_client_config(&self) -> Result<AnvilClientConfig, String> {
        let validated = self.validate()?;
        let mut cfg = AnvilClientConfig::local(validated.base_url);
        if let Some(tok) = validated.bearer_token {
            cfg = cfg.with_bearer_token(tok);
        }
        Ok(cfg)
    }
}

pub fn is_valid_host_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 64
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
}

pub fn slugify_host_id(label: &str, existing: &[HostProfile]) -> String {
    let mut base = String::new();
    let mut prev_dash = false;
    for ch in label.trim().chars() {
        if ch.is_ascii_alphanumeric() {
            base.push(ch.to_ascii_lowercase());
            prev_dash = false;
        } else if !prev_dash && !base.is_empty() {
            base.push('-');
            prev_dash = true;
        }
        if base.len() >= 48 {
            break;
        }
    }
    let trimmed = base.trim_matches('-').to_string();
    let stem = if trimmed.is_empty() {
        "host".to_string()
    } else {
        trimmed
    };
    if !existing.iter().any(|h| h.id == stem) {
        return stem;
    }
    let mut suffix = 2usize;
    loop {
        let candidate = format!("{stem}-{suffix}");
        if !existing.iter().any(|h| h.id == candidate) {
            return candidate;
        }
        suffix += 1;
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct WorkbenchHostsFile {
    pub schema_version: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub active_host_id: Option<String>,
    #[serde(default)]
    pub hosts: Vec<HostProfile>,
}

impl Default for WorkbenchHostsFile {
    fn default() -> Self {
        Self {
            schema_version: HOSTS_SCHEMA_VERSION,
            active_host_id: None,
            hosts: Vec::new(),
        }
    }
}

impl WorkbenchHostsFile {
    pub fn validate(&self) -> Result<Self, String> {
        if self.schema_version != HOSTS_SCHEMA_VERSION {
            return Err(format!(
                "unsupported workbench-hosts schema_version {}; expected {}",
                self.schema_version, HOSTS_SCHEMA_VERSION
            ));
        }
        if self.hosts.len() > MAX_HOST_PROFILES {
            return Err(format!(
                "host profile count {} exceeds maximum {}",
                self.hosts.len(),
                MAX_HOST_PROFILES
            ));
        }
        let mut seen_ids = HashSet::new();
        let mut validated_hosts = Vec::with_capacity(self.hosts.len());
        for host in &self.hosts {
            let v = host.validate()?;
            if !seen_ids.insert(v.id.clone()) {
                return Err(format!("duplicate host profile id {:?}", v.id));
            }
            validated_hosts.push(v);
        }

        let active_host_id = match &self.active_host_id {
            Some(active) => {
                let trimmed = active.trim();
                if !seen_ids.contains(trimmed) {
                    return Err(format!(
                        "active_host_id {:?} does not match any saved host profile",
                        trimmed
                    ));
                }
                Some(trimmed.to_string())
            }
            None => None,
        };

        Ok(Self {
            schema_version: HOSTS_SCHEMA_VERSION,
            active_host_id,
            hosts: validated_hosts,
        })
    }
}

/// Traversal-safe, atomic `0600` file store for `~/.config/anvil/workbench-hosts.json`.
#[derive(Debug, Clone)]
pub struct HostProfileStore {
    path: PathBuf,
}

impl HostProfileStore {
    pub fn new(path: impl Into<PathBuf>) -> Result<Self, String> {
        let path = path.into();
        validate_store_path(&path)?;
        Ok(Self { path })
    }

    pub fn default_os_path() -> PathBuf {
        if let Some(xdg) = std::env::var_os("XDG_CONFIG_HOME")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .filter(|p| !has_parent_traversal(p))
        {
            return xdg.join("anvil").join("workbench-hosts.json");
        }
        if let Some(home) = std::env::var_os("HOME")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .filter(|p| !has_parent_traversal(p))
        {
            return home
                .join(".config")
                .join("anvil")
                .join("workbench-hosts.json");
        }
        let seq = TMP_HOST_SEQ.fetch_add(1, Ordering::Relaxed);
        std::env::temp_dir().join(format!(
            "anvil-workbench-hosts-{}-{seq}.json",
            std::process::id()
        ))
    }

    pub fn default_os_store() -> Result<Self, String> {
        Self::new(Self::default_os_path())
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn load(&self) -> Result<Option<WorkbenchHostsFile>, String> {
        validate_store_path(&self.path)?;
        let parent = self
            .path
            .parent()
            .ok_or_else(|| "host profile path has no parent directory".to_string())?;
        if let Ok(dir_meta) = fs::symlink_metadata(parent) {
            if dir_meta.file_type().is_symlink() || !dir_meta.is_dir() {
                return Err("host config directory must be a non-symlink directory".to_string());
            }
            #[cfg(unix)]
            {
                use std::os::unix::fs::MetadataExt;
                if let Ok(uid) = current_process_uid()
                    && dir_meta.uid() != uid
                {
                    return Err("host config directory is not owned by the current user".to_string());
                }
            }
        }

        let link_meta = match fs::symlink_metadata(&self.path) {
            Ok(meta) => meta,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(e.to_string()),
        };
        if link_meta.file_type().is_symlink() || !link_meta.file_type().is_file() {
            return Err("refusing to read non-regular or symlinked host profile file".to_string());
        }

        let file = fs::File::open(&self.path).map_err(|e| e.to_string())?;
        let file_meta = file.metadata().map_err(|e| e.to_string())?;
        if !file_meta.is_file() {
            return Err("refusing to read non-regular host profile target".to_string());
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::{MetadataExt, PermissionsExt};
            if file_meta.dev() != link_meta.dev() || file_meta.ino() != link_meta.ino() {
                return Err("host profile file changed during open".to_string());
            }
            if file_meta.nlink() != 1 {
                return Err("refusing to read hardlinked host profile file".to_string());
            }
            if let Ok(uid) = current_process_uid()
                && file_meta.uid() != uid
            {
                return Err("host profile file is not owned by the current user".to_string());
            }
            if file_meta.mode() & 0o077 != 0 {
                fs::set_permissions(&self.path, fs::Permissions::from_mode(0o600))
                    .map_err(|e| e.to_string())?;
                let updated = fs::symlink_metadata(&self.path).map_err(|e| e.to_string())?;
                if updated.mode() & 0o077 != 0 {
                    return Err("host profile file permissions exceed 0600".to_string());
                }
            }
        }

        let mut bytes = Vec::new();
        file.take((MAX_HOSTS_FILE_BYTES + 1) as u64)
            .read_to_end(&mut bytes)
            .map_err(|e| e.to_string())?;
        if bytes.len() > MAX_HOSTS_FILE_BYTES {
            return Err(format!(
                "host profile file exceeded byte limit ({MAX_HOSTS_FILE_BYTES} bytes)"
            ));
        }

        let parsed: WorkbenchHostsFile =
            serde_json::from_slice(&bytes).map_err(|e| format!("invalid host profile JSON: {e}"))?;
        parsed.validate().map(Some)
    }

    pub fn save(&self, hosts_file: &WorkbenchHostsFile) -> Result<(), String> {
        validate_store_path(&self.path)?;
        let validated = hosts_file.validate()?;
        let mut bytes = serde_json::to_vec_pretty(&validated).map_err(|e| e.to_string())?;
        bytes.push(b'\n');
        if bytes.len() > MAX_HOSTS_FILE_BYTES {
            return Err(format!(
                "host profile file exceeds maximum allowed size ({MAX_HOSTS_FILE_BYTES} bytes)"
            ));
        }

        let parent = self
            .path
            .parent()
            .ok_or_else(|| "host profile path has no parent directory".to_string())?;
        ensure_private_dir(parent)?;

        if let Ok(existing_meta) = fs::symlink_metadata(&self.path)
            && (existing_meta.file_type().is_symlink() || !existing_meta.file_type().is_file())
        {
            return Err("refusing to overwrite non-regular or symlinked host profile file".to_string());
        }

        let seq = TMP_HOST_SEQ.fetch_add(1, Ordering::Relaxed);
        let tmp_name = format!(".tmp_hosts_{}_{}", std::process::id(), seq);
        let tmp_path = parent.join(tmp_name);

        let mut opts = OpenOptions::new();
        opts.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            opts.mode(0o600);
        }
        let mut file = opts.open(&tmp_path).map_err(|e| e.to_string())?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::{MetadataExt, PermissionsExt};
            if let Ok(meta) = file.metadata()
                && meta.mode() & 0o077 != 0
            {
                let _ = fs::set_permissions(&tmp_path, fs::Permissions::from_mode(0o600));
            }
        }
        if let Err(err) = file.write_all(&bytes).and_then(|_| file.sync_all()) {
            let _ = fs::remove_file(&tmp_path);
            return Err(err.to_string());
        }
        drop(file);

        if let Err(err) = fs::rename(&tmp_path, &self.path) {
            let _ = fs::remove_file(&tmp_path);
            return Err(err.to_string());
        }
        Ok(())
    }
}

fn has_parent_traversal(path: &Path) -> bool {
    path.components().any(|c| matches!(c, Component::ParentDir))
}

fn validate_store_path(path: &Path) -> Result<(), String> {
    if path.as_os_str().is_empty() {
        return Err("host profile path must not be empty".to_string());
    }
    if has_parent_traversal(path) {
        return Err("refusing path traversal ('..') in host profile path".to_string());
    }
    let Some(name) = path.file_name().and_then(|n| n.to_str()) else {
        return Err("host profile path must end in a valid file name".to_string());
    };
    if name.is_empty() || name == "." || name == ".." {
        return Err("invalid host profile file name".to_string());
    }
    Ok(())
}

fn ensure_private_dir(dir: &Path) -> Result<(), String> {
    if let Some(parent) = dir.parent()
        && !parent.as_os_str().is_empty()
    {
        if let Ok(parent_meta) = fs::symlink_metadata(parent) {
            if parent_meta.file_type().is_symlink() || !parent_meta.is_dir() {
                return Err("host config parent path must be a non-symlink directory".to_string());
            }
        } else {
            let mut pb = DirBuilder::new();
            pb.recursive(true);
            #[cfg(unix)]
            {
                use std::os::unix::fs::DirBuilderExt;
                pb.mode(0o700);
            }
            pb.create(parent).map_err(|e| e.to_string())?;
        }
    }

    match fs::symlink_metadata(dir) {
        Ok(meta) => {
            if meta.file_type().is_symlink() || !meta.is_dir() {
                return Err("host config directory must be a non-symlink directory".to_string());
            }
            #[cfg(unix)]
            {
                use std::os::unix::fs::{MetadataExt, PermissionsExt};
                if meta.mode() & 0o077 != 0 {
                    fs::set_permissions(dir, fs::Permissions::from_mode(0o700))
                        .map_err(|e| e.to_string())?;
                    let updated = fs::symlink_metadata(dir).map_err(|e| e.to_string())?;
                    if updated.mode() & 0o077 != 0 {
                        return Err("host config directory permissions exceed 0700".to_string());
                    }
                }
                if let Ok(uid) = current_process_uid()
                    && meta.uid() != uid
                {
                    return Err("host config directory is not owned by the current user".to_string());
                }
            }
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            let mut builder = DirBuilder::new();
            #[cfg(unix)]
            {
                use std::os::unix::fs::DirBuilderExt;
                builder.mode(0o700);
            }
            match builder.create(dir) {
                Ok(()) => {}
                Err(create_err) if create_err.kind() == std::io::ErrorKind::AlreadyExists => {
                    return ensure_private_dir(dir);
                }
                Err(create_err) => return Err(create_err.to_string()),
            }
        }
        Err(e) => return Err(e.to_string()),
    }
    Ok(())
}

#[cfg(unix)]
fn current_process_uid() -> Result<u32, String> {
    use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
    let seq = TMP_HOST_SEQ.fetch_add(1, Ordering::Relaxed);
    let probe = std::env::temp_dir().join(format!(".anvil_host_uid_{}_{}", std::process::id(), seq));
    let mut opts = OpenOptions::new();
    opts.write(true).create_new(true).mode(0o600);
    let file = opts.open(&probe).map_err(|e| e.to_string())?;
    let uid = file.metadata().map(|m| m.uid()).map_err(|e| e.to_string());
    drop(file);
    let _ = fs::remove_file(&probe);
    uid
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HostModalField {
    Label,
    BaseUrl,
    BearerToken,
}

impl HostModalField {
    pub fn label(self) -> &'static str {
        match self {
            Self::Label => "Host Label",
            Self::BaseUrl => "Controller URL (http://127.0.0.1:... or https://...)",
            Self::BearerToken => "Bearer Token (optional, stored mode 0600)",
        }
    }
}

#[derive(Clone, Default)]
pub struct HostModalState {
    pub is_open: bool,
    pub label_input: String,
    pub url_input: String,
    pub token_input: String,
    pub active_field: Option<HostModalField>,
    pub error_message: Option<String>,
}

impl fmt::Debug for HostModalState {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("HostModalState")
            .field("is_open", &self.is_open)
            .field("label_input", &self.label_input)
            .field("url_input", &self.url_input)
            .field(
                "token_input",
                &if self.token_input.is_empty() {
                    ""
                } else {
                    "[REDACTED]"
                },
            )
            .field("active_field", &self.active_field)
            .field("error_message", &self.error_message)
            .finish()
    }
}

impl HostModalState {
    pub fn open(&mut self) {
        self.is_open = true;
        self.error_message = None;
        if self.active_field.is_none() {
            self.active_field = Some(HostModalField::Label);
        }
    }

    pub fn close(&mut self) {
        self.is_open = false;
        self.active_field = None;
        self.error_message = None;
    }

    pub fn clear_inputs(&mut self) {
        self.label_input.clear();
        self.url_input.clear();
        self.token_input.clear();
        self.error_message = None;
    }

    pub fn push_char(&mut self, ch: char) -> bool {
        let Some(field) = self.active_field else {
            return false;
        };
        self.error_message = None;
        match field {
            HostModalField::Label => self.label_input.push(ch),
            HostModalField::BaseUrl => self.url_input.push(ch),
            HostModalField::BearerToken => self.token_input.push(ch),
        }
        true
    }

    pub fn pop_char(&mut self) -> bool {
        let Some(field) = self.active_field else {
            return false;
        };
        self.error_message = None;
        match field {
            HostModalField::Label => self.label_input.pop().is_some(),
            HostModalField::BaseUrl => self.url_input.pop().is_some(),
            HostModalField::BearerToken => self.token_input.pop().is_some(),
        }
    }
}

#[derive(Debug, Clone, Default)]
pub struct HostSwitcherState {
    pub hosts: Vec<HostProfile>,
    pub active_host_id: Option<String>,
    pub modal: HostModalState,
}

impl HostSwitcherState {
    pub fn from_file_and_launch(
        file: Option<WorkbenchHostsFile>,
        launch_base_url: &str,
        launch_bearer_token: Option<String>,
    ) -> Self {
        let mut state = Self::default();
        if let Some(loaded) = file {
            state.hosts = loaded.hosts;
            state.active_host_id = loaded.active_host_id;
        }
        state.ensure_launch_host(launch_base_url, launch_bearer_token);
        state
    }

    pub fn ensure_launch_host(&mut self, raw_base_url: &str, bearer_token: Option<String>) {
        let canonical = validate_endpoint(raw_base_url).unwrap_or_else(|_| raw_base_url.to_string());
        if let Some(existing) = self.hosts.iter().find(|h| h.base_url == canonical) {
            self.active_host_id = Some(existing.id.clone());
            return;
        }
        let label = if canonical.starts_with("http://127.0.0.1") {
            "Local Controller".to_string()
        } else {
            canonical
                .strip_prefix("https://")
                .unwrap_or(&canonical)
                .to_string()
        };
        let id = slugify_host_id(&label, &self.hosts);
        if let Ok(profile) = HostProfile::new(id.clone(), label, canonical, bearer_token) {
            self.hosts.push(profile);
            self.active_host_id = Some(id);
        }
    }

    pub fn active_profile(&self) -> Option<&HostProfile> {
        self.active_host_id
            .as_deref()
            .and_then(|id| self.hosts.iter().find(|h| h.id == id))
            .or_else(|| self.hosts.first())
    }

    pub fn to_hosts_file(&self) -> WorkbenchHostsFile {
        WorkbenchHostsFile {
            schema_version: HOSTS_SCHEMA_VERSION,
            active_host_id: self.active_host_id.clone(),
            hosts: self.hosts.clone(),
        }
    }

    pub fn add_profile_from_inputs(&mut self) -> Result<HostProfile, String> {
        let label = self.modal.label_input.trim().to_string();
        let raw_url = self.modal.url_input.trim().to_string();
        let token = if self.modal.token_input.trim().is_empty() {
            None
        } else {
            Some(self.modal.token_input.trim().to_string())
        };
        let id = slugify_host_id(&label, &self.hosts);
        let profile = HostProfile::new(id, label, raw_url, token)?;
        if self.hosts.len() >= MAX_HOST_PROFILES {
            return Err(format!(
                "maximum of {MAX_HOST_PROFILES} host profiles reached"
            ));
        }
        self.hosts.push(profile.clone());
        Ok(profile)
    }

    pub fn remove_profile(&mut self, host_id: &str) -> Result<(), String> {
        if self.active_host_id.as_deref() == Some(host_id) {
            return Err("cannot remove the currently active host profile".to_string());
        }
        let before = self.hosts.len();
        self.hosts.retain(|h| h.id != host_id);
        if self.hosts.len() == before {
            return Err(format!("unknown host profile {host_id:?}"));
        }
        Ok(())
    }
}

pub fn render_host_modal(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> Option<AnyElement> {
    if !state.host_switcher.modal.is_open {
        return None;
    }

    let modal = &state.host_switcher.modal;
    let active_id = state.host_switcher.active_host_id.as_deref();

    let mut card = div()
        .id("host-modal-card")
        .w(px(620.0))
        .max_h(px(680.0))
        .overflow_y_scroll()
        .p(px(state.design.spacing.lg))
        .rounded(px(palette.radius_px))
        .border_1()
        .border_color(palette.border_strong)
        .bg(palette.bg_elevated)
        .on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation())
        .flex()
        .flex_col()
        .gap(px(state.design.spacing.md));

    card = card.child(
        div()
            .flex()
            .items_start()
            .justify_between()
            .gap(px(8.0))
            .child(
                div()
                    .flex()
                    .flex_col()
                    .gap(px(2.0))
                    .child(
                        div()
                            .text_size(px(state.design.typography.md))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(palette.ink_primary)
                            .child("Workbench Host Profiles"),
                    )
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_muted)
                            .child("Saved in ~/.config/anvil/workbench-hosts.json (mode 0600)"),
                    ),
            )
            .child(
                div()
                    .id("host-modal-close-btn")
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
                        cx.listener(|shell, _, _, cx| shell.close_host_modal(cx)),
                    )
                    .child("Close (Esc)"),
            ),
    );

    if let Some(err) = &modal.error_message {
        card = card.child(
            div()
                .px(px(10.0))
                .py(px(6.0))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.status_danger)
                .bg(palette.status_danger_bg)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.status_danger)
                .child(err.clone()),
        );
    }

    if let Some(diag) = &state.host_diagnostics {
        let mode = if diag.write_policy.allow_writes {
            format!(
                "read_write (actor: {})",
                diag.write_policy.actor.as_deref().unwrap_or("default")
            )
        } else {
            "read_only".to_string()
        };
        card = card.child(
            div()
                .p(px(10.0))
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
                                .text_size(px(state.design.typography.xs))
                                .font_weight(FontWeight::SEMIBOLD)
                                .text_color(palette.ink_primary)
                                .child(format!(
                                    "Active Host: {} ({}) · anvil v{} · schema v{}",
                                    diag.host_label,
                                    diag.machine.id,
                                    diag.anvil_version,
                                    diag.schema_version
                                )),
                        )
                        .child(
                            div()
                                .text_size(px(state.design.typography.xs))
                                .text_color(palette.ink_secondary)
                                .child(format!(
                                    "{} repo(s) · {} · {} log(s)",
                                    diag.enrolled_repositories,
                                    mode,
                                    diag.logs.len()
                                )),
                        ),
                )
                .child(
                    div()
                        .id("host-modal-open-logs-btn")
                        .px(px(8.0))
                        .py(px(4.0))
                        .rounded(px(palette.radius_px))
                        .border_1()
                        .border_color(palette.border_subtle)
                        .bg(palette.bg_elevated)
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_primary)
                        .cursor_pointer()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(|shell, _, _, cx| {
                                shell.close_host_modal(cx);
                                shell.open_host_diagnostics(cx);
                            }),
                        )
                        .child("Config & Logs"),
                ),
        );
    }

    // Saved hosts list
    let mut list = div().flex().flex_col().gap(px(6.0)).child(
        div()
            .text_size(px(state.design.typography.xs))
            .font_weight(FontWeight::SEMIBOLD)
            .text_color(palette.ink_muted)
            .child("SAVED HOSTS"),
    );

    for (idx, host) in state.host_switcher.hosts.iter().enumerate() {
        let is_active = active_id == Some(host.id.as_str());
        let host_id_connect = host.id.clone();
        let host_id_remove = host.id.clone();
        let mut row = div()
            .id(("host-modal-row", idx))
            .flex()
            .items_center()
            .justify_between()
            .gap(px(8.0))
            .px(px(10.0))
            .py(px(8.0))
            .rounded(px(palette.radius_px))
            .border_1()
            .border_color(if is_active {
                palette.accent
            } else {
                palette.border_subtle
            })
            .bg(if is_active {
                palette.accent_soft
            } else {
                palette.bg_card
            })
            .child(
                div()
                    .flex_1()
                    .min_w_0()
                    .flex()
                    .flex_col()
                    .gap(px(2.0))
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap(px(6.0))
                            .child(
                                div()
                                    .text_size(px(state.design.typography.sm))
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .text_color(palette.ink_primary)
                                    .child(host.label.clone()),
                            )
                            .when(host.bearer_token.is_some(), |d| {
                                d.child(
                                    div()
                                        .px(px(5.0))
                                        .py(px(1.0))
                                        .rounded(px(999.0))
                                        .bg(palette.bg_elevated)
                                        .text_size(px(state.design.typography.xs))
                                        .text_color(palette.ink_muted)
                                        .child("Token"),
                                )
                            }),
                    )
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_secondary)
                            .child(host.base_url.clone()),
                    ),
            );

        let mut btns = div().flex().items_center().gap(px(6.0));
        if is_active {
            btns = btns.child(
                div()
                    .px(px(8.0))
                    .py(px(4.0))
                    .rounded(px(palette.radius_px))
                    .bg(palette.status_pass_bg)
                    .text_size(px(state.design.typography.xs))
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(palette.status_pass)
                    .child("Active"),
            );
        } else {
            btns = btns
                .child(
                    div()
                        .id(("host-modal-connect", idx))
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
                            cx.listener(move |shell, _, _, cx| {
                                shell.switch_to_host(host_id_connect.clone(), cx);
                            }),
                        )
                        .child("Connect"),
                )
                .child(
                    div()
                        .id(("host-modal-remove", idx))
                        .px(px(8.0))
                        .py(px(4.0))
                        .rounded(px(palette.radius_px))
                        .border_1()
                        .border_color(palette.border_subtle)
                        .bg(palette.bg_elevated)
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.status_danger)
                        .cursor_pointer()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(move |shell, _, _, cx| {
                                shell.remove_host_profile(host_id_remove.clone(), cx);
                            }),
                        )
                        .child("Remove"),
                );
        }
        row = row.child(btns);
        list = list.child(row);
    }
    card = card.child(list);

    // Add host form
    let token_display = if modal.token_input.is_empty() {
        String::new()
    } else {
        format!("•••• ({} chars)", modal.token_input.chars().count())
    };
    let form = div()
        .pt(px(8.0))
        .border_t_1()
        .border_color(palette.border_subtle)
        .flex()
        .flex_col()
        .gap(px(8.0))
        .child(
            div()
                .text_size(px(state.design.typography.xs))
                .font_weight(FontWeight::SEMIBOLD)
                .text_color(palette.ink_muted)
                .child("ADD HOST PROFILE"),
        )
        .child(render_host_field(
            HostModalField::Label,
            &modal.label_input,
            "e.g. Secondary Node",
            modal.active_field == Some(HostModalField::Label),
            state,
            palette,
            cx,
        ))
        .child(render_host_field(
            HostModalField::BaseUrl,
            &modal.url_input,
            "http://127.0.0.1:8780 or https://host.example.test",
            modal.active_field == Some(HostModalField::BaseUrl),
            state,
            palette,
            cx,
        ))
        .child(render_host_field(
            HostModalField::BearerToken,
            &token_display,
            "Optional bearer token (never logged)",
            modal.active_field == Some(HostModalField::BearerToken),
            state,
            palette,
            cx,
        ))
        .child(
            div()
                .flex()
                .items_center()
                .justify_end()
                .gap(px(8.0))
                .child(
                    div()
                        .id("host-modal-save-btn")
                        .px(px(12.0))
                        .py(px(6.0))
                        .rounded(px(palette.radius_px))
                        .bg(palette.accent)
                        .text_size(px(state.design.typography.xs))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.accent_fg)
                        .cursor_pointer()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(|shell, _, _, cx| shell.save_and_connect_host_modal(cx)),
                        )
                        .child("Save & Connect"),
                ),
        );
    card = card.child(form);

    Some(
        div()
            .id("host-modal-backdrop")
            .absolute()
            .inset_0()
            .bg(palette.bg_app.opacity(0.82))
            .flex()
            .items_center()
            .justify_center()
            .on_mouse_down(
                MouseButton::Left,
                cx.listener(|shell, _, _, cx| shell.close_host_modal(cx)),
            )
            .child(card)
            .into_any_element(),
    )
}

fn render_host_field(
    field: HostModalField,
    value: &str,
    placeholder: &str,
    focused: bool,
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let display = if value.is_empty() {
        placeholder.to_string()
    } else {
        value.to_string()
    };
    div()
        .id(("host-field", field as usize))
        .flex()
        .flex_col()
        .gap(px(2.0))
        .child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_muted)
                .child(field.label()),
        )
        .child(
            div()
                .px(px(8.0))
                .py(px(5.0))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(if focused {
                    palette.accent
                } else {
                    palette.border_subtle
                })
                .bg(palette.bg_input)
                .text_size(px(state.design.typography.xs))
                .text_color(if value.is_empty() {
                    palette.ink_muted
                } else {
                    palette.ink_primary
                })
                .cursor_pointer()
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(move |shell, _, _, cx| shell.focus_host_field(field, cx)),
                )
                .child(display),
        )
        .into_any_element()
}
