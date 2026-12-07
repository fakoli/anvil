import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { AnvilApiClient } from "../api/client";
import type { FrontierEventSourceLike } from "../api/useFrontierEvents";

const REPO_ID = "0123456789abcdef01234567";

function jsonResponse(payload: unknown): Response {
  return new Response(JSON.stringify(payload), {
    status: 200,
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

describe("LeftPane, PRD selector, StagesView, and BundlesLens", () => {
  it("switches PRDs, collapses StagesView bands, filters tasks, clears stale selection, and claims bundles", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v2/catalog")) {
        return jsonResponse({
          api_version: "2.0",
          machine: { id: "local", kind: "local", label: "dev" },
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
          csrf_token: "csrf-1",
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
      if (url.includes(`/api/v2/repositories/${REPO_ID}/snapshot`)) {
        return jsonResponse({
          api_version: "2.0",
          observed_at: "2026-12-07T15:00:00Z",
          machine: { id: "local", kind: "local", label: "dev" },
          repository: {
            id: REPO_ID,
            label: "anvil",
            project_id: "anvil-ui-v2",
            expected_schema_version: 28,
            native_writer: true,
            writable: true,
          },
          snapshot: {
            payload: {
              prds: [
                { ref: { prd_id: "default" }, title: "Main Spec", status: "approved" },
                { ref: { prd_id: "ui" }, title: "UI Spec", status: "reviewed" },
              ],
              features: [],
              tasks: [
                {
                  ref: { prd_id: "default", task_id: "T001" },
                  local_id: "T001",
                  prd_ref: { prd_id: "default" },
                  title: "API v2 read projections",
                  status: "needs_review",
                  priority: "high",
                  dependency_refs: [],
                  acceptance_criteria: [],
                },
                {
                  ref: { prd_id: "default", task_id: "T002" },
                  local_id: "T002",
                  prd_ref: { prd_id: "default" },
                  title: "Archive cleanup",
                  status: "done",
                  priority: "low",
                  dependency_refs: [],
                  acceptance_criteria: [],
                },
                {
                  ref: { prd_id: "ui", task_id: "U001" },
                  local_id: "U001",
                  prd_ref: { prd_id: "ui" },
                  title: "UI left rail",
                  status: "ready",
                  priority: "high",
                  dependency_refs: [],
                  acceptance_criteria: [],
                },
              ],
            },
          },
          task_revisions: { "default:T001": 2, "default:T002": 1, "ui:U001": 1 },
          task_editability: {},
          workflow: { enabled: true, versions: {}, actions: {} },
        });
      }
      if (url.includes(`/tasks/default/T001/inspection`)) {
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_ID,
          prd_id: "default",
          task_id: "T001",
          stored_task_id: "T001",
          revision: 2,
          editable: true,
          task: { id: "T001", title: "API v2 read projections", status: "needs_review", description: "Backend read endpoints" },
          actions: [],
          execution: {},
          evidence: null,
          attempt_view: {},
          evidence_preflight: {},
          reviews: [],
          git_diff: { available: false, files_changed_count: 0 },
        });
      }
      if (url.includes(`/prds/ui`)) {
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_ID,
          prd_id: "ui",
          title: "UI Spec",
          status: "reviewed",
          revision: 3,
          is_default: false,
          content_available: true,
          decisions: [],
          counts_by_kind: {},
          markdown: "# UI Spec\nDetails here.",
        });
      }
      if (url.includes(`/bundles`) && !url.includes("/claim/")) {
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_ID,
          project_id: "anvil-ui-v2",
          plans: [
            {
              bundle_id: "B001",
              status: "planned",
              counts: { total: 2, runnable: 1, pending_review: 0, completed: 0 },
              coordinator: {},
            },
          ],
          truncated: false,
          pagination: {},
        });
      }
      if (url.endsWith(`/bundles/B001/claim/preview`)) {
        return jsonResponse({
          preview_id: "p".repeat(43),
          title: "Claim bundle B001",
          details: ["Acquire coordinator lease on B001"],
          requires_confirmation: true,
          requires_reason: false,
          resolutions: [],
        });
      }
      if (url.endsWith(`/bundles/B001/claim/confirm`)) {
        return jsonResponse({ ok: true, bundle_id: "B001" });
      }
      return jsonResponse({});
    });

    const client = new AnvilApiClient({ fetchImpl: fetchMock });
    render(<App client={client} createEventSource={passiveSource} />);

    await waitFor(() => {
      expect(screen.getByText("API v2 read projections")).toBeTruthy();
    });

    // Done band is collapsed by default; expand it cleanly
    expect(screen.queryByText("Archive cleanup")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Done & Closed/i }));
    expect(screen.getByText("Archive cleanup")).toBeTruthy();

    // Filter tasks by text, then switch PRD -> filter resets cleanly
    const filter = screen.getByPlaceholderText("Filter tasks...") as HTMLInputElement;
    fireEvent.change(filter, { target: { value: "cleanup" } });
    expect(screen.queryByText("API v2 read projections")).toBeNull();
    expect(screen.getByText("Archive cleanup")).toBeTruthy();

    // Select T001 first by clearing filter
    fireEvent.change(filter, { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: /T001/ }));
    await waitFor(() => {
      expect(screen.getByText("Backend read endpoints")).toBeTruthy();
    });

    // Apply filter again before switching PRD -> query resets and stale inspection clears
    fireEvent.change(filter, { target: { value: "nomatch" } });
    fireEvent.change(screen.getByLabelText("Active PRD"), { target: { value: "ui" } });
    expect(filter.value).toBe("");
    expect(screen.queryByText("Backend read endpoints")).toBeNull();
    expect(screen.getByText("UI left rail")).toBeTruthy();

    // Open PRD editor preview
    fireEvent.click(screen.getByRole("button", { name: "Edit PRD" }));
    await waitFor(() => {
      expect(screen.getByText(/# UI Spec/)).toBeTruthy();
    });

    // Open Bundles lens and trigger Preview -> Confirm claim
    fireEvent.click(screen.getByRole("button", { name: "Bundles" }));
    await waitFor(() => {
      expect(screen.getByText("B001")).toBeTruthy();
    });
    fireEvent.click(screen.getByRole("button", { name: "Claim Bundle" }));
    await waitFor(() => {
      expect(screen.getByRole("dialog")).toBeTruthy();
    });
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
  });
});
