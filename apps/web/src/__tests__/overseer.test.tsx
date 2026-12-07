import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { AnvilApiClient } from "../api/client";
import type { FrontierEventSourceLike } from "../api/useFrontierEvents";

const REPO_ID = "0123456789abcdef01234567";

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

  emitScoreJob(payload: unknown): void {
    const event = new MessageEvent("score_job", { data: JSON.stringify(payload) });
    for (const listener of this.listeners.get("score_job") ?? []) {
      listener(event);
    }
  }
}

describe("Overseer controls: Score, Plan, Promote Ready, Create PRD, and Bundles", () => {
  it("dispatches background Score job (deterministic/harness), updates via score_job SSE + Expansion Queue, runs Plan/Promote Ready, creates named PRD, and creates/checkpoints bundles", async () => {
    const capturedScorePreviews: Array<Record<string, unknown>> = [];
    const capturedPrdCreate: Array<Record<string, unknown>> = [];
    const capturedBundleCreate: Array<Record<string, unknown>> = [];
    const capturedBundleCheckpoint: Array<Record<string, unknown>> = [];

    let prds = [{ ref: { prd_id: "default" }, title: "Main PRD", status: "approved" }];
    let tasks = [
      {
        ref: { prd_id: "default", task_id: "T001" },
        local_id: "T001",
        prd_ref: { prd_id: "default" },
        title: "Drafted task",
        status: "drafted",
        priority: "high",
        dependency_refs: [],
        acceptance_criteria: ["Clean UI"],
      },
      {
        ref: { prd_id: "default", task_id: "T002" },
        local_id: "T002",
        prd_ref: { prd_id: "default" },
        title: "Ready task",
        status: "ready",
        priority: "medium",
        dependency_refs: [],
        acceptance_criteria: ["Passes"],
      },
    ];
    let bundles: Record<string, unknown>[] = [];
    let jobs: Array<Record<string, unknown>> = [];

    const fetchMock = vi.fn<typeof fetch>().mockImplementation(async (input, init) => {
      const url = String(input);
      const bodyText = init?.body ? String(init.body) : "{}";

      if (url.endsWith("/api/v2/catalog")) {
        return jsonResponse({
          api_version: "2.0",
          machine: { id: "local", kind: "local", label: "dev-box" },
          repositories: [
            {
              id: REPO_ID,
              label: "anvil",
              project_id: "anvil-ui-v2",
              expected_schema_version: 28,
              native_writer: true,
              writable: true,
            },
          ],
          workflow: { enabled: true, actor: "operator", reason: null },
          csrf_token: "csrf-overseer-1",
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
            needs_review_count: 0,
            decision_count: 0,
          },
          tasks: [],
          decisions: [],
          repository_errors: [],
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
          score_ceiling: 4,
          default_actor: "operator",
          config_digest: "c".repeat(64),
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
            {
              id: "openai",
              label: "OpenAI API (API Token)",
              billing_mode: "api_token",
              recommended: false,
              available: false,
              configured: false,
              status_detail: "Opt-in required",
              supports_reasoning_effort: true,
              supports_tiers: false,
            },
          ],
        });
      }
      if (url.includes(`/repositories/${REPO_ID}/snapshot`)) {
        return jsonResponse({
          api_version: "2.0",
          observed_at: "2026-12-07T16:00:00Z",
          machine: { id: "local", kind: "local", label: "dev-box" },
          repository: {
            id: REPO_ID,
            label: "anvil",
            project_id: "anvil-ui-v2",
            expected_schema_version: 28,
            native_writer: true,
            writable: true,
          },
          snapshot: { payload: { prds, features: [], tasks } },
          task_revisions: { "default:T001": 1, "default:T002": 1 },
          task_editability: {},
          workflow: { enabled: true, versions: {}, actions: {} },
        });
      }
      if (url.endsWith(`/repositories/${REPO_ID}/score/jobs`)) {
        return jsonResponse({ api_version: "2.0", repository_id: REPO_ID, jobs });
      }
      if (url.endsWith(`/repositories/${REPO_ID}/score/jobs/job-score-1`)) {
        return jsonResponse(jobs[0] ?? {});
      }
      if (url.endsWith(`/repositories/${REPO_ID}/score/preview`)) {
        capturedScorePreviews.push(JSON.parse(bodyText));
        return jsonResponse({
          preview_id: "s".repeat(43),
          title: "Score PRD default",
          details: ["Scope: default", "Engine: codex"],
          requires_confirmation: true,
          requires_reason: false,
          resolutions: [],
        });
      }
      if (url.endsWith(`/repositories/${REPO_ID}/score/confirm`)) {
        const queuedJob = {
          api_version: "2.0",
          job_id: "job-score-1",
          repository_id: REPO_ID,
          state: "queued",
          prd_id: "default",
          use_llm: true,
          provider: "codex",
          queued_at: "2026-12-07T16:00:00Z",
        };
        jobs = [queuedJob];
        return jsonResponse(queuedJob, 202);
      }
      if (url.endsWith(`/repositories/${REPO_ID}/plan/preview`)) {
        return jsonResponse({
          preview_id: "p".repeat(43),
          title: "Plan PRD default",
          details: ["PRD: default"],
          requires_confirmation: true,
          requires_reason: false,
          resolutions: [],
        });
      }
      if (url.endsWith(`/repositories/${REPO_ID}/plan/confirm`)) {
        return jsonResponse({
          ok: true,
          prd_id: "default",
          tasks: 2,
          features: 1,
          conflict_groups: 0,
        });
      }
      if (url.endsWith(`/repositories/${REPO_ID}/review-tasks/preview`)) {
        return jsonResponse({
          preview_id: "r".repeat(43),
          title: "Promote drafted tasks to ready",
          details: ["PRD: default"],
          requires_confirmation: true,
          requires_reason: false,
          resolutions: [],
        });
      }
      if (url.endsWith(`/repositories/${REPO_ID}/review-tasks/confirm`)) {
        tasks = tasks.map((t) => (t.local_id === "T001" ? { ...t, status: "ready" } : t));
        return jsonResponse({
          ok: true,
          prd_id: "default",
          promoted_to_ready: ["T001"],
          blocked: [],
        });
      }
      if (url.endsWith(`/repositories/${REPO_ID}/prds/create/preview`)) {
        capturedPrdCreate.push(JSON.parse(bodyText));
        return jsonResponse({
          preview_id: "n".repeat(43),
          title: "Create PRD campaign-alpha",
          details: ["PRD ID: campaign-alpha"],
          requires_confirmation: true,
          requires_reason: false,
          resolutions: [],
        });
      }
      if (url.endsWith(`/repositories/${REPO_ID}/prds/create/confirm`)) {
        prds = [...prds, { ref: { prd_id: "campaign-alpha" }, title: "Campaign Alpha", status: "draft" }];
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_ID,
          prd_id: "campaign-alpha",
          title: "Campaign Alpha",
          status: "draft",
          revision: 1,
          is_default: false,
          content_available: true,
          markdown: "# Project: Campaign Alpha\n",
          counts_by_kind: {},
          decisions: [],
        });
      }
      if (url.endsWith(`/repositories/${REPO_ID}/prds/campaign-alpha`)) {
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_ID,
          prd_id: "campaign-alpha",
          title: "Campaign Alpha",
          status: "draft",
          revision: 1,
          is_default: false,
          content_available: true,
          markdown: "# Project: Campaign Alpha\n",
          counts_by_kind: {},
          decisions: [],
        });
      }
      if (url.endsWith(`/repositories/${REPO_ID}/bundles`)) {
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_ID,
          project_id: "anvil-ui-v2",
          plans: bundles,
          truncated: false,
          pagination: {},
        });
      }
      if (url.endsWith(`/repositories/${REPO_ID}/bundles/create/preview`)) {
        capturedBundleCreate.push(JSON.parse(bodyText));
        return jsonResponse({
          preview_id: "b".repeat(43),
          title: "Create bundle B010",
          details: ["Bundle: B010", "Tasks: T001, T002"],
          requires_confirmation: true,
          requires_reason: false,
          resolutions: [],
        });
      }
      if (url.endsWith(`/repositories/${REPO_ID}/bundles/create/confirm`)) {
        bundles = [
          {
            bundle_id: "B010",
            status: "planned",
            counts: { total: 2, runnable: 2, pending_review: 0, completed: 0 },
            coordinator: {},
          },
        ];
        return jsonResponse({ ok: true, bundle: bundles[0], execution_plan: {} });
      }
      if (url.endsWith(`/repositories/${REPO_ID}/bundles/B010/checkpoint/preview`)) {
        capturedBundleCheckpoint.push(JSON.parse(bodyText));
        return jsonResponse({
          preview_id: "k".repeat(43),
          title: "Checkpoint bundle B010",
          details: ["Bundle: B010"],
          requires_confirmation: true,
          requires_reason: false,
          resolutions: [],
        });
      }
      if (url.endsWith(`/repositories/${REPO_ID}/bundles/B010/checkpoint/confirm`)) {
        bundles = [
          {
            ...(bundles[0] as Record<string, unknown>),
            checkpoint: {
              status: "checkpointed",
              commit_sha: "abc1234",
              pr_url: "https://example.test/pull/99",
              recorded_at: "2026-12-07T16:05:00Z",
            },
          },
        ];
        return jsonResponse({
          ok: true,
          bundle_id: "B010",
          status: "checkpointed",
          commit_sha: "abc1234",
          pr_url: "https://example.test/pull/99",
          recorded_at: "2026-12-07T16:05:00Z",
          recorded_by: "operator",
        });
      }
      return jsonResponse({});
    });

    let sseSource: ControlledEventSource | null = null;
    const client = new AnvilApiClient({ fetchImpl: fetchMock });
    render(
      <App
        client={client}
        createEventSource={() => {
          sseSource = new ControlledEventSource();
          return sseSource;
        }}
      />,
    );

    await screen.findByText("Ready task");

    // 1. Score Tasks modal: opt-in API provider disabled, Subscription Harness selectable
    fireEvent.click(screen.getByRole("button", { name: "Score" }));
    const scoreDialog = await screen.findByRole("dialog", { name: "Score Tasks" });
    const openaiCard = within(scoreDialog).getByRole("button", {
      name: /OpenAI API/i,
    }) as HTMLButtonElement;
    expect(openaiCard.disabled).toBe(true);

    // Regression check: keeping ScoreModal open across settle & user edits must not re-fetch or wipe inputs
    const initialHarnessesCalls = fetchMock.mock.calls.filter(([u]) =>
      String(u).endsWith("/api/v2/harnesses"),
    ).length;
    const initialScoreJobListCalls = fetchMock.mock.calls.filter(([u]) =>
      String(u).endsWith("/score/jobs"),
    ).length;
    fireEvent.click(within(scoreDialog).getByRole("button", { name: /Codex CLI/i }));
    const scopeSelect = within(scoreDialog).getByLabelText("Score scope") as HTMLSelectElement;
    fireEvent.change(scopeSelect, { target: { value: "all_prds" } });
    const modelInput = within(scoreDialog).getByLabelText("Score model override") as HTMLInputElement;
    fireEvent.change(modelInput, { target: { value: "gpt-5.4-custom" } });
    await new Promise((resolve) => setTimeout(resolve, 40));
    expect(scopeSelect.value).toBe("all_prds");
    expect(modelInput.value).toBe("gpt-5.4-custom");
    expect(
      fetchMock.mock.calls.filter(([u]) => String(u).endsWith("/api/v2/harnesses")).length,
    ).toBe(initialHarnessesCalls);
    expect(
      fetchMock.mock.calls.filter(([u]) => String(u).endsWith("/score/jobs")).length,
    ).toBe(initialScoreJobListCalls);
    fireEvent.change(scopeSelect, { target: { value: "prd" } });
    fireEvent.change(modelInput, { target: { value: "gpt-5.4" } });

    fireEvent.click(within(scoreDialog).getByRole("button", { name: "Preview Score" }));

    const confirmScoreDialog = await screen.findByRole("dialog");
    expect(within(confirmScoreDialog).getByText("Score PRD default")).toBeTruthy();
    fireEvent.click(within(confirmScoreDialog).getByRole("button", { name: "Confirm" }));

    await waitFor(() => {
      expect(screen.getByTestId("score-job-banner").textContent).toContain("Score: queued");
    });
    expect(capturedScorePreviews[0]).toMatchObject({
      use_llm: true,
      provider: "codex",
      prd_id: "default",
    });

    // Emit score_job SSE completion with an expansion candidate
    const completedJob = {
      api_version: "2.0",
      job_id: "job-score-1",
      repository_id: REPO_ID,
      state: "succeeded",
      prd_id: "default",
      use_llm: true,
      provider_used: "codex",
      scored_count: 2,
      queued_at: "2026-12-07T16:00:00Z",
      expansion_queue: [
        {
          task_id: "T001",
          title: "Drafted task",
          complexity: 5,
          depth: 0,
          suggested_subtasks: 3,
        },
      ],
    };
    jobs = [completedJob];
    act(() => {
      sseSource?.emitOpen();
      sseSource?.emitScoreJob(completedJob);
    });

    await waitFor(() => {
      const banner = screen.getByTestId("score-job-banner");
      expect(banner.textContent).toContain("Score: succeeded");
      expect(banner.textContent).toContain("1 expansion candidate(s)");
    });

    // Open Score Details -> inspect Expansion Queue entry
    fireEvent.click(screen.getByRole("button", { name: "Score Details" }));
    const scoreDetailsDialog = await screen.findByRole("dialog", { name: "Score Tasks" });
    expect(within(scoreDetailsDialog).getByText(/Expansion Queue \(1\)/i)).toBeTruthy();
    expect(within(scoreDetailsDialog).getByText(/cx:5, depth:0, ~3 subtasks/i)).toBeTruthy();
    fireEvent.click(within(scoreDetailsDialog).getByRole("button", { name: "Close score dialog" }));

    // 2. Plan & Promote Ready
    fireEvent.click(screen.getByRole("button", { name: "Plan" }));
    const planDialog = await screen.findByRole("dialog");
    expect(within(planDialog).getByText("Plan PRD default")).toBeTruthy();
    fireEvent.click(within(planDialog).getByRole("button", { name: "Confirm" }));
    await screen.findByText(/Planned 2 task\(s\) across 1 feature\(s\)/i);

    fireEvent.click(screen.getByRole("button", { name: "Promote Ready" }));
    const rtDialog = await screen.findByRole("dialog");
    expect(within(rtDialog).getByText("Promote drafted tasks to ready")).toBeTruthy();
    fireEvent.click(within(rtDialog).getByRole("button", { name: "Confirm" }));
    await screen.findByText(/Promoted 1 task\(s\) to ready/i);

    // 3. Create Named PRD -> opens new PRD editor
    fireEvent.click(screen.getByRole("button", { name: "Create PRD" }));
    const createPrdDialog = await screen.findByRole("dialog", { name: "Create New PRD" });
    fireEvent.change(within(createPrdDialog).getByLabelText("PRD ID"), {
      target: { value: "campaign-alpha" },
    });
    fireEvent.change(within(createPrdDialog).getByLabelText("Title"), {
      target: { value: "Campaign Alpha" },
    });
    fireEvent.click(within(createPrdDialog).getByRole("button", { name: "Preview Create PRD" }));

    const confirmCreatePrd = await screen.findByRole("dialog");
    expect(within(confirmCreatePrd).getByText("Create PRD campaign-alpha")).toBeTruthy();
    fireEvent.click(within(confirmCreatePrd).getByRole("button", { name: "Confirm" }));

    await waitFor(() => {
      expect(screen.getByText("PRD: campaign-alpha")).toBeTruthy();
      expect(capturedPrdCreate[0]).toMatchObject({
        prd_id: "campaign-alpha",
        title: "Campaign Alpha",
      });
    });

    // Switch back to default PRD for bundle test
    fireEvent.change(screen.getByLabelText("Active PRD") as HTMLSelectElement, {
      target: { value: "default" },
    });

    // 4. Bundles lens: Create Bundle & Checkpoint Bundle
    fireEvent.click(screen.getByRole("button", { name: "Bundles" }));
    await screen.findByRole("region", { name: "Execution Bundles" });

    fireEvent.click(screen.getByRole("button", { name: "Create Bundle" }));
    fireEvent.change(screen.getByLabelText("Bundle ID"), { target: { value: "B010" } });
    fireEvent.change(screen.getByLabelText(/Task IDs/i), { target: { value: "T001, T002" } });
    fireEvent.click(screen.getByRole("button", { name: "Preview Create Bundle" }));

    const confirmCreateBundle = await screen.findByRole("dialog");
    fireEvent.click(within(confirmCreateBundle).getByRole("button", { name: "Confirm" }));

    await waitFor(() => {
      expect(screen.getByText("B010")).toBeTruthy();
      expect(capturedBundleCreate[0]).toEqual({
        bundle_id: "B010",
        prd_id: "default",
        task_ids: ["T001", "T002"],
      });
    });

    fireEvent.click(screen.getByRole("button", { name: "Checkpoint B010" }));
    fireEvent.change(screen.getByLabelText(/Commit SHA/i), { target: { value: "abc1234" } });
    fireEvent.change(screen.getByLabelText(/PR URL/i), {
      target: { value: "https://example.test/pull/99" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Preview Checkpoint" }));

    const confirmCheckpoint = await screen.findByRole("dialog");
    fireEvent.click(within(confirmCheckpoint).getByRole("button", { name: "Confirm" }));

    await waitFor(() => {
      expect(screen.getByText(/Checkpoint: checkpointed · abc1234/i)).toBeTruthy();
      expect(capturedBundleCheckpoint[0]).toEqual({
        bundle_id: "B010",
        commit_sha: "abc1234",
        pr_url: "https://example.test/pull/99",
      });
    });
  });
});
