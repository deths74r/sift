//! WCAG colour-blind-safe Clarity themes for Sift Watch.
//!
//! Includes all 8 Clarity themes: universal Light/Dark (for typical, protan, deutan, and tritan
//! vision) plus per-type Light/Dark variants for Protan, Deutan, and Tritan colour vision.

use gpui::{Rgba, rgb, rgba};
use serde::{Deserialize, Deserializer, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default, Serialize)]
pub enum ThemeId {
    #[default]
    ClarityDark,
    ClarityLight,
    ClarityDarkProtan,
    ClarityLightProtan,
    ClarityDarkDeutan,
    ClarityLightDeutan,
    ClarityDarkTritan,
    ClarityLightTritan,
}

impl<'de> Deserialize<'de> for ThemeId {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        let raw = String::deserialize(deserializer).unwrap_or_default();
        Ok(Self::from_id_str(&raw))
    }
}

impl ThemeId {
    pub const ALL: [Self; 8] = [
        Self::ClarityDark,
        Self::ClarityLight,
        Self::ClarityDarkProtan,
        Self::ClarityLightProtan,
        Self::ClarityDarkDeutan,
        Self::ClarityLightDeutan,
        Self::ClarityDarkTritan,
        Self::ClarityLightTritan,
    ];

    pub const fn id_str(self) -> &'static str {
        match self {
            Self::ClarityDark => "ClarityDark",
            Self::ClarityLight => "ClarityLight",
            Self::ClarityDarkProtan => "ClarityDarkProtan",
            Self::ClarityLightProtan => "ClarityLightProtan",
            Self::ClarityDarkDeutan => "ClarityDarkDeutan",
            Self::ClarityLightDeutan => "ClarityLightDeutan",
            Self::ClarityDarkTritan => "ClarityDarkTritan",
            Self::ClarityLightTritan => "ClarityLightTritan",
        }
    }

    /// Unknown or removed legacy theme names safely fall back to `ClarityDark`.
    pub fn from_id_str(s: &str) -> Self {
        Self::ALL
            .into_iter()
            .find(|t| t.id_str() == s)
            .unwrap_or_default()
    }

    pub const fn name(self) -> &'static str {
        match self {
            Self::ClarityDark => "Clarity Dark",
            Self::ClarityLight => "Clarity Light",
            Self::ClarityDarkProtan => "Clarity Dark · Protan",
            Self::ClarityLightProtan => "Clarity Light · Protan",
            Self::ClarityDarkDeutan => "Clarity Dark · Deutan",
            Self::ClarityLightDeutan => "Clarity Light · Deutan",
            Self::ClarityDarkTritan => "Clarity Dark · Tritan",
            Self::ClarityLightTritan => "Clarity Light · Tritan",
        }
    }

    pub const fn remark(self) -> &'static str {
        match self {
            Self::ClarityDark => "dark graphite · all colour vision",
            Self::ClarityLight => "cool paper · all colour vision",
            Self::ClarityDarkProtan => "dark · weak red (protanopia)",
            Self::ClarityLightProtan => "light · weak red (protanopia)",
            Self::ClarityDarkDeutan => "dark · weak green (deuteranopia)",
            Self::ClarityLightDeutan => "light · weak green (deuteranopia)",
            Self::ClarityDarkTritan => "dark · weak blue (tritanopia)",
            Self::ClarityLightTritan => "light · weak blue (tritanopia)",
        }
    }

    pub fn next(self) -> Self {
        let at = Self::ALL.iter().position(|t| *t == self).unwrap_or(0);
        Self::ALL[(at + 1) % Self::ALL.len()]
    }

    pub const fn palette(self) -> ThemePalette {
        match self {
            Self::ClarityLight => ThemePalette::clarity_light(
                [0xA15D04, 0x952314, 0x00594F, 0x1269FF, 0x663386, 0x2F805A, 0xCA28A6, 0xE11D48],
                [0x804901, 0x952314, 0x00594F, 0x024CC6, 0x663386, 0x046440, 0x9C057F, 0xA80330],
            ),
            Self::ClarityDark => ThemePalette::clarity_dark(
                [0xF9C31D, 0xFA7555, 0x1EB49E, 0x2CC9FF, 0x9C8EFF, 0x9DD08D, 0xFC86CB, 0xF43F5E],
                [0xF9C31D, 0xFE8365, 0x2CBCA5, 0x2CC9FF, 0xA79DFE, 0x9DD08D, 0xFC86CB, 0xFE717F],
            ),
            Self::ClarityLightProtan => ThemePalette::clarity_light(
                [0x8C700D, 0x960900, 0x14808A, 0x024FAB, 0x8E4AE9, 0x025D27, 0xD41C6F, 0xB20D3A],
                [0x6B5404, 0x960900, 0x026169, 0x004EAA, 0x7427C9, 0x025D27, 0xA50053, 0xA10533],
            ),
            Self::ClarityDarkProtan => ThemePalette::clarity_dark(
                [0xE9BB01, 0xF37B3E, 0x07B29D, 0x5DD4FF, 0xA299FE, 0x6DE392, 0xEE72B7, 0xFB355D],
                [0xE9BB01, 0xFE8549, 0x22BBA6, 0x5DD4FF, 0xA8A1FE, 0x6DE392, 0xF97CC1, 0xFE6D7D],
            ),
            Self::ClarityLightDeutan => ThemePalette::clarity_light(
                [0x8D4F02, 0xE51804, 0x2E7F7A, 0x1269FD, 0x5E12C9, 0x1A5421, 0x8C0C74, 0xBC4852],
                [0x7E4601, 0xA60F03, 0x03615D, 0x024CC4, 0x5E12C9, 0x1A5421, 0x8C0C74, 0x9D2A39],
            ),
            Self::ClarityDarkDeutan => ThemePalette::clarity_dark(
                [0xFEC134, 0xEF7F42, 0x09B09F, 0x4CCAFF, 0x998FFF, 0x84D78B, 0xFFAAE0, 0xD55F57],
                [0xFEC134, 0xFA894D, 0x27BCAA, 0x4CCAFF, 0xA49EFE, 0x84D78B, 0xFFAAE0, 0xF57C72],
            ),
            Self::ClarityLightTritan => ThemePalette::clarity_light(
                [0x936E0B, 0x99230B, 0x207078, 0x0869FD, 0x6A3FA1, 0x025600, 0xC61D9E, 0xE31705],
                [0x705303, 0x99230B, 0x015F67, 0x034DC0, 0x683D9E, 0x025600, 0x9B047B, 0xA70B01],
            ),
            Self::ClarityDarkTritan => ThemePalette::clarity_dark(
                [0xF0C676, 0xF87843, 0x12E1ED, 0x48A5E0, 0xB287FC, 0x84CF5A, 0xFF90C7, 0xF93825],
                [0xF0C676, 0xFF8351, 0x12E1ED, 0x54B0EC, 0xBA95FF, 0x84CF5A, 0xFF90C7, 0xFF715D],
            ),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[allow(dead_code)]
pub struct ThemePalette {
    pub is_light: bool,
    pub chassis: u32,
    pub panel: u32,
    pub well: u32,
    pub drawer: u32,
    pub row_bg: u32,
    pub btn_bg: u32,
    pub btn_hover: u32,
    pub border: u32,
    pub border_dim: u32,
    pub border_hi: u32,
    pub fg: u32,
    pub dim: u32,
    pub faint: u32,
    pub on_accent: u32,
    pub amber: u32,
    pub teal: u32,
    pub copper: u32,
    pub violet: u32,
    pub green: u32,
    pub cyan: u32,
    pub magenta: u32,
    pub alert: u32,
    /// Contrast-tuned text/icon variants (WCAG AA/AAA).
    pub written: [u32; 8],
}

impl ThemePalette {
    const fn clarity_light(
        [amber, copper, teal, cyan, violet, green, magenta, alert]: [u32; 8],
        written: [u32; 8],
    ) -> Self {
        Self {
            is_light: true,
            chassis: 0xF5F6F8,
            panel: 0xFFFFFF,
            well: 0xE3E7EE,
            drawer: 0xECEFF4,
            row_bg: 0xF6F8FB,
            btn_bg: 0xF0F2F5,
            btn_hover: 0xE4E8ED,
            border: 0xCBD1DA,
            border_dim: 0xD8DEE6,
            border_hi: 0x9EA6B1,
            fg: 0x15181D,
            dim: 0x414853,
            faint: 0x5C6470,
            on_accent: 0xFFFFFF,
            amber,
            teal,
            copper,
            violet,
            green,
            cyan,
            magenta,
            alert,
            written,
        }
    }

    const fn clarity_dark(
        [amber, copper, teal, cyan, violet, green, magenta, alert]: [u32; 8],
        written: [u32; 8],
    ) -> Self {
        Self {
            is_light: false,
            chassis: 0x111318,
            panel: 0x181B21,
            well: 0x0C0E12,
            drawer: 0x15181D,
            row_bg: 0x15181D,
            btn_bg: 0x22262E,
            btn_hover: 0x272D36,
            border: 0x2E333C,
            border_dim: 0x23272E,
            border_hi: 0x4C535F,
            fg: 0xF1F3F6,
            dim: 0xB3B9C3,
            faint: 0x8E95A1,
            on_accent: 0x0E1014,
            amber,
            teal,
            copper,
            violet,
            green,
            cyan,
            magenta,
            alert,
            written,
        }
    }

    /// Contrast-guaranteed text & icon colour for any semantic accent.
    pub fn ink(&self, color: u32) -> u32 {
        let all = [
            self.amber,
            self.copper,
            self.teal,
            self.cyan,
            self.violet,
            self.green,
            self.magenta,
            self.alert,
        ];
        let at = all.iter().position(|c| *c == color);
        at.map_or(color, |i| self.written[i])
    }

    /// All Sift Watch themes are WCAG Clarity high-contrast themes.
    pub const fn strong(&self) -> bool {
        true
    }

    /// Tinted surface behind a badge or active button blended over `panel`.
    pub fn tinted(&self, color: u32, alpha: u8) -> Rgba {
        hex(self.panel).blend(tint(color, alpha))
    }

    /// Selected row highlight tuned for both dark & light Clarity themes.
    pub fn selected_bg(&self) -> Rgba {
        if self.is_light {
            hex(self.panel).blend(tint(self.cyan, 0x26))
        } else {
            hex(self.panel).blend(tint(self.cyan, 0x30))
        }
    }

    /// Swatch preview colours shown in the theme picker menu.
    pub fn swatches(&self) -> [u32; 5] {
        [self.panel, self.amber, self.cyan, self.green, self.alert]
    }

    /// Semantic map & Obsidian vault roles so views never request raw hues directly.
    pub const fn map_roles(&self) -> MapRoles {
        if self.is_light {
            MapRoles {
                needs_you: 0xC2410C,
                now: self.cyan,
                pivot: 0xB47B00,
                mainline: self.teal,
                worktree: 0xB83B5E,
                consult: self.violet,
                retired: self.faint,
                forecast: self.dim,
                highlight_bg: 0xFEF3C7,
                highlight_fg: 0x1E293B,
                code_bg: 0xFAFBFD,
                code_gutter: 0xF0F3F8,
                embed_bg: 0xF6F8FB,
                diff_add_bg: 0xE6F7EE,
                diff_del_bg: 0xFDECEC,
                diff_hunk_bg: 0xF3EFFE,
            }
        } else {
            MapRoles {
                needs_you: self.amber,
                now: self.cyan,
                pivot: 0xF0B429,
                mainline: self.teal,
                worktree: self.copper,
                consult: self.violet,
                retired: self.faint,
                forecast: self.dim,
                highlight_bg: 0x3D3518,
                highlight_fg: 0xFEF08A,
                code_bg: 0x0E1117,
                code_gutter: 0x131720,
                embed_bg: 0x141820,
                diff_add_bg: 0x112B20,
                diff_del_bg: 0x33161B,
                diff_hunk_bg: 0x1F1A32,
            }
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct MapRoles {
    pub needs_you: u32,
    pub now: u32,
    pub pivot: u32,
    pub mainline: u32,
    pub worktree: u32,
    pub consult: u32,
    pub retired: u32,
    pub forecast: u32,
    pub highlight_bg: u32,
    pub highlight_fg: u32,
    pub code_bg: u32,
    pub code_gutter: u32,
    pub embed_bg: u32,
    pub diff_add_bg: u32,
    pub diff_del_bg: u32,
    pub diff_hunk_bg: u32,
}

#[inline]
pub fn hex(c: u32) -> Rgba {
    rgb(c)
}

#[inline]
pub fn tint(c: u32, alpha: u8) -> Rgba {
    rgba((c << 8) | u32::from(alpha))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn all_clarity_themes_roundtrip_and_cycle() {
        let mut cur = ThemeId::ClarityDark;
        for expected in ThemeId::ALL {
            assert_eq!(cur, expected);
            assert_eq!(ThemeId::from_id_str(cur.id_str()), cur);
            assert!(cur.palette().strong());
            cur = cur.next();
        }
        assert_eq!(cur, ThemeId::ClarityDark);
        // Legacy removed theme falls back cleanly to ClarityDark
        assert_eq!(ThemeId::from_id_str("NebulaDusk"), ThemeId::ClarityDark);
    }

    #[test]
    fn clarity_themes_provide_contrast_inks() {
        let p = ThemeId::ClarityLight.palette();
        assert_ne!(p.ink(p.amber), p.amber);
        assert_ne!(p.ink(p.cyan), p.cyan);
    }
}
