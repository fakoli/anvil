import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { AnvilApiClient } from "../api/client";
import type {
  GlobalSettingsResponseV2,
  HarnessesResponseV2,
  SettingsUpdatePreviewRequestV2,
} from "../api/schema.generated";
import type { FrontierEventSourceLike } from "../api/useFrontierEvents";
import { SettingsModal } from "../components/SettingsModal";

const REPO_ID = "111111111111111111111111";

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function passiveSource(): FrontierEventSourceLike {
  return {
    onopen: null,
    onmessage: null,
    onerror: null,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    close: vi.fn(),
  };
}

function sampleHarnesses(overrides?: Partial<HarnessesResponseV2>): HarnessesResponseV2 {
  return {
    api_version: "2.0",
    active_provider: "agent-sdk",
    llm_allow_api: false,
    harnesses: [
      {
        id: "agent-sdk",
        label: "Claude Code (Subscription)",
        billing_mode: "subscription",
        recommended: true,
        available: true,
        configured: true,
        status_detail: "claude CLI found on PATH (subscription)",
        supports_reasoning_effort: true,
        supports_tiers: true,
      },
      {
        id: "codex",
        label: "Codex CLI (Subscription)",
        billing_mode: "subscription",
        recommended: true,
        available: false,
        configured: false,
        status_detail: "codex binary missing on PATH; install Codex CLI and sign in.",
        supports_reasoning_effort: true,
        supports_tiers: false,
      },
      {
        id: "agy",
        label: "Antigravity CLI (Subscription)",
        billing_mode: "subscription",
        recommended: true,
        available: true,
        configured: false,
        status_detail: "agy CLI found on PATH (subscription)",
        supports_reasoning_effort: true,
        supports_tiers: false,
      },
      {
        id: "anthropic",
        label: "Anthropic API (API Token)",
        billing_mode: "api_token",
        recommended: false,
        available: false,
        configured: false,
        status_detail: "Disabled while llm_allow_api is false; set ANTHROPIC_API_KEY and opt in.",
        supports_reasoning_effort: true,
        supports_tiers: true,
      },
      {
        id: "bedrock",
        label: "AWS Bedrock (API Token)",
        billing_mode: "api_token",
        recommended: false,
        available: false,
        configured: false,
        status_detail: "AWS Bedrock disabled until llm_allow_api is enabled.",
        supports_reasoning_effort: true,
        supports_tiers: true,
      },
    ],
    ...overrides,
  };
}

function sampleSettings(overrides?: Partial<GlobalSettingsResponseV2>): GlobalSettingsResponseV2 {
  return {
    api_version: "2.0",
    exists: true,
    writable: true,
    llm_provider: "agent-sdk",
    llm_allow_api: false,
    llm_model: "claude-opus-4-6",
    llm_tier: "opus",
    llm_reasoning_effort: "medium",
    auto_expand: true,
    auto_expand_threshold: 4,
    score_ceiling: 4,
    default_actor: "fakoli",
    bedrock_region: null,
    bedrock_profile: null,
    custom_base_url: null,
    custom_api_key_env: null,
    config_digest: "a".repeat(64),
    ...overrides,
  };
}

describe("SettingsModal and Global Settings integration", () => {
  it("groups subscription harnesses above opt-in API providers, surfaces actionable missing-binary guidance, and persists Preview -> Confirm with clear_fields", async () => {
    let currentSettings = sampleSettings();
    const capturedPreviews: SettingsUpdatePreviewRequestV2[] = [];

    const fetchMock = vi.fn<typeof fetch>().mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/v2/settings") && (!init?.method || init.method === "GET")) {
        return jsonResponse(currentSettings);
      }
      if (url.endsWith("/api/v2/harnesses")) {
        return jsonResponse(sampleHarnesses());
      }
      if (url.endsWith("/api/v2/settings/preview")) {
        const body = JSON.parse(String(init?.body ?? "{}")) as SettingsUpdatePreviewRequestV2;
        capturedPreviews.push(body);
        return jsonResponse({
          api_version: "2.0",
          preview_id: "s".repeat(43),
          expires_at: "2026-12-07T23:00:00Z",
          actor: "fakoli",
          requires_confirmation: true,
          summary: "Update 3 global setting(s): llm_model, llm_provider, llm_reasoning_effort",
          diff_keys: ["llm_model", "llm_provider", "llm_reasoning_effort"],
          expected_config_digest: currentSettings.config_digest,
        });
      }
      if (url.endsWith("/api/v2/settings/confirm")) {
        currentSettings = sampleSettings({
          llm_provider: "agy",
          llm_model: null,
          llm_reasoning_effort: "high",
          config_digest: "b".repeat(64),
        });
        return jsonResponse({
          api_version: "2.0",
          updated_keys: ["llm_model", "llm_provider", "llm_reasoning_effort"],
          settings: currentSettings,
        });
      }
      return jsonResponse({ ok: false, error: { code: "not_found", message: url } }, 404);
    });

    const client = new AnvilApiClient({ fetchImpl: fetchMock, csrfToken: "csrf-123" });
    const onSaved = vi.fn();

    render(<SettingsModal open client={client} onClose={vi.fn()} onSaved={onSaved} />);

    const dialog = await screen.findByRole("dialog", { name: /global settings/i });
    const headings = within(dialog).getAllByRole("heading", { level: 3 });
    expect(headings[0]?.textContent).toMatch(/Subscription Harnesses \(Recommended\)/i);
    expect(headings[1]?.textContent).toMatch(/API-Token Providers \(Opt-in \/ Discouraged\)/i);

    // Missing CLI binary & disabled llm_allow_api show actionable messages
    expect(
      within(dialog).getByText(/codex binary missing on PATH; install Codex CLI and sign in/i),
    ).toBeTruthy();
    expect(within(dialog).getByText(/API-token providers are disabled/i)).toBeTruthy();

    const anthropicCard = within(dialog).getByRole("button", {
      name: /Anthropic API/i,
    }) as HTMLButtonElement;
    expect(anthropicCard.disabled).toBe(true);

    // Select Antigravity CLI, clear llm_model, raise reasoning effort -> Preview -> Confirm
    fireEvent.click(within(dialog).getByRole("button", { name: /Antigravity CLI/i }));
    fireEvent.change(within(dialog).getByLabelText(/Model Override/i), { target: { value: "" } });
    fireEvent.change(within(dialog).getByLabelText(/Reasoning Effort/i), {
      target: { value: "high" },
    });

    fireEvent.click(within(dialog).getByRole("button", { name: /Preview Changes/i }));
    await within(dialog).findByText(/Preview ready:/i);

    expect(capturedPreviews).toHaveLength(1);
    expect(capturedPreviews[0]).toEqual({
      llm_provider: "agy",
      llm_reasoning_effort: "high",
      clear_fields: ["llm_model"],
      expected_config_digest: "a".repeat(64),
    });

    fireEvent.click(within(dialog).getByRole("button", { name: /Confirm Save/i }));
    await waitFor(() => {
      expect(onSaved).toHaveBeenCalledTimes(1);
    });
    expect(
      within(dialog).getByText(/Saved llm_model, llm_provider, llm_reasoning_effort/i),
    ).toBeTruthy();
  });

  it("handles read-only server mode and 409 settings_conflict reload recovery", async () => {
    let settingsResponse = sampleSettings({ writable: false });
    let conflictPhase = false;

    const fetchMock = vi.fn<typeof fetch>().mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/v2/settings") && (!init?.method || init.method === "GET")) {
        return jsonResponse(settingsResponse);
      }
      if (url.endsWith("/api/v2/harnesses")) {
        return jsonResponse(sampleHarnesses());
      }
      if (url.endsWith("/api/v2/settings/preview")) {
        if (conflictPhase) {
          return jsonResponse(
            {
              ok: false,
              error: { code: "settings_conflict", message: "Changed on disk." },
            },
            409,
          );
        }
        return jsonResponse({
          api_version: "2.0",
          preview_id: "c".repeat(43),
          expires_at: "2026-12-07T23:00:00Z",
          actor: "fakoli",
          requires_confirmation: true,
          summary: "Update 1 global setting(s): llm_provider",
          diff_keys: ["llm_provider"],
          expected_config_digest: settingsResponse.config_digest,
        });
      }
      return jsonResponse({ ok: false, error: { code: "not_found", message: url } }, 404);
    });

    const client = new AnvilApiClient({ fetchImpl: fetchMock, csrfToken: "csrf-123" });
    const { rerender } = render(<SettingsModal open client={client} onClose={vi.fn()} />);

    const roDialog = await screen.findByRole("dialog", { name: /global settings/i });
    expect(within(roDialog).getByText(/Read-only workbench server/i)).toBeTruthy();
    expect(
      (within(roDialog).getByRole("button", { name: /Preview Changes/i }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);

    // Re-open in writable mode and trigger 409 conflict
    settingsResponse = sampleSettings({ writable: true });
    conflictPhase = true;
    rerender(<SettingsModal open={false} client={client} onClose={vi.fn()} />);
    rerender(<SettingsModal open client={client} onClose={vi.fn()} />);

    const rwDialog = await screen.findByRole("dialog", { name: /global settings/i });
    fireEvent.click(await within(rwDialog).findByRole("button", { name: /Antigravity CLI/i }));
    fireEvent.click(within(rwDialog).getByRole("button", { name: /Preview Changes/i }));

    await within(rwDialog).findByText(/settings_conflict: Changed on disk\./i);
    const reloadBtn = within(rwDialog).getByRole("button", { name: /Reload Latest/i });
    settingsResponse = sampleSettings({ writable: true, config_digest: "d".repeat(64) });
    fireEvent.click(reloadBtn);

    await waitFor(() => {
      expect(within(rwDialog).getByText(/digest dddddddddddd/i)).toBeTruthy();
    });
  });

  it("opens from the NavigationRail Settings button inside App", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v2/catalog")) {
        return jsonResponse({
          api_version: "2.0",
          machine: { id: "local", kind: "local", label: "dark-linux" },
          workflow: { enabled: true, actor: "fakoli", source: "cli", versions: {}, actions: {} },
          csrf_token: "csrf-app-1",
          repositories: [
            {
              id: REPO_ID,
              label: "anvil",
              project_id: "anvil",
              expected_schema_version: 28,
              native_writer: true,
              writable: true,
            },
          ],
        });
      }
      if (url.endsWith("/api/v2/inbox")) {
        return jsonResponse({
          api_version: "2.0",
          observed_at: "2026-12-07T22:00:00Z",
          tasks: [],
          decisions: [],
          repository_errors: [],
          summary: {
            repositories_total: 1,
            repositories_ok: 1,
            repositories_failed: 0,
            needs_review_count: 0,
            decision_count: 0,
          },
        });
      }
      if (url.endsWith(`/api/v2/repositories/${REPO_ID}/snapshot`)) {
        return jsonResponse({
          api_version: "2.0",
          observed_at: "2026-12-07T22:00:00Z",
          machine: { id: "local", kind: "local", label: "dark-linux" },
          repository: {
            id: REPO_ID,
            label: "anvil",
            project_id: "anvil",
            expected_schema_version: 28,
            native_writer: true,
            writable: true,
          },
          snapshot: { payload: { prds: [], features: [], tasks: [] } },
          task_revisions: {},
          task_editability: {},
          workflow: { enabled: true, versions: {}, actions: {} },
        });
      }
      if (url.endsWith("/api/v2/settings")) {
        return jsonResponse(sampleSettings());
      }
      if (url.endsWith("/api/v2/harnesses")) {
        return jsonResponse(sampleHarnesses());
      }
      return jsonResponse({ ok: false, error: { code: "not_found", message: url } }, 404);
    });

    const client = new AnvilApiClient({ fetchImpl: fetchMock });
    render(<App client={client} createEventSource={() => passiveSource()} />);

    const openBtn = await screen.findByRole("button", { name: /Open global settings/i });
    fireEvent.click(openBtn);

    await screen.findByRole("dialog", { name: /Global Settings and Harnesses/i });
    expect(await screen.findByText(/Subscription Harnesses \(Recommended\)/i)).toBeTruthy();
  });
});
