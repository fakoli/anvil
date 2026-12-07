//! Semantic design tokens and dual themes loaded from `contracts/design-tokens.json`.

use gpui::{Rgba, rgba};
use serde::Deserialize;
use std::collections::BTreeMap;

/// Embedded canonical design tokens shared identically with `apps/web`.
pub const DESIGN_TOKENS_JSON: &str = include_str!("../../../../../contracts/design-tokens.json");

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ThemeId {
    ForgeDark,
    DraftingTable,
}

impl ThemeId {
    pub fn toggle(self) -> Self {
        match self {
            Self::ForgeDark => Self::DraftingTable,
            Self::DraftingTable => Self::ForgeDark,
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::ForgeDark => "Forge Dark",
            Self::DraftingTable => "Drafting Table",
        }
    }

    pub fn id_str(self) -> &'static str {
        match self {
            Self::ForgeDark => "forge_dark",
            Self::DraftingTable => "drafting_table",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct LayoutMetrics {
    pub rail_width: f32,
    pub left_pane_default_percent: f32,
    pub left_pane_min_width: f32,
    pub right_pane_min_width: f32,
    pub titlebar_height: f32,
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct SpacingScale {
    pub xs: f32,
    pub sm: f32,
    pub md: f32,
    pub lg: f32,
    pub xl: f32,
    pub xxl: f32,
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct TypographyScale {
    pub xs: f32,
    pub sm: f32,
    pub base: f32,
    pub md: f32,
    pub lg: f32,
    pub xl: f32,
}

#[derive(Debug, Clone)]
pub struct ThemePalette {
    pub id: ThemeId,
    pub label: String,
    pub is_dark: bool,
    pub radius_px: f32,
    pub sans_font: String,
    pub heading_font: String,
    pub mono_font: String,
    pub bg_app: Rgba,
    pub bg_rail: Rgba,
    pub bg_pane: Rgba,
    pub bg_card: Rgba,
    pub bg_elevated: Rgba,
    pub bg_hover: Rgba,
    pub bg_input: Rgba,
    pub border_subtle: Rgba,
    pub border_strong: Rgba,
    pub ink_primary: Rgba,
    pub ink_secondary: Rgba,
    pub ink_muted: Rgba,
    pub accent: Rgba,
    pub accent_fg: Rgba,
    pub accent_soft: Rgba,
    pub status_pass: Rgba,
    pub status_pass_bg: Rgba,
    pub status_pass_fg: Rgba,
    pub status_warn: Rgba,
    pub status_warn_bg: Rgba,
    pub status_danger: Rgba,
    pub status_danger_bg: Rgba,
    pub status_review: Rgba,
    pub status_review_bg: Rgba,
    pub status_active: Rgba,
    pub status_active_bg: Rgba,
    pub diff_add_bg: Rgba,
    pub diff_add_ink: Rgba,
    pub diff_del_bg: Rgba,
    pub diff_del_ink: Rgba,
}

#[derive(Debug, Clone)]
pub struct DesignSystem {
    pub schema_version: String,
    pub layout: LayoutMetrics,
    pub spacing: SpacingScale,
    pub typography: TypographyScale,
    pub forge_dark: ThemePalette,
    pub drafting_table: ThemePalette,
}

impl DesignSystem {
    /// Load and validate all semantic tokens from the embedded `contracts/design-tokens.json`.
    pub fn from_embedded() -> Result<Self, String> {
        let raw: RawDesignTokens = serde_json::from_str(DESIGN_TOKENS_JSON)
            .map_err(|e| format!("failed parsing embedded design-tokens.json: {e}"))?;

        let raw_dark = raw
            .themes
            .get(&raw.default_dark_theme)
            .ok_or_else(|| format!("missing dark theme {:?}", raw.default_dark_theme))?;
        let raw_light = raw
            .themes
            .get(&raw.default_light_theme)
            .ok_or_else(|| format!("missing light theme {:?}", raw.default_light_theme))?;

        Ok(Self {
            schema_version: raw.schema_version,
            layout: LayoutMetrics {
                rail_width: raw.layout_px.rail_width,
                left_pane_default_percent: raw.layout_px.left_pane_default_percent,
                left_pane_min_width: raw.layout_px.left_pane_min_width,
                right_pane_min_width: raw.layout_px.right_pane_min_width,
                titlebar_height: raw.layout_px.titlebar_height,
            },
            spacing: SpacingScale {
                xs: raw.spacing_px.xs,
                sm: raw.spacing_px.sm,
                md: raw.spacing_px.md,
                lg: raw.spacing_px.lg,
                xl: raw.spacing_px.xl,
                xxl: raw.spacing_px.xxl,
            },
            typography: TypographyScale {
                xs: raw.typography_px.xs,
                sm: raw.typography_px.sm,
                base: raw.typography_px.base,
                md: raw.typography_px.md,
                lg: raw.typography_px.lg,
                xl: raw.typography_px.xl,
            },
            forge_dark: build_palette(ThemeId::ForgeDark, raw_dark)?,
            drafting_table: build_palette(ThemeId::DraftingTable, raw_light)?,
        })
    }

    pub fn palette(&self, id: ThemeId) -> &ThemePalette {
        match id {
            ThemeId::ForgeDark => &self.forge_dark,
            ThemeId::DraftingTable => &self.drafting_table,
        }
    }
}

pub fn parse_rgba_u32(hex: &str) -> Result<Rgba, String> {
    let stripped = hex
        .strip_prefix("0x")
        .or_else(|| hex.strip_prefix("0X"))
        .ok_or_else(|| format!("expected 0x-prefixed rgba_u32 token, got {hex:?}"))?;
    let value =
        u32::from_str_radix(stripped, 16).map_err(|e| format!("invalid hex {hex:?}: {e}"))?;
    Ok(rgba(value))
}

fn pick_color(colors: &BTreeMap<String, RawColorToken>, key: &str) -> Result<Rgba, String> {
    let entry = colors
        .get(key)
        .ok_or_else(|| format!("missing color token {key:?}"))?;
    parse_rgba_u32(&entry.rgba_u32)
}

fn build_palette(id: ThemeId, raw: &RawThemeSpec) -> Result<ThemePalette, String> {
    Ok(ThemePalette {
        id,
        label: raw.label.clone(),
        is_dark: raw.appearance == "dark",
        radius_px: raw.radius_px,
        sans_font: raw.fonts.sans.clone(),
        heading_font: raw.fonts.heading.clone(),
        mono_font: raw.fonts.mono.clone(),
        bg_app: pick_color(&raw.colors, "bg_app")?,
        bg_rail: pick_color(&raw.colors, "bg_rail")?,
        bg_pane: pick_color(&raw.colors, "bg_pane")?,
        bg_card: pick_color(&raw.colors, "bg_card")?,
        bg_elevated: pick_color(&raw.colors, "bg_elevated")?,
        bg_hover: pick_color(&raw.colors, "bg_hover")?,
        bg_input: pick_color(&raw.colors, "bg_input")?,
        border_subtle: pick_color(&raw.colors, "border_subtle")?,
        border_strong: pick_color(&raw.colors, "border_strong")?,
        ink_primary: pick_color(&raw.colors, "ink_primary")?,
        ink_secondary: pick_color(&raw.colors, "ink_secondary")?,
        ink_muted: pick_color(&raw.colors, "ink_muted")?,
        accent: pick_color(&raw.colors, "accent")?,
        accent_fg: pick_color(&raw.colors, "accent_fg")?,
        accent_soft: pick_color(&raw.colors, "accent_soft")?,
        status_pass: pick_color(&raw.colors, "status_pass")?,
        status_pass_bg: pick_color(&raw.colors, "status_pass_bg")?,
        status_pass_fg: pick_color(&raw.colors, "status_pass_fg")?,
        status_warn: pick_color(&raw.colors, "status_warn")?,
        status_warn_bg: pick_color(&raw.colors, "status_warn_bg")?,
        status_danger: pick_color(&raw.colors, "status_danger")?,
        status_danger_bg: pick_color(&raw.colors, "status_danger_bg")?,
        status_review: pick_color(&raw.colors, "status_review")?,
        status_review_bg: pick_color(&raw.colors, "status_review_bg")?,
        status_active: pick_color(&raw.colors, "status_active")?,
        status_active_bg: pick_color(&raw.colors, "status_active_bg")?,
        diff_add_bg: pick_color(&raw.colors, "diff_add_bg")?,
        diff_add_ink: pick_color(&raw.colors, "diff_add_ink")?,
        diff_del_bg: pick_color(&raw.colors, "diff_del_bg")?,
        diff_del_ink: pick_color(&raw.colors, "diff_del_ink")?,
    })
}

#[derive(Deserialize)]
struct RawDesignTokens {
    schema_version: String,
    default_dark_theme: String,
    default_light_theme: String,
    layout_px: RawLayoutPx,
    spacing_px: RawSpacingPx,
    typography_px: RawTypographyPx,
    themes: BTreeMap<String, RawThemeSpec>,
}

#[derive(Deserialize)]
struct RawLayoutPx {
    rail_width: f32,
    left_pane_default_percent: f32,
    left_pane_min_width: f32,
    right_pane_min_width: f32,
    titlebar_height: f32,
}

#[derive(Deserialize)]
struct RawSpacingPx {
    xs: f32,
    sm: f32,
    md: f32,
    lg: f32,
    xl: f32,
    #[serde(rename = "2xl")]
    xxl: f32,
}

#[derive(Deserialize)]
struct RawTypographyPx {
    xs: f32,
    sm: f32,
    base: f32,
    md: f32,
    lg: f32,
    xl: f32,
}

#[derive(Deserialize)]
struct RawFonts {
    sans: String,
    heading: String,
    mono: String,
}

#[derive(Deserialize)]
struct RawColorToken {
    rgba_u32: String,
}

#[derive(Deserialize)]
struct RawThemeSpec {
    label: String,
    appearance: String,
    radius_px: f32,
    fonts: RawFonts,
    colors: BTreeMap<String, RawColorToken>,
}
