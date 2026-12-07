import { act, renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useTheme } from "../theme/useTheme";

describe("useTheme", () => {
  it("defaults to system preference and toggles cleanly between Forge Dark and Drafting Table", () => {
    const matchMediaMock = vi.fn().mockImplementation((query: string) => ({
      matches: query.includes("light") ? false : false,
      media: query,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }));
    vi.stubGlobal("matchMedia", matchMediaMock);

    const { result } = renderHook(() => useTheme());
    expect(result.current.resolvedTheme).toBe("forge_dark");
    expect(document.documentElement.dataset.theme).toBe("forge_dark");

    act(() => {
      result.current.toggleTheme();
    });
    expect(result.current.resolvedTheme).toBe("drafting_table");
    expect(document.documentElement.dataset.theme).toBe("drafting_table");
    expect(window.localStorage.getItem("anvil.ui.theme.v2")).toBe("drafting_table");

    act(() => {
      result.current.toggleTheme();
    });
    expect(result.current.resolvedTheme).toBe("forge_dark");
    expect(document.documentElement.dataset.theme).toBe("forge_dark");

    vi.unstubAllGlobals();
  });

  it("honors light system preference when no override is stored", () => {
    const matchMediaMock = vi.fn().mockImplementation(() => ({
      matches: true,
      media: "(prefers-color-scheme: light)",
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }));
    vi.stubGlobal("matchMedia", matchMediaMock);

    const { result } = renderHook(() => useTheme());
    expect(result.current.preference).toBe("system");
    expect(result.current.resolvedTheme).toBe("drafting_table");
    expect(document.documentElement.dataset.theme).toBe("drafting_table");

    vi.unstubAllGlobals();
  });
});
