import { useCallback, useEffect, useState } from "react";

export type ThemeId = "forge_dark" | "drafting_table";
export type ThemePreference = ThemeId | "system";

const THEME_STORAGE_KEY = "anvil.ui.theme.v2";

function detectSystemTheme(): ThemeId {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
    return "forge_dark";
  }
  return window.matchMedia("(prefers-color-scheme: light)").matches
    ? "drafting_table"
    : "forge_dark";
}

function readStoredPreference(): ThemePreference {
  if (typeof window === "undefined") {
    return "system";
  }
  try {
    const raw = window.localStorage.getItem(THEME_STORAGE_KEY);
    if (raw === "forge_dark" || raw === "drafting_table" || raw === "system") {
      return raw;
    }
  } catch {
    // Ignore storage denial in restricted contexts.
  }
  return "system";
}

export interface UseThemeResult {
  preference: ThemePreference;
  resolvedTheme: ThemeId;
  setPreference: (next: ThemePreference) => void;
  toggleTheme: () => void;
}

export function useTheme(): UseThemeResult {
  const [preference, setPreferenceState] = useState<ThemePreference>(() => readStoredPreference());
  const [systemTheme, setSystemTheme] = useState<ThemeId>(() => detectSystemTheme());

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
      return;
    }
    const media = window.matchMedia("(prefers-color-scheme: light)");
    const handleChange = (event: MediaQueryListEvent) => {
      setSystemTheme(event.matches ? "drafting_table" : "forge_dark");
    };
    setSystemTheme(media.matches ? "drafting_table" : "forge_dark");
    media.addEventListener("change", handleChange);
    return () => media.removeEventListener("change", handleChange);
  }, []);

  const resolvedTheme: ThemeId = preference === "system" ? systemTheme : preference;

  useEffect(() => {
    if (typeof document !== "undefined") {
      document.documentElement.dataset.theme = resolvedTheme;
    }
  }, [resolvedTheme]);

  const setPreference = useCallback((next: ThemePreference) => {
    setPreferenceState(next);
    if (typeof window !== "undefined") {
      try {
        window.localStorage.setItem(THEME_STORAGE_KEY, next);
      } catch {
        // Ignore storage write errors cleanly.
      }
    }
  }, []);

  const toggleTheme = useCallback(() => {
    setPreference(resolvedTheme === "forge_dark" ? "drafting_table" : "forge_dark");
  }, [resolvedTheme, setPreference]);

  return { preference, resolvedTheme, setPreference, toggleTheme };
}
