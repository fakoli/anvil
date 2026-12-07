//! Global Settings & Harness Configurator modal for Anvil Desktop (GPUI).

use crate::WorkbenchShell;
use crate::state::AppState;
use crate::theme::ThemePalette;
use anvil_client::{
    ClearableSettingFieldV2, GlobalSettingsResponseV2, HarnessBillingModeV2, HarnessCapabilityV2,
    HarnessIdV2, HarnessesResponseV2, LlmProviderNameV2, LlmReasoningEffortV2, LlmTierNameV2,
    SettingsPreviewResponseV2, SettingsUpdateOutcomeV2, SettingsUpdatePreviewRequestV2,
};
use gpui::{
    AnyElement, ColorExt, Context, FontWeight, IntoElement, MouseButton, ParentElement, Styled,
    div, prelude::*, px,
};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SettingsTextField {
    LlmModel,
    DefaultActor,
    BedrockRegion,
    BedrockProfile,
    CustomBaseUrl,
    CustomApiKeyEnv,
}

impl SettingsTextField {
    pub fn label(self) -> &'static str {
        match self {
            Self::LlmModel => "Model Override (llm_model)",
            Self::DefaultActor => "Default Actor",
            Self::BedrockRegion => "Bedrock Region",
            Self::BedrockProfile => "Bedrock Profile",
            Self::CustomBaseUrl => "Custom Base URL",
            Self::CustomApiKeyEnv => "API Key Env Var Name",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SettingsDraft {
    pub llm_provider: Option<LlmProviderNameV2>,
    pub llm_allow_api: bool,
    pub llm_model: String,
    pub llm_tier: Option<LlmTierNameV2>,
    pub llm_reasoning_effort: LlmReasoningEffortV2,
    pub auto_expand: bool,
    pub auto_expand_threshold: u64,
    pub score_ceiling: Option<u64>,
    pub default_actor: String,
    pub bedrock_region: String,
    pub bedrock_profile: String,
    pub custom_base_url: String,
    pub custom_api_key_env: String,
}

impl SettingsDraft {
    pub fn from_settings(settings: &GlobalSettingsResponseV2) -> Self {
        Self {
            llm_provider: settings.llm_provider,
            llm_allow_api: settings.llm_allow_api,
            llm_model: settings.llm_model.clone().unwrap_or_default(),
            llm_tier: settings.llm_tier,
            llm_reasoning_effort: settings.llm_reasoning_effort,
            auto_expand: settings.auto_expand,
            auto_expand_threshold: settings.auto_expand_threshold,
            score_ceiling: settings.score_ceiling,
            default_actor: settings.default_actor.clone().unwrap_or_default(),
            bedrock_region: settings.bedrock_region.clone().unwrap_or_default(),
            bedrock_profile: settings.bedrock_profile.clone().unwrap_or_default(),
            custom_base_url: settings.custom_base_url.clone().unwrap_or_default(),
            custom_api_key_env: settings.custom_api_key_env.clone().unwrap_or_default(),
        }
    }

    pub fn build_preview_request(
        &self,
        server: &GlobalSettingsResponseV2,
    ) -> Option<SettingsUpdatePreviewRequestV2> {
        let mut req = SettingsUpdatePreviewRequestV2 {
            expected_config_digest: Some(server.config_digest.clone()),
            ..Default::default()
        };
        let mut clear_fields = Vec::new();
        let mut has_change = false;

        if self.llm_provider != server.llm_provider {
            match self.llm_provider {
                Some(p) => req.llm_provider = Some(p),
                None => clear_fields.push(ClearableSettingFieldV2::LlmProvider),
            }
            has_change = true;
        }
        if self.llm_allow_api != server.llm_allow_api {
            req.llm_allow_api = Some(self.llm_allow_api);
            has_change = true;
        }
        if self.llm_reasoning_effort != server.llm_reasoning_effort {
            req.llm_reasoning_effort = Some(self.llm_reasoning_effort);
            has_change = true;
        }
        if self.auto_expand != server.auto_expand {
            req.auto_expand = Some(self.auto_expand);
            has_change = true;
        }
        if self.auto_expand_threshold != server.auto_expand_threshold {
            req.auto_expand_threshold = Some(self.auto_expand_threshold);
            has_change = true;
        }
        if self.score_ceiling != server.score_ceiling {
            match self.score_ceiling {
                Some(c) => req.score_ceiling = Some(c),
                None => clear_fields.push(ClearableSettingFieldV2::ScoreCeiling),
            }
            has_change = true;
        }
        if self.llm_tier != server.llm_tier {
            match self.llm_tier {
                Some(t) => req.llm_tier = Some(t),
                None => clear_fields.push(ClearableSettingFieldV2::LlmTier),
            }
            has_change = true;
        }

        diff_opt_str(
            &self.llm_model,
            server.llm_model.as_deref(),
            ClearableSettingFieldV2::LlmModel,
            &mut req.llm_model,
            &mut clear_fields,
            &mut has_change,
        );
        diff_opt_str(
            &self.default_actor,
            server.default_actor.as_deref(),
            ClearableSettingFieldV2::DefaultActor,
            &mut req.default_actor,
            &mut clear_fields,
            &mut has_change,
        );
        diff_opt_str(
            &self.bedrock_region,
            server.bedrock_region.as_deref(),
            ClearableSettingFieldV2::BedrockRegion,
            &mut req.bedrock_region,
            &mut clear_fields,
            &mut has_change,
        );
        diff_opt_str(
            &self.bedrock_profile,
            server.bedrock_profile.as_deref(),
            ClearableSettingFieldV2::BedrockProfile,
            &mut req.bedrock_profile,
            &mut clear_fields,
            &mut has_change,
        );
        diff_opt_str(
            &self.custom_base_url,
            server.custom_base_url.as_deref(),
            ClearableSettingFieldV2::CustomBaseUrl,
            &mut req.custom_base_url,
            &mut clear_fields,
            &mut has_change,
        );
        diff_opt_str(
            &self.custom_api_key_env,
            server.custom_api_key_env.as_deref(),
            ClearableSettingFieldV2::CustomApiKeyEnv,
            &mut req.custom_api_key_env,
            &mut clear_fields,
            &mut has_change,
        );

        if !has_change {
            return None;
        }
        req.clear_fields = clear_fields;
        Some(req)
    }

    pub fn field_text(&self, field: SettingsTextField) -> &str {
        match field {
            SettingsTextField::LlmModel => &self.llm_model,
            SettingsTextField::DefaultActor => &self.default_actor,
            SettingsTextField::BedrockRegion => &self.bedrock_region,
            SettingsTextField::BedrockProfile => &self.bedrock_profile,
            SettingsTextField::CustomBaseUrl => &self.custom_base_url,
            SettingsTextField::CustomApiKeyEnv => &self.custom_api_key_env,
        }
    }

    fn field_text_mut(&mut self, field: SettingsTextField) -> &mut String {
        match field {
            SettingsTextField::LlmModel => &mut self.llm_model,
            SettingsTextField::DefaultActor => &mut self.default_actor,
            SettingsTextField::BedrockRegion => &mut self.bedrock_region,
            SettingsTextField::BedrockProfile => &mut self.bedrock_profile,
            SettingsTextField::CustomBaseUrl => &mut self.custom_base_url,
            SettingsTextField::CustomApiKeyEnv => &mut self.custom_api_key_env,
        }
    }
}

fn diff_opt_str(
    draft_raw: &str,
    server_opt: Option<&str>,
    clear_kind: ClearableSettingFieldV2,
    out: &mut Option<String>,
    clear_fields: &mut Vec<ClearableSettingFieldV2>,
    has_change: &mut bool,
) {
    let trimmed = draft_raw.trim();
    let server_trimmed = server_opt.unwrap_or("").trim();
    if trimmed != server_trimmed {
        if trimmed.is_empty() {
            clear_fields.push(clear_kind);
        } else {
            *out = Some(trimmed.to_string());
        }
        *has_change = true;
    }
}

#[derive(Debug, Clone, Default)]
pub struct SettingsModalState {
    pub is_open: bool,
    pub loading: bool,
    pub busy: bool,
    pub settings: Option<GlobalSettingsResponseV2>,
    pub harnesses: Option<HarnessesResponseV2>,
    pub draft: Option<SettingsDraft>,
    pub pending_preview: Option<SettingsPreviewResponseV2>,
    pub active_text_field: Option<SettingsTextField>,
    pub conflict_detected: bool,
    pub error_message: Option<String>,
    pub status_message: Option<String>,
}

impl SettingsModalState {
    pub fn open(&mut self) {
        self.is_open = true;
        self.loading = true;
        self.busy = false;
        self.pending_preview = None;
        self.active_text_field = None;
        self.conflict_detected = false;
        self.error_message = None;
        self.status_message = None;
    }

    pub fn close(&mut self) {
        if self.busy {
            return;
        }
        self.is_open = false;
        self.pending_preview = None;
        self.active_text_field = None;
        self.error_message = None;
    }

    pub fn apply_loaded(
        &mut self,
        settings: GlobalSettingsResponseV2,
        harnesses: HarnessesResponseV2,
    ) {
        self.loading = false;
        self.busy = false;
        self.conflict_detected = false;
        self.error_message = None;
        self.pending_preview = None;
        self.draft = Some(SettingsDraft::from_settings(&settings));
        self.settings = Some(settings);
        self.harnesses = Some(harnesses);
    }

    pub fn apply_preview(&mut self, preview: SettingsPreviewResponseV2) {
        self.busy = false;
        self.error_message = None;
        self.conflict_detected = false;
        self.pending_preview = Some(preview);
    }

    pub fn apply_confirmed(
        &mut self,
        outcome: SettingsUpdateOutcomeV2,
        harnesses: Option<HarnessesResponseV2>,
    ) {
        self.busy = false;
        self.error_message = None;
        self.conflict_detected = false;
        self.pending_preview = None;
        self.status_message = Some(if outcome.updated_keys.is_empty() {
            "Global settings saved.".to_string()
        } else {
            format!("Saved: {}", outcome.updated_keys.join(", "))
        });
        self.draft = Some(SettingsDraft::from_settings(&outcome.settings));
        self.settings = Some(outcome.settings);
        if let Some(h) = harnesses {
            self.harnesses = Some(h);
        }
    }

    pub fn apply_error(&mut self, is_conflict: bool, message: String) {
        self.loading = false;
        self.busy = false;
        self.conflict_detected = is_conflict;
        if is_conflict {
            self.pending_preview = None;
        }
        self.error_message = Some(message);
    }

    pub fn mark_dirty(&mut self) {
        self.pending_preview = None;
        self.error_message = None;
        self.status_message = None;
    }

    pub fn push_char(&mut self, ch: char) -> bool {
        let Some(field) = self.active_text_field else {
            return false;
        };
        if self.busy || !self.is_writable() {
            return false;
        }
        if let Some(draft) = &mut self.draft {
            draft.field_text_mut(field).push(ch);
            self.mark_dirty();
            return true;
        }
        false
    }

    pub fn pop_char(&mut self) -> bool {
        let Some(field) = self.active_text_field else {
            return false;
        };
        if self.busy || !self.is_writable() {
            return false;
        }
        if let Some(draft) = &mut self.draft {
            draft.field_text_mut(field).pop();
            self.mark_dirty();
            return true;
        }
        false
    }

    pub fn is_writable(&self) -> bool {
        self.settings.as_ref().is_some_and(|s| s.writable)
    }

    pub fn is_api_provider_blocked(&self) -> bool {
        let Some(draft) = &self.draft else {
            return false;
        };
        !draft.llm_allow_api
            && draft
                .llm_provider
                .is_some_and(is_api_token_provider)
    }
}

pub fn provider_from_harness_id(id: HarnessIdV2) -> LlmProviderNameV2 {
    match id {
        HarnessIdV2::AgentSdk => LlmProviderNameV2::AgentSdk,
        HarnessIdV2::Codex => LlmProviderNameV2::Codex,
        HarnessIdV2::Agy => LlmProviderNameV2::Agy,
        HarnessIdV2::Anthropic => LlmProviderNameV2::Anthropic,
        HarnessIdV2::Openai => LlmProviderNameV2::Openai,
        HarnessIdV2::Bedrock => LlmProviderNameV2::Bedrock,
        HarnessIdV2::Custom => LlmProviderNameV2::Custom,
    }
}

pub fn is_api_token_provider(provider: LlmProviderNameV2) -> bool {
    matches!(
        provider,
        LlmProviderNameV2::Openai
            | LlmProviderNameV2::Anthropic
            | LlmProviderNameV2::Bedrock
            | LlmProviderNameV2::Custom
    )
}

fn provider_matches_harness(provider: Option<LlmProviderNameV2>, id: HarnessIdV2) -> bool {
    provider == Some(provider_from_harness_id(id))
}

pub fn render_settings_modal(
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> Option<AnyElement> {
    if !state.settings.is_open {
        return None;
    }

    let modal_state = &state.settings;
    let mut card = div()
        .id("settings-modal-card")
        .w(px(760.0))
        .max_h(px(720.0))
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

    let digest_text = modal_state
        .settings
        .as_ref()
        .map(|s| {
            let short = &s.config_digest[..s.config_digest.len().min(12)];
            format!("Host ~/.config/anvil/config.yaml · digest {short}")
        })
        .unwrap_or_else(|| "Host ~/.config/anvil/config.yaml".to_string());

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
                            .child("Global Settings & Harnesses"),
                    )
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_muted)
                            .child(digest_text),
                    ),
            )
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap(px(6.0))
                    .child(
                        div()
                            .id("settings-refresh-btn")
                            .px(px(10.0))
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
                            .child("Refresh"),
                    )
                    .child(
                        div()
                            .id("settings-close-btn")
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
                                cx.listener(|shell, _, _, cx| shell.close_settings_modal(cx)),
                            )
                            .child("Close (Esc)"),
                    ),
            ),
    );

    if modal_state.loading {
        card = card.child(
            div()
                .text_size(px(state.design.typography.sm))
                .text_color(palette.ink_secondary)
                .child("Loading settings and harness availability..."),
        );
    }

    if modal_state.settings.as_ref().is_some_and(|s| !s.writable) {
        card = card.child(
            div()
                .px(px(10.0))
                .py(px(6.0))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.status_warn)
                .bg(palette.status_warn_bg)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.status_warn)
                .child("Read-only server: global settings changes cannot be saved here."),
        );
    }

    if let Some(err) = &modal_state.error_message {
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

    if let Some(msg) = &modal_state.status_message {
        card = card.child(
            div()
                .px(px(10.0))
                .py(px(6.0))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(palette.status_pass)
                .bg(palette.status_pass_bg)
                .text_size(px(state.design.typography.xs))
                .text_color(palette.status_pass)
                .child(msg.clone()),
        );
    }

    if let (Some(server_settings), Some(draft), Some(harnesses)) = (
        &modal_state.settings,
        &modal_state.draft,
        &modal_state.harnesses,
    ) {
        let writable = server_settings.writable && !modal_state.busy;

        // 1. Subscription Harnesses (Recommended)
        let mut sub_row = div().flex().flex_wrap().gap(px(8.0));
        for (idx, h) in harnesses
            .harnesses
            .iter()
            .filter(|h| h.billing_mode == HarnessBillingModeV2::Subscription)
            .enumerate()
        {
            sub_row = sub_row.child(render_harness_card(
                ("sub-harness", idx),
                h,
                provider_matches_harness(draft.llm_provider, h.id),
                writable,
                state,
                palette,
                cx,
            ));
        }
        card = card.child(
            div()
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
                                .child("Subscription Harnesses (Recommended)"),
                        )
                        .child(
                            div()
                                .px(px(6.0))
                                .py(px(2.0))
                                .rounded(px(999.0))
                                .bg(palette.status_pass_bg)
                                .text_size(px(state.design.typography.xs))
                                .text_color(palette.status_pass)
                                .child("Zero per-token billing"),
                        ),
                )
                .child(sub_row),
        );

        // 2. API-Token Providers (Opt-in / Discouraged)
        let allow_api = draft.llm_allow_api;
        let mut api_row = div().flex().flex_wrap().gap(px(8.0));
        for (idx, h) in harnesses
            .harnesses
            .iter()
            .filter(|h| h.billing_mode == HarnessBillingModeV2::ApiToken)
            .enumerate()
        {
            api_row = api_row.child(render_harness_card(
                ("api-harness", idx),
                h,
                provider_matches_harness(draft.llm_provider, h.id),
                writable && allow_api,
                state,
                palette,
                cx,
            ));
        }

        let mut api_section = div()
            .flex()
            .flex_col()
            .gap(px(6.0))
            .pt(px(8.0))
            .border_t_1()
            .border_color(palette.border_subtle)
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
                            .child("API-Token Providers (Opt-in / Discouraged)"),
                    )
                    .child(
                        div()
                            .id("settings-allow-api-toggle")
                            .px(px(8.0))
                            .py(px(3.0))
                            .rounded(px(palette.radius_px))
                            .border_1()
                            .border_color(if allow_api {
                                palette.status_warn
                            } else {
                                palette.border_subtle
                            })
                            .bg(if allow_api {
                                palette.status_warn_bg
                            } else {
                                palette.bg_card
                            })
                            .text_size(px(state.design.typography.xs))
                            .text_color(if allow_api {
                                palette.status_warn
                            } else {
                                palette.ink_secondary
                            })
                            .cursor_pointer()
                            .on_mouse_down(
                                MouseButton::Left,
                                cx.listener(|shell, _, _, cx| {
                                    shell.toggle_settings_allow_api(cx);
                                }),
                            )
                            .child(format!(
                                "[{}] Allow billed API tokens (llm_allow_api)",
                                if allow_api { "x" } else { " " }
                            )),
                    ),
            );

        if !allow_api {
            api_section = api_section.child(
                div()
                    .text_size(px(state.design.typography.xs))
                    .text_color(palette.status_warn)
                    .child("API-token providers are disabled until llm_allow_api is enabled."),
            );
        }
        api_section = api_section.child(api_row);
        card = card.child(api_section);

        // 3. Model, Tier, Reasoning Effort, Auto-expand, Score Ceiling
        let mut model_section = div()
            .flex()
            .flex_col()
            .gap(px(8.0))
            .pt(px(8.0))
            .border_t_1()
            .border_color(palette.border_subtle)
            .child(
                div()
                    .text_size(px(state.design.typography.sm))
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(palette.ink_primary)
                    .child("Model, Reasoning & Guardrails"),
            );

        model_section = model_section
            .child(render_text_field(
                SettingsTextField::LlmModel,
                draft.llm_model.as_str(),
                "Blank uses provider default (never paste secrets)",
                modal_state.active_text_field == Some(SettingsTextField::LlmModel),
                state,
                palette,
                cx,
            ))
            .child(render_text_field(
                SettingsTextField::DefaultActor,
                draft.default_actor.as_str(),
                "e.g. fakoli",
                modal_state.active_text_field == Some(SettingsTextField::DefaultActor),
                state,
                palette,
                cx,
            ));

        // Tier buttons
        let mut tier_row = div().flex().items_center().flex_wrap().gap(px(6.0)).child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_muted)
                .child("Tier:"),
        );
        for (idx, (tier_val, label)) in [
            (None, "Default"),
            (Some(LlmTierNameV2::Opus), "opus"),
            (Some(LlmTierNameV2::Sonnet), "sonnet"),
            (Some(LlmTierNameV2::Haiku), "haiku"),
        ]
        .into_iter()
        .enumerate()
        {
            let active = draft.llm_tier == tier_val;
            tier_row = tier_row.child(
                div()
                    .id(("settings-tier", idx))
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
                        cx.listener(move |shell, _, _, cx| shell.set_settings_tier(tier_val, cx)),
                    )
                    .child(label),
            );
        }
        model_section = model_section.child(tier_row);

        // Reasoning effort buttons
        let mut effort_row = div().flex().items_center().flex_wrap().gap(px(6.0)).child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_muted)
                .child("Effort:"),
        );
        for (idx, (effort_val, label)) in [
            (LlmReasoningEffortV2::Low, "low"),
            (LlmReasoningEffortV2::Medium, "medium"),
            (LlmReasoningEffortV2::High, "high"),
            (LlmReasoningEffortV2::Xhigh, "xhigh"),
            (LlmReasoningEffortV2::Max, "max"),
        ]
        .into_iter()
        .enumerate()
        {
            let active = draft.llm_reasoning_effort == effort_val;
            effort_row = effort_row.child(
                div()
                    .id(("settings-effort", idx))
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
                            shell.set_settings_effort(effort_val, cx);
                        }),
                    )
                    .child(label),
            );
        }
        model_section = model_section.child(effort_row);

        // Auto-expand + threshold + ceiling row
        let mut threshold_row = div()
            .flex()
            .items_center()
            .flex_wrap()
            .gap(px(6.0))
            .child(
                div()
                    .id("settings-auto-expand-toggle")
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
                        cx.listener(|shell, _, _, cx| shell.toggle_settings_auto_expand(cx)),
                    )
                    .child(format!(
                        "[{}] auto_expand",
                        if draft.auto_expand { "x" } else { " " }
                    )),
            )
            .child(
                div()
                    .text_size(px(state.design.typography.xs))
                    .text_color(palette.ink_muted)
                    .child("Threshold:"),
            );
        for level in 1u64..=5 {
            let active = draft.auto_expand_threshold == level;
            threshold_row = threshold_row.child(
                div()
                    .id(("settings-threshold", level as usize))
                    .px(px(7.0))
                    .py(px(2.0))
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
                            shell.set_settings_auto_expand_threshold(level, cx);
                        }),
                    )
                    .child(format!("{level}")),
            );
        }

        threshold_row = threshold_row.child(
            div()
                .pl(px(8.0))
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_muted)
                .child("Ceiling:"),
        );
        for (idx, ceiling_val) in [None, Some(1), Some(2), Some(3), Some(4), Some(5)]
            .into_iter()
            .enumerate()
        {
            let active = draft.score_ceiling == ceiling_val;
            let label = ceiling_val
                .map(|v| format!("{v}"))
                .unwrap_or_else(|| "Unset".to_string());
            threshold_row = threshold_row.child(
                div()
                    .id(("settings-ceiling", idx))
                    .px(px(7.0))
                    .py(px(2.0))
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
                            shell.set_settings_score_ceiling(ceiling_val, cx);
                        }),
                    )
                    .child(label),
            );
        }
        model_section = model_section.child(threshold_row);

        let show_bedrock = draft.llm_provider == Some(LlmProviderNameV2::Bedrock)
            || !draft.bedrock_region.trim().is_empty()
            || !draft.bedrock_profile.trim().is_empty();
        if show_bedrock {
            model_section = model_section
                .child(render_text_field(
                    SettingsTextField::BedrockRegion,
                    draft.bedrock_region.as_str(),
                    "us-west-2",
                    modal_state.active_text_field == Some(SettingsTextField::BedrockRegion),
                    state,
                    palette,
                    cx,
                ))
                .child(render_text_field(
                    SettingsTextField::BedrockProfile,
                    draft.bedrock_profile.as_str(),
                    "AWS profile name",
                    modal_state.active_text_field == Some(SettingsTextField::BedrockProfile),
                    state,
                    palette,
                    cx,
                ));
        }

        let show_custom = draft.llm_provider == Some(LlmProviderNameV2::Custom)
            || !draft.custom_base_url.trim().is_empty()
            || !draft.custom_api_key_env.trim().is_empty();
        if show_custom {
            model_section = model_section
                .child(render_text_field(
                    SettingsTextField::CustomBaseUrl,
                    draft.custom_base_url.as_str(),
                    "https://endpoint.example.test/v1",
                    modal_state.active_text_field == Some(SettingsTextField::CustomBaseUrl),
                    state,
                    palette,
                    cx,
                ))
                .child(render_text_field(
                    SettingsTextField::CustomApiKeyEnv,
                    draft.custom_api_key_env.as_str(),
                    "CUSTOM_LLM_API_KEY (env var name only)",
                    modal_state.active_text_field == Some(SettingsTextField::CustomApiKeyEnv),
                    state,
                    palette,
                    cx,
                ));
        }

        card = card.child(model_section);

        if let Some(preview) = &modal_state.pending_preview {
            card = card.child(
                div()
                    .p(px(state.design.spacing.sm))
                    .rounded(px(palette.radius_px))
                    .border_1()
                    .border_color(palette.accent)
                    .bg(palette.bg_pane)
                    .flex()
                    .flex_col()
                    .gap(px(2.0))
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(palette.ink_primary)
                            .child(format!("Preview ready: {}", preview.summary)),
                    )
                    .child(
                        div()
                            .text_size(px(state.design.typography.xs))
                            .text_color(palette.ink_muted)
                            .child(format!("Keys: {}", preview.diff_keys.join(", "))),
                    ),
            );
        }

        let has_diff = draft.build_preview_request(server_settings).is_some();
        let can_preview =
            writable && has_diff && !modal_state.is_api_provider_blocked();
        let mut footer = div()
            .flex()
            .items_center()
            .justify_end()
            .gap(px(8.0))
            .pt(px(6.0));

        footer = footer.child(
            div()
                .id("settings-preview-btn")
                .px(px(12.0))
                .py(px(6.0))
                .rounded(px(palette.radius_px))
                .border_1()
                .border_color(if can_preview {
                    palette.accent
                } else {
                    palette.border_subtle
                })
                .bg(palette.bg_card)
                .text_size(px(state.design.typography.xs))
                .text_color(if can_preview {
                    palette.ink_primary
                } else {
                    palette.ink_muted
                })
                .when(can_preview, |d| {
                    d.cursor_pointer().on_mouse_down(
                        MouseButton::Left,
                        cx.listener(|shell, _, _, cx| shell.preview_settings_update(cx)),
                    )
                })
                .child("Preview Changes"),
        );

        if modal_state.pending_preview.is_some() {
            footer = footer
                .child(
                    div()
                        .id("settings-discard-preview-btn")
                        .px(px(10.0))
                        .py(px(6.0))
                        .rounded(px(palette.radius_px))
                        .border_1()
                        .border_color(palette.border_subtle)
                        .bg(palette.bg_card)
                        .text_size(px(state.design.typography.xs))
                        .text_color(palette.ink_secondary)
                        .cursor_pointer()
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(|shell, _, _, cx| shell.discard_settings_preview(cx)),
                        )
                        .child("Discard Preview"),
                )
                .child(
                    div()
                        .id("settings-confirm-btn")
                        .px(px(12.0))
                        .py(px(6.0))
                        .rounded(px(palette.radius_px))
                        .bg(palette.accent)
                        .text_size(px(state.design.typography.xs))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.accent_fg)
                        .when(writable, |d| {
                            d.cursor_pointer().on_mouse_down(
                                MouseButton::Left,
                                cx.listener(|shell, _, _, cx| shell.confirm_settings_update(cx)),
                            )
                        })
                        .child(if modal_state.busy {
                            "Saving..."
                        } else {
                            "Confirm Save"
                        }),
                );
        }

        card = card.child(footer);
    }

    Some(
        div()
            .id("settings-modal-backdrop")
            .absolute()
            .inset_0()
            .bg(palette.bg_app.opacity(0.82))
            .flex()
            .items_center()
            .justify_center()
            .on_mouse_down(
                MouseButton::Left,
                cx.listener(|shell, _, _, cx| shell.close_settings_modal(cx)),
            )
            .child(card)
            .into_any_element(),
    )
}

fn render_harness_card(
    elem_id: (&'static str, usize),
    harness: &HarnessCapabilityV2,
    selected: bool,
    enabled: bool,
    state: &AppState,
    palette: &ThemePalette,
    cx: &mut Context<WorkbenchShell>,
) -> AnyElement {
    let provider = provider_from_harness_id(harness.id);
    let avail_text = if harness.available {
        if harness.billing_mode == HarnessBillingModeV2::Subscription {
            "Available"
        } else {
            "Ready"
        }
    } else if harness.billing_mode == HarnessBillingModeV2::Subscription {
        "Missing binary"
    } else {
        "Unavailable"
    };

    div()
        .id(elem_id)
        .w(px(228.0))
        .p(px(state.design.spacing.sm))
        .rounded(px(palette.radius_px))
        .border_1()
        .border_color(if selected {
            palette.accent
        } else {
            palette.border_subtle
        })
        .bg(if selected {
            palette.accent_soft
        } else {
            palette.bg_card
        })
        .flex()
        .flex_col()
        .gap(px(4.0))
        .when(enabled, |d| {
            d.cursor_pointer().on_mouse_down(
                MouseButton::Left,
                cx.listener(move |shell, _, _, cx| shell.set_settings_provider(provider, cx)),
            )
        })
        .child(
            div()
                .flex()
                .items_center()
                .justify_between()
                .gap(px(4.0))
                .child(
                    div()
                        .text_size(px(state.design.typography.xs))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(palette.ink_primary)
                        .child(harness.label.clone()),
                )
                .child(
                    div()
                        .px(px(5.0))
                        .py(px(1.0))
                        .rounded(px(999.0))
                        .bg(if harness.available {
                            palette.status_pass_bg
                        } else {
                            palette.status_warn_bg
                        })
                        .text_size(px(state.design.typography.xs))
                        .text_color(if harness.available {
                            palette.status_pass
                        } else {
                            palette.status_warn
                        })
                        .child(avail_text),
                ),
        )
        .child(
            div()
                .text_size(px(state.design.typography.xs))
                .text_color(palette.ink_secondary)
                .child(harness.status_detail.clone()),
        )
        .into_any_element()
}

fn render_text_field(
    field: SettingsTextField,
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
        .id(("settings-field", field as usize))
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
                    cx.listener(move |shell, _, _, cx| shell.focus_settings_field(field, cx)),
                )
                .child(display),
        )
        .into_any_element()
}
