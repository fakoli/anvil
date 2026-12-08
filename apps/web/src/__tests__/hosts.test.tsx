import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { AnvilApiClient } from "../api/client";
import type { FrontierEventSourceLike } from "../api/useFrontierEvents";
import {
  DEFAULT_HOST_BASE_URL,
  DEFAULT_HOST_LABEL,
  HOSTS_STORAGE_KEY,
  createDefaultHostStore,
  loadHostStore,
  mergeGatewayHosts,
  removeHostProfile,
  saveHostStore,
  selectActiveHost,
  upsertHostProfile,
  validateBearerToken,
  validateHostLabel,
  validateHostUrl,
} from "../state/hosts";

const REPO_A_ID = "aaaaaaaaaaaaaaaaaaaaaaaa";
const REPO_B_ID = "bbbbbbbbbbbbbbbbbbbbbbbb";

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

class ControlledEventSource implements FrontierEventSourceLike {
  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent<string>) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  private listeners = new Map<string, Set<EventListener>>();
  readonly close = vi.fn();

  constructor(readonly url: string) {}

  addEventListener(type: string, listener: EventListener): void {
    const bucket = this.listeners.get(type) ?? new Set<EventListener>();
    bucket.add(listener);
    this.listeners.set(type, bucket);
  }

  removeEventListener(type: string, listener: EventListener): void {
    this.listeners.get(type)?.delete(listener);
  }

  emitOpen(): void {
    this.onopen?.(new Event("open"));
  }

  emitFrontier(payload: unknown): void {
    const event = new MessageEvent("frontier", { data: JSON.stringify(payload) });
    for (const listener of this.listeners.get("frontier") ?? []) {
      listener(event);
    }
  }
}

describe("hosts state and URL validation", () => {
  it("accepts 127.0.0.1 HTTP loopback and explicit HTTPS origins while refusing unsafe URLs", () => {
    expect(validateHostUrl("http://127.0.0.1:8780/")).toEqual({
      ok: true,
      value: "http://127.0.0.1:8780",
    });
    expect(validateHostUrl("http://127.0.0.1")).toEqual({
      ok: true,
      value: "http://127.0.0.1",
    });
    expect(validateHostUrl("HTTPS://Primary.Example.Test:8443/")).toEqual({
      ok: true,
      value: "https://primary.example.test:8443",
    });
    expect(validateHostUrl("https://companion.example.test:443")).toEqual({
      ok: true,
      value: "https://companion.example.test",
    });
    expect(validateHostUrl("/hosts/companion-node")).toEqual({
      ok: true,
      value: "/hosts/companion-node",
    });

    const rejected = [
      "",
      "   ",
      "http://localhost:8780",
      "https://localhost:8780",
      "http://sub.localhost:8780",
      "http://0.0.0.0:8780",
      "http://[::1]:8780",
      "http://192.168.1.25:8780",
      "http://primary.example.test:8780",
      "ftp://primary.example.test",
      "javascript:alert(1)",
      "file:///etc/passwd",
      "https://user:secret@primary.example.test",
      "https://@primary.example.test",
      "https://primary.example.test/api",
      "https://primary.example.test?token=1",
      "https://primary.example.test#frag",
      "https://primary.example.test/?",
      "https://primary.example.test/#",
      "http://127.0.0.1\\@evil.example.test",
      "https://primary.example.test:0",
      "https://primary.example.test /bad",
      "https://localhost.:8452",
      "https://sub.localhost.:8452",
      "/hosts/local",
      "/hosts/../etc",
      "/hosts/bad/sub",
      "/other/path",
    ];
    for (const raw of rejected) {
      expect(validateHostUrl(raw).ok, `expected rejection for ${JSON.stringify(raw)}`).toBe(false);
    }
  });

  it("validates host labels and printable-ASCII bearer tokens", () => {
    expect(validateHostLabel("  Primary Node  ")).toEqual({ ok: true, value: "Primary Node" });
    expect(validateHostLabel("   ").ok).toBe(false);
    expect(validateHostLabel("a".repeat(129)).ok).toBe(false);

    expect(validateBearerToken("   ")).toEqual({ ok: true, value: null });
    expect(validateBearerToken("tok_abc-123.xyz")).toEqual({
      ok: true,
      value: "tok_abc-123.xyz",
    });
    expect(validateBearerToken("bad token").ok).toBe(false);
    expect(validateBearerToken("bad\ntoken").ok).toBe(false);
  });

  it("persists host profiles safely in localStorage without tokens and ignores tampered entries", () => {
    const initial = loadHostStore();
    expect(initial.hosts).toHaveLength(1);
    expect(initial.hosts[0]).toEqual({
      id: "local-controller",
      label: DEFAULT_HOST_LABEL,
      baseUrl: DEFAULT_HOST_BASE_URL,
    });

    // Tamper localStorage with unsafe URL, path prefix, and a stray token field.
    window.localStorage.setItem(
      HOSTS_STORAGE_KEY,
      JSON.stringify({
        activeHostId: "bad-http",
        hosts: [
          {
            id: "bad-http",
            label: "Unsafe HTTP",
            baseUrl: "http://remote.example.test:8780",
          },
          {
            id: "bad-localhost",
            label: "Localhost",
            baseUrl: "http://localhost:8780",
          },
          {
            id: "good-https",
            label: "Companion Node",
            baseUrl: "https://companion.example.test:8443/",
            bearerToken: "must-be-stripped",
          },
        ],
      }),
    );

    const loaded = loadHostStore();
    expect(loaded.activeHostId).toBe("good-https");
    expect(loaded.hosts).toEqual([
      {
        id: "good-https",
        label: "Companion Node",
        baseUrl: "https://companion.example.test:8443",
      },
    ]);
    expect("bearerToken" in loaded.hosts[0]!).toBe(false);

    // Corrupted JSON falls back cleanly to default store.
    window.localStorage.setItem(HOSTS_STORAGE_KEY, "{not-valid-json");
    expect(loadHostStore()).toEqual(createDefaultHostStore());
  });

  it("supports CRUD operations with duplicate URL checks and last-host guard", () => {
    let store = createDefaultHostStore();
    const added = upsertHostProfile(
      store,
      { label: "Primary Node", baseUrl: "https://primary.example.test/" },
      { activate: true },
    );
    expect(added.ok).toBe(true);
    if (!added.ok) return;
    store = saveHostStore(added.state);
    expect(store.hosts).toHaveLength(2);
    expect(store.activeHostId).toBe(added.host.id);

    // Duplicate URL under another host is rejected.
    const dup = upsertHostProfile(store, {
      label: "Duplicate",
      baseUrl: "https://primary.example.test:443",
    });
    expect(dup.ok).toBe(false);

    // Edit existing host in place.
    const edited = upsertHostProfile(store, {
      id: added.host.id,
      label: "Primary Node Renamed",
      baseUrl: "https://primary.example.test:9443",
    });
    expect(edited.ok).toBe(true);
    if (!edited.ok) return;
    store = edited.state;
    expect(store.hosts[1]?.baseUrl).toBe("https://primary.example.test:9443");

    // Select first host, then remove active/second host.
    store = selectActiveHost(store, "local-controller");
    expect(store.activeHostId).toBe("local-controller");
    const removedActive = removeHostProfile(store, "local-controller");
    expect(removedActive.ok).toBe(true);
    if (!removedActive.ok) return;
    store = removedActive.state;
    expect(store.hosts).toHaveLength(1);
    expect(store.activeHostId).toBe(added.host.id);

    // Cannot remove the last remaining host.
    const removedLast = removeHostProfile(store, added.host.id);
    expect(removedLast.ok).toBe(false);
  });
});

describe("AnvilApiClient endpoint, bearer token, and redirect security", () => {
  it("refuses unsafe baseUrl or invalid bearerToken and rejects HTTP redirects", async () => {
    expect(() => new AnvilApiClient({ baseUrl: "http://localhost:8780" })).toThrow(/localhost/i);
    expect(() => new AnvilApiClient({ baseUrl: "http://remote.example.test" })).toThrow(
      /127\.0\.0\.1/,
    );
    expect(() => new AnvilApiClient({ bearerToken: "bad token" })).toThrow(/printable ASCII/i);

    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        new Response(null, {
          status: 302,
          headers: { Location: "https://evil.example.test" },
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          api_version: "2.0",
          machine: { id: "primary", kind: "remote", label: "primary-node" },
          repositories: [],
          workflow: { enabled: false, actor: null, reason: "ro" },
          csrf_token: null,
        }),
      );

    const client = new AnvilApiClient({
      baseUrl: "https://primary.example.test/",
      bearerToken: "mem-tok-123",
      fetchImpl: fetchMock,
    });
    expect(client.getBaseUrl()).toBe("https://primary.example.test");
    expect(client.getEventsUrl()).toBe("https://primary.example.test/api/v2/events");

    await expect(client.getCatalog()).rejects.toMatchObject({
      code: "redirect_refused",
    });
    expect((fetchMock.mock.calls[0]?.[1] as RequestInit).redirect).toBe("error");
    expect((fetchMock.mock.calls[0]?.[1]?.headers as Record<string, string>)["Authorization"]).toBe(
      "Bearer mem-tok-123",
    );

    const catalog = await client.getCatalog();
    expect(catalog.machine.label).toBe("primary-node");
  });
});

describe("Host Switcher & HostManagerModal integration in App", () => {
  it("switches targets, tears down prior SSE, resets stale state, and loads target catalog/repos/inbox/settings", async () => {
    const sources: ControlledEventSource[] = [];
    const seenAuthHeaders: Array<{ url: string; auth: string | null }> = [];

    const fetchMock = vi.fn<typeof fetch>().mockImplementation(async (input, init) => {
      const url = String(input);
      const headers = (init?.headers ?? {}) as Record<string, string>;
      seenAuthHeaders.push({ url, auth: headers["Authorization"] ?? null });

      const isHostB = url.startsWith("https://companion.example.test:8443");
      if (isHostB) {
        if (url.endsWith("/api/v2/catalog")) {
          return jsonResponse({
            api_version: "2.0",
            machine: { id: "host-b", kind: "remote", label: "companion-node" },
            repositories: [
              {
                id: REPO_B_ID,
                label: "repo-companion",
                project_id: "proj-companion",
                expected_schema_version: 28,
                native_writer: true,
                writable: true,
              },
            ],
            workflow: { enabled: true, actor: "companion-op", reason: null },
            csrf_token: "csrf-host-b",
          });
        }
        if (url.endsWith("/api/v2/inbox")) {
          return jsonResponse({
            api_version: "2.0",
            observed_at: "2026-12-07T16:00:00Z",
            summary: {
              repositories_total: 1,
              repositories_ok: 1,
              repositories_failed: 0,
              needs_review_count: 5,
              decision_count: 0,
            },
            tasks: [],
            decisions: [],
            repository_errors: [],
          });
        }
        if (url.endsWith(`/api/v2/repositories/${REPO_B_ID}/snapshot`)) {
          return jsonResponse({
            api_version: "2.0",
            observed_at: "2026-12-07T16:00:00Z",
            machine: { id: "host-b", kind: "remote", label: "companion-node" },
            repository: {
              id: REPO_B_ID,
              label: "repo-companion",
              project_id: "proj-companion",
              expected_schema_version: 28,
              native_writer: true,
              writable: true,
            },
            snapshot: {
              payload: {
                prds: [{ ref: { prd_id: "default" }, title: "Companion PRD", status: "approved" }],
                features: [],
                tasks: [
                  {
                    ref: { prd_id: "default", task_id: "T099" },
                    local_id: "T099",
                    prd_ref: { prd_id: "default" },
                    title: "Companion Host Task",
                    status: "ready",
                    priority: "high",
                    dependency_refs: [],
                    acceptance_criteria: ["Runs on Companion"],
                  },
                ],
              },
            },
            task_revisions: { "default:T099": 1 },
            task_editability: {},
            workflow: { enabled: true, versions: {}, actions: {} },
          });
        }
        if (url.endsWith("/api/v2/host")) {
          return jsonResponse({
            api_version: "2.0",
            observed_at: "2026-12-07T16:00:00Z",
            host_label: "companion-node",
            machine: { id: "host-b", kind: "remote", label: "companion-node" },
            anvil_version: "0.2.9",
            schema_version: 28,
            enrolled_repositories: 1,
            write_policy: {
              allow_writes: true,
              actor: "companion-op",
              mode: "read_write",
              writable_repositories: 1,
              read_only_repositories: 0,
              allowed_origins_count: 1,
            },
            logs: [
              {
                timestamp: "2026-12-07T16:00:00Z",
                source: "controller",
                level: "info",
                action: "host.boot",
                actor: "companion-op",
                repository_label: "repo-companion",
                message: "Companion Node controller ready (redacted)",
              },
              {
                timestamp: "2026-12-07T15:59:00Z",
                source: "score_job",
                level: "warn",
                action: "score.queued",
                repository_label: "repo-companion",
                message: "Companion queued score run",
              },
            ],
            logs_truncated: false,
          });
        }
        if (url.endsWith("/api/v2/settings")) {
          return jsonResponse({
            api_version: "2.0",
            exists: true,
            writable: true,
            llm_provider: "codex",
            llm_allow_api: false,
            llm_model: "gpt-5.4",
            llm_tier: null,
            llm_reasoning_effort: "high",
            auto_expand: true,
            auto_expand_threshold: 4,
            score_ceiling: 3,
            default_actor: "companion-op",
            bedrock_region: null,
            bedrock_profile: null,
            custom_base_url: null,
            custom_api_key_env: null,
            config_digest: "b".repeat(64),
          });
        }
        if (url.endsWith("/api/v2/harnesses")) {
          return jsonResponse({
            api_version: "2.0",
            active_provider: "codex",
            llm_allow_api: false,
            harnesses: [
              {
                id: "codex",
                label: "Codex CLI (Subscription)",
                billing_mode: "subscription",
                recommended: true,
                available: true,
                configured: true,
                status_detail: "codex CLI found",
                supports_reasoning_effort: true,
                supports_tiers: false,
              },
            ],
          });
        }
      }

      // Host A (initial local controller)
      if (url.endsWith("/api/v2/catalog")) {
        return jsonResponse({
          api_version: "2.0",
          machine: { id: "host-a", kind: "local", label: "local-node" },
          repositories: [
            {
              id: REPO_A_ID,
              label: "repo-local",
              project_id: "proj-local",
              expected_schema_version: 28,
              native_writer: true,
              writable: true,
            },
          ],
          workflow: { enabled: true, actor: "local-op", reason: null },
          csrf_token: "csrf-host-a",
        });
      }
      if (url.endsWith("/api/v2/inbox")) {
        return jsonResponse({
          api_version: "2.0",
          observed_at: "2026-12-07T15:00:00Z",
          summary: {
            repositories_total: 1,
            repositories_ok: 1,
            repositories_failed: 0,
            needs_review_count: 1,
            decision_count: 0,
          },
          tasks: [],
          decisions: [],
          repository_errors: [],
        });
      }
      if (url.endsWith(`/api/v2/repositories/${REPO_A_ID}/snapshot`)) {
        return jsonResponse({
          api_version: "2.0",
          observed_at: "2026-12-07T15:00:00Z",
          machine: { id: "host-a", kind: "local", label: "local-node" },
          repository: {
            id: REPO_A_ID,
            label: "repo-local",
            project_id: "proj-local",
            expected_schema_version: 28,
            native_writer: true,
            writable: true,
          },
          snapshot: {
            payload: {
              prds: [{ ref: { prd_id: "default" }, title: "Local PRD", status: "approved" }],
              features: [],
              tasks: [
                {
                  ref: { prd_id: "default", task_id: "T001" },
                  local_id: "T001",
                  prd_ref: { prd_id: "default" },
                  title: "Local Host Task",
                  status: "ready",
                  priority: "medium",
                  dependency_refs: [],
                  acceptance_criteria: ["Runs locally"],
                },
              ],
            },
          },
          task_revisions: { "default:T001": 1 },
          task_editability: {},
          workflow: { enabled: true, versions: {}, actions: {} },
        });
      }
      if (url.endsWith(`/api/v2/repositories/${REPO_A_ID}/tasks/default/T001/inspection`)) {
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_A_ID,
          prd_id: "default",
          task_id: "T001",
          stored_task_id: "T001",
          revision: 1,
          editable: true,
          editability_reason: null,
          task: {
            id: "T001",
            title: "Local Host Task",
            status: "ready",
            priority: "medium",
            description: "Host A task details",
            acceptance_criteria: ["Runs locally"],
            verification: { commands: [] },
            likely_files: [],
          },
          actions: [],
          execution: { run: false },
          evidence: null,
          attempt_view: {},
          evidence_preflight: {},
          reviews: [],
          git_diff: { available: false, files_changed_count: 0 },
        });
      }
      if (url.endsWith("/api/v2/host")) {
        return jsonResponse({
          api_version: "2.0",
          observed_at: "2026-12-07T15:00:00Z",
          host_label: "local-box",
          machine: { id: "host-a", kind: "local", label: "local-box" },
          anvil_version: "0.2.8",
          schema_version: 28,
          enrolled_repositories: 1,
          write_policy: {
            allow_writes: true,
            actor: "local-op",
            mode: "read_write",
            writable_repositories: 1,
            read_only_repositories: 0,
            allowed_origins_count: 0,
          },
          logs: [
            {
              timestamp: "2026-12-07T15:00:00Z",
              source: "frontier",
              level: "info",
              action: "frontier.poll",
              repository_label: "repo-local",
              message: "Local Host A frontier healthy",
            },
          ],
          logs_truncated: false,
        });
      }
      if (url.endsWith("/api/v2/settings")) {
        return jsonResponse({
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
          default_actor: "local-op",
          bedrock_region: null,
          bedrock_profile: null,
          custom_base_url: null,
          custom_api_key_env: null,
          config_digest: "a".repeat(64),
        });
      }
      if (url.endsWith("/api/v2/harnesses")) {
        return jsonResponse({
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
              status_detail: "claude CLI found",
              supports_reasoning_effort: true,
              supports_tiers: true,
            },
          ],
        });
      }
      return jsonResponse({ ok: false, error: { code: "not_found", message: url } }, 404);
    });

    const initialClient = new AnvilApiClient({ fetchImpl: fetchMock });
    render(
      <App
        client={initialClient}
        createEventSource={(url) => {
          const src = new ControlledEventSource(url);
          sources.push(src);
          return src;
        }}
      />,
    );

    // Wait for Host A to load
    await waitFor(() => {
      expect(screen.getByText("Local Host Task")).toBeTruthy();
      expect(screen.getByLabelText("1 pending items")).toBeTruthy();
      expect(screen.getByText("write: local-op")).toBeTruthy();
      expect(screen.getByText("agent-sdk")).toBeTruthy();
    });

    // Open Task A and emit an SSE event on Host A so frontierLog is non-empty
    fireEvent.click(screen.getByText("Local Host Task"));
    await screen.findByDisplayValue("Local Host Task");
    act(() => {
      sources[0]?.emitOpen();
      sources[0]?.emitFrontier({
        api_version: "2.0",
        observed_at: "2026-12-07T15:01:00Z",
        repositories: [
          {
            repository_id: REPO_A_ID,
            available: true,
            event_count: 3,
            frontier_sha256: "a".repeat(64),
            size_bytes: 128,
          },
        ],
      });
    });

    // Open Host Manager modal and validate rejection of http://localhost
    fireEvent.click(screen.getByRole("button", { name: "Manage host profiles" }));
    const dialog = await screen.findByRole("dialog", { name: /Manage Workbench Host Profiles/i });

    fireEvent.change(within(dialog).getByLabelText("Host Label"), {
      target: { value: "Bad Localhost" },
    });
    fireEvent.change(within(dialog).getByLabelText("Controller URL"), {
      target: { value: "http://localhost:8780" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Add & Connect" }));
    expect(within(dialog).getByRole("alert").textContent).toMatch(/localhost/i);

    // Add valid remote HTTPS Host B with a memory-only bearer token
    fireEvent.change(within(dialog).getByLabelText("Host Label"), {
      target: { value: "Companion Node (example)" },
    });
    fireEvent.change(within(dialog).getByLabelText("Controller URL"), {
      target: { value: "https://companion.example.test:8443/" },
    });
    fireEvent.change(within(dialog).getByLabelText(/Bearer Token/i), {
      target: { value: "tok-memory-b" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Add & Connect" }));

    // Verify Host A SSE was closed and Host B loaded cleanly with reset state
    await waitFor(() => {
      expect(sources[0]?.close).toHaveBeenCalled();
      expect(screen.getByText("Companion Host Task")).toBeTruthy();
      expect(screen.getByLabelText("5 pending items")).toBeTruthy();
      expect(screen.getByText("write: companion-op")).toBeTruthy();
      expect(screen.getByText("codex")).toBeTruthy();
    });

    // Host A's task & editor state were cleared
    expect(screen.queryByText("Local Host Task")).toBeNull();
    expect(screen.queryByDisplayValue("Local Host Task")).toBeNull();

    // New SSE subscription targets Host B with NO token in the URL
    expect(sources.length).toBeGreaterThanOrEqual(2);
    const hostBSource = sources[sources.length - 1]!;
    expect(hostBSource.url).toBe("https://companion.example.test:8443/api/v2/events");
    expect(hostBSource.url).not.toContain("tok-memory-b");

    // Host B requests carried the memory-only bearer token
    const hostBCalls = seenAuthHeaders.filter((c) =>
      c.url.startsWith("https://companion.example.test:8443"),
    );
    expect(hostBCalls.some((c) => c.url.endsWith("/api/v2/catalog"))).toBe(true);
    expect(hostBCalls.some((c) => c.url.endsWith("/api/v2/inbox"))).toBe(true);
    expect(
      hostBCalls.some((c) => c.url.endsWith(`/api/v2/repositories/${REPO_B_ID}/snapshot`)),
    ).toBe(true);
    expect(hostBCalls.some((c) => c.url.endsWith("/api/v2/settings"))).toBe(true);
    expect(hostBCalls.every((c) => c.auth === "Bearer tok-memory-b")).toBe(true);

    // localStorage contains the host profile URL but NEVER the bearer token
    const persistedRaw = window.localStorage.getItem(HOSTS_STORAGE_KEY) ?? "";
    expect(persistedRaw).toContain("https://companion.example.test:8443");
    expect(persistedRaw).not.toContain("tok-memory-b");

    // Event Frontier log from Host A was cleared on switch
    fireEvent.click(screen.getByRole("button", { name: /Event Frontier/i }));
    expect(screen.getByText(/Waiting for live event frontier updates/i)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Workspace/i }));

    // Open Settings modal -> loads Host B's settings, not Host A's
    fireEvent.click(screen.getByRole("button", { name: /Open global settings/i }));
    const settingsDialog = await screen.findByRole("dialog", {
      name: /Global Settings and Harnesses/i,
    });
    expect(await within(settingsDialog).findByText(/digest bbbbbbbbbbbb/i)).toBeTruthy();
    fireEvent.click(within(settingsDialog).getByRole("button", { name: "Close" }));

    // Open Host Config & Logs -> loads Host B's diagnostics and supports log filtering
    fireEvent.click(screen.getByRole("button", { name: "Inspect host config and logs" }));
    const diagB = await screen.findByRole("dialog", { name: /Host Config and Logs/i });
    expect(await within(diagB).findByText("companion-node")).toBeTruthy();
    expect(within(diagB).getByText("v0.2.9")).toBeTruthy();
    expect(within(diagB).getByText("Companion Node controller ready (redacted)")).toBeTruthy();
    expect(within(diagB).getByText("Companion queued score run")).toBeTruthy();
    fireEvent.change(within(diagB).getByLabelText("Filter logs by source"), {
      target: { value: "score_job" },
    });
    expect(within(diagB).queryByText("Companion Node controller ready (redacted)")).toBeNull();
    expect(within(diagB).getByText("Companion queued score run")).toBeTruthy();
    fireEvent.click(within(diagB).getByRole("button", { name: "Close host diagnostics" }));

    // Switch back to Host A using the rail <select>
    const hostSelect = screen.getByLabelText("Select host controller") as HTMLSelectElement;
    fireEvent.change(hostSelect, { target: { value: "local-controller" } });

    await waitFor(() => {
      expect(hostBSource.close).toHaveBeenCalled();
      expect(screen.getByText("Local Host Task")).toBeTruthy();
      expect(screen.getByText("write: local-op")).toBeTruthy();
    });

    // Host Config & Logs on Host A shows Host A identity & logs, zero Host B contamination
    fireEvent.click(screen.getByRole("button", { name: "Inspect host config and logs" }));
    const diagA = await screen.findByRole("dialog", { name: /Host Config and Logs/i });
    expect(await within(diagA).findByText("local-box")).toBeTruthy();
    expect(within(diagA).getByText("Local Host A frontier healthy")).toBeTruthy();
    expect(within(diagA).queryByText("Companion Node controller ready (redacted)")).toBeNull();
    // Cmd+K must not open CommandPalette underneath HostDiagnosticsModal
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    expect(screen.queryByRole("dialog", { name: /Command Palette/i })).toBeNull();
    fireEvent.click(within(diagA).getByRole("button", { name: "Close host diagnostics" }));

    // Latest Host A calls did NOT carry Host B's bearer token
    const latestHostACalls = seenAuthHeaders.filter(
      (c) =>
        c.url.startsWith("http://127.0.0.1:8780") &&
        c.url.endsWith("/api/v2/catalog"),
    );
    expect(latestHostACalls.length).toBeGreaterThanOrEqual(1);
    expect(latestHostACalls.every((c) => c.auth === null)).toBe(true);
  });

  it("edits and removes saved host profiles via HostManagerModal", async () => {
    window.localStorage.setItem(
      HOSTS_STORAGE_KEY,
      JSON.stringify({
        activeHostId: "local-controller",
        hosts: [
          {
            id: "local-controller",
            label: "Local Controller",
            baseUrl: "http://127.0.0.1:8780",
          },
          {
            id: "primary-node",
            label: "Primary Node",
            baseUrl: "https://primary.example.test",
          },
        ],
      }),
    );

    const fetchMock = vi.fn<typeof fetch>().mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v2/catalog")) {
        return jsonResponse({
          api_version: "2.0",
          machine: { id: "local", kind: "local", label: "local-node" },
          repositories: [],
          workflow: { enabled: false, actor: null, reason: "ro" },
          csrf_token: null,
        });
      }
      if (url.endsWith("/api/v2/inbox")) {
        return jsonResponse({
          api_version: "2.0",
          observed_at: "2026-12-07T15:00:00Z",
          summary: {
            repositories_total: 0,
            repositories_ok: 0,
            repositories_failed: 0,
            needs_review_count: 0,
            decision_count: 0,
          },
          tasks: [],
          decisions: [],
          repository_errors: [],
        });
      }
      return jsonResponse({});
    });

    render(
      <App
        client={new AnvilApiClient({ fetchImpl: fetchMock })}
        createEventSource={(url) => new ControlledEventSource(url)}
      />,
    );

    await screen.findByLabelText("Select host controller");
    fireEvent.click(screen.getByRole("button", { name: "Manage host profiles" }));
    const dialog = await screen.findByRole("dialog", { name: /Manage Workbench Host Profiles/i });

    const primaryRow = dialog.querySelector('[data-host-id="primary-node"]') as HTMLElement;
    expect(primaryRow).toBeTruthy();

    fireEvent.click(within(primaryRow).getByRole("button", { name: "Edit" }));
    fireEvent.change(within(dialog).getByLabelText("Host Label"), {
      target: { value: "Primary Node Updated" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save Changes" }));

    expect(within(dialog).getByText("Primary Node Updated")).toBeTruthy();

    // Remove the non-active host
    const updatedRow = dialog.querySelector('[data-host-id="primary-node"]') as HTMLElement;
    fireEvent.click(within(updatedRow).getByRole("button", { name: "Remove" }));
    expect(within(dialog).queryByText("Primary Node Updated")).toBeNull();

    // Remaining host cannot be removed
    const localRow = dialog.querySelector('[data-host-id="local-controller"]') as HTMLElement;
    const removeBtn = within(localRow).getByRole("button", { name: "Remove" }) as HTMLButtonElement;
    expect(removeBtn.disabled).toBe(true);
  });

  it("discovers gateway-proxied fleet hosts from /api/v2/hosts and switches cleanly", async () => {
    const storeWithCustom = saveHostStore({
      activeHostId: "local-controller",
      hosts: [
        { id: "local-controller", label: "Local Controller", baseUrl: "http://127.0.0.1:8780", source: "local" },
        { id: "custom-box", label: "Custom Box", baseUrl: "https://custom.example.test:8452", source: "custom" },
      ],
    });
    const merged = mergeGatewayHosts(storeWithCustom, {
      local: { id: "primary-node", label: "Primary Node" },
      remote_hosts: [
        { id: "companion-node", label: "Companion Node", proxy_path: "/hosts/companion-node" },
      ],
    });
    expect(merged.hosts.map((h) => h.id)).toEqual([
      "local-controller",
      "gateway-companion-node",
      "custom-box",
    ]);
    expect(merged.hosts[0]?.label).toBe("Primary Node");
    expect(upsertHostProfile(merged, { id: "gateway-companion-node", label: "X", baseUrl: "https://x.example.test" }).ok).toBe(false);
    expect(removeHostProfile(merged, "gateway-companion-node").ok).toBe(false);

    window.localStorage.removeItem(HOSTS_STORAGE_KEY);
    const sources: ControlledEventSource[] = [];

    const fetchMock = vi.fn<typeof fetch>().mockImplementation(async (input) => {
      const url = String(input);
      if (url === "/api/v2/hosts") {
        return jsonResponse({
          api_version: "2.0",
          schema_id: "anvil.api.v2.hosts",
          local: { id: "primary-node", label: "Primary Node", kind: "local" },
          remote_hosts: [
            { id: "companion-node", label: "Companion Node", proxy_path: "/hosts/companion-node" },
          ],
        });
      }
      if (url === "/hosts/companion-node/api/v2/catalog") {
        return jsonResponse({
          api_version: "2.0",
          machine: { id: "companion-node", kind: "local", label: "Companion Node" },
          repositories: [
            {
              id: REPO_B_ID,
              label: "Companion Fleet Repo",
              project_id: "companion-proj",
              expected_schema_version: 28,
              writable: true,
              native_writer: true,
            },
          ],
          workflow: { enabled: true, actor: "fleet-op", reason: null },
          csrf_token: "csrf-companion",
        });
      }
      if (url === `/hosts/companion-node/api/v2/repositories/${REPO_B_ID}/snapshot`) {
        return jsonResponse({
          api_version: "2.0",
          observed_at: "2026-12-07T15:00:00Z",
          machine: { id: "companion-node", kind: "local", label: "Companion Node" },
          repository: {
            id: REPO_B_ID,
            label: "Companion Fleet Repo",
            project_id: "companion-proj",
            expected_schema_version: 28,
            writable: true,
            native_writer: true,
          },
          snapshot: {
            snapshot_digest: "b".repeat(64),
            payload: {
              prds: [{ ref: { prd_id: "default" }, title: "Companion PRD", status: "approved" }],
              features: [],
              tasks: [
                {
                  ref: { prd_id: "default", task_id: "T001" },
                  local_id: "T001",
                  prd_ref: { prd_id: "default" },
                  title: "Proxied Companion Task",
                  status: "ready",
                  priority: "high",
                  dependency_refs: [],
                  acceptance_criteria: ["Runs via proxy"],
                },
              ],
            },
          },
          workflow: { enabled: true, versions: { "default:T001": "b".repeat(64) }, actions: {} },
          task_revisions: { "default:T001": 1 },
          task_editability: { "default:T001": { editable: true } },
          prd_revisions: { default: 1 },
        });
      }
      if (url.endsWith("/api/v2/catalog")) {
        return jsonResponse({
          api_version: "2.0",
          machine: { id: "primary-node", kind: "local", label: "Primary Node" },
          repositories: [
            {
              id: REPO_A_ID,
              label: "Primary Alpha Repo",
              project_id: "primary-proj",
              expected_schema_version: 28,
              writable: true,
              native_writer: true,
            },
          ],
          workflow: { enabled: true, actor: "primary-op", reason: null },
          csrf_token: "csrf-primary",
        });
      }
      if (url.endsWith(`/api/v2/repositories/${REPO_A_ID}/snapshot`)) {
        return jsonResponse({
          api_version: "2.0",
          observed_at: "2026-12-07T15:00:00Z",
          machine: { id: "primary-node", kind: "local", label: "Primary Node" },
          repository: {
            id: REPO_A_ID,
            label: "Primary Alpha Repo",
            project_id: "primary-proj",
            expected_schema_version: 28,
            writable: true,
            native_writer: true,
          },
          snapshot: {
            snapshot_digest: "a".repeat(64),
            payload: {
              prds: [{ ref: { prd_id: "default" }, title: "Primary PRD", status: "approved" }],
              features: [],
              tasks: [
                {
                  ref: { prd_id: "default", task_id: "T001" },
                  local_id: "T001",
                  prd_ref: { prd_id: "default" },
                  title: "Primary Local Task",
                  status: "ready",
                  priority: "high",
                  dependency_refs: [],
                  acceptance_criteria: ["Runs locally"],
                },
              ],
            },
          },
          workflow: { enabled: true, versions: { "default:T001": "a".repeat(64) }, actions: {} },
          task_revisions: { "default:T001": 1 },
          task_editability: { "default:T001": { editable: true } },
          prd_revisions: { default: 1 },
        });
      }
      if (url.endsWith("/api/v2/inbox")) {
        return jsonResponse({
          api_version: "2.0",
          observed_at: "2026-12-07T15:00:00Z",
          summary: {
            repositories_total: 1,
            repositories_ok: 1,
            repositories_failed: 0,
            needs_review_count: 0,
            decision_count: 0,
          },
          tasks: [],
          decisions: [],
          repository_errors: [],
        });
      }
      return jsonResponse({});
    });

    render(
      <App
        client={new AnvilApiClient({ fetchImpl: fetchMock })}
        createEventSource={(url) => {
          const s = new ControlledEventSource(url);
          sources.push(s);
          return s;
        }}
      />,
    );

    await screen.findByText("Primary Local Task");
    const hostSelect = (await screen.findByLabelText("Select host controller")) as HTMLSelectElement;
    await waitFor(() => {
      expect(
        Array.from(hostSelect.options).map((o) => o.value),
      ).toContain("gateway-companion-node");
    });

    // HostManagerModal displays Gateway badge without Edit/Remove
    fireEvent.click(screen.getByRole("button", { name: "Manage host profiles" }));
    const dialog = await screen.findByRole("dialog", { name: /Manage Workbench Host Profiles/i });
    const gwRow = dialog.querySelector('[data-host-id="gateway-companion-node"]') as HTMLElement;
    expect(within(gwRow).getByText("Gateway")).toBeTruthy();
    expect(within(gwRow).queryByRole("button", { name: "Edit" })).toBeNull();
    expect(within(gwRow).queryByRole("button", { name: "Remove" })).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: "Close host manager" }));

    // Switching via #host-selector repopulates from /hosts/companion-node
    fireEvent.change(hostSelect, { target: { value: "gateway-companion-node" } });
    await screen.findByText("Proxied Companion Task");
    expect(screen.queryByText("Primary Local Task")).toBeNull();
    expect(sources.some((s) => s.url === "/hosts/companion-node/api/v2/events")).toBe(true);
  });
});
