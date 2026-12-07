import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { AnvilApiClient } from "../api/client";
import type { FrontierEventSourceLike } from "../api/useFrontierEvents";

const REPO_A = "111111111111111111111111";
const REPO_B = "222222222222222222222222";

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

describe("ReviewInbox cross-repo navigation", () => {
  it("lists pending tasks, decisions, and repo errors, and jumps directly to repo+PRD+task", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v2/catalog")) {
        return jsonResponse({
          api_version: "2.0",
          machine: { id: "local", kind: "local", label: "dev" },
          repositories: [
            {
              id: REPO_A,
              label: "repo-a",
              project_id: "proj-a",
              expected_schema_version: 28,
              native_writer: true,
              writable: true,
            },
            {
              id: REPO_B,
              label: "repo-b",
              project_id: "proj-b",
              expected_schema_version: 28,
              native_writer: true,
              writable: true,
            },
          ],
          workflow: { enabled: true, actor: "operator", reason: null },
          csrf_token: "tok",
        });
      }
      if (url.endsWith("/api/v2/inbox")) {
        return jsonResponse({
          api_version: "2.0",
          observed_at: "2026-12-07T15:00:00Z",
          summary: {
            repositories_total: 2,
            repositories_ok: 1,
            repositories_failed: 1,
            needs_review_count: 1,
            decision_count: 1,
          },
          tasks: [
            {
              repository_id: REPO_B,
              repository_label: "repo-b",
              project_id: "proj-b",
              prd_id: "mobile",
              task_id: "T010",
              stored_task_id: "mobile:T010",
              title: "Verify menu bar notification",
              priority: "high",
              revision: 3,
              updated_at: "2026-12-07T15:00:00Z",
              has_evidence: true,
              actions: [],
            },
          ],
          decisions: [
            {
              repository_id: REPO_B,
              repository_label: "repo-b",
              project_id: "proj-b",
              prd_id: "mobile",
              decision_id: "D1",
              kind: "needs_decision",
              location: "Summary",
              text: "Pick packaging signed team",
              suggested_resolution_field: "resolution",
            },
          ],
          repository_errors: [
            {
              repository_id: "333333333333333333333333",
              repository_label: "offline-repo",
              code: "unavailable",
              message: "Path missing on disk",
            },
          ],
        });
      }
      if (url.includes(`/repositories/${REPO_A}/snapshot`)) {
        return jsonResponse({
          api_version: "2.0",
          observed_at: "2026-12-07T15:00:00Z",
          machine: { id: "local", kind: "local", label: "dev" },
          repository: {
            id: REPO_A,
            label: "repo-a",
            project_id: "proj-a",
            expected_schema_version: 28,
            native_writer: true,
            writable: true,
          },
          snapshot: {
            payload: {
              prds: [{ ref: { prd_id: "default" }, title: "Alpha", status: "approved" }],
              features: [],
              tasks: [],
            },
          },
          task_revisions: {},
          task_editability: {},
          workflow: { enabled: true, versions: {}, actions: {} },
        });
      }
      if (url.includes(`/repositories/${REPO_B}/snapshot`)) {
        return jsonResponse({
          api_version: "2.0",
          observed_at: "2026-12-07T15:00:00Z",
          machine: { id: "local", kind: "local", label: "dev" },
          repository: {
            id: REPO_B,
            label: "repo-b",
            project_id: "proj-b",
            expected_schema_version: 28,
            native_writer: true,
            writable: true,
          },
          snapshot: {
            payload: {
              prds: [
                { ref: { prd_id: "default" }, title: "Default", status: "approved" },
                { ref: { prd_id: "mobile" }, title: "Mobile App", status: "reviewed" },
              ],
              features: [],
              tasks: [
                {
                  ref: { prd_id: "mobile", task_id: "T010" },
                  local_id: "T010",
                  prd_ref: { prd_id: "mobile" },
                  title: "Verify menu bar notification",
                  status: "needs_review",
                  priority: "high",
                  dependency_refs: [],
                  acceptance_criteria: [],
                },
              ],
            },
          },
          task_revisions: { "mobile:T010": 3 },
          task_editability: {},
          workflow: { enabled: true, versions: {}, actions: {} },
        });
      }
      if (url.includes(`/repositories/${REPO_B}/tasks/mobile/T010/inspection`)) {
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_B,
          prd_id: "mobile",
          task_id: "T010",
          stored_task_id: "mobile:T010",
          revision: 3,
          editable: false,
          editability_reason: "Pending human review",
          task: {
            id: "mobile:T010",
            title: "Verify menu bar notification",
            status: "needs_review",
            description: "Delivered menu bar hook.",
          },
          actions: [],
          execution: {},
          evidence: null,
          attempt_view: {},
          evidence_preflight: {},
          reviews: [],
          git_diff: { available: true, files_changed_count: 2 },
        });
      }
      if (url.includes(`/repositories/${REPO_A}/bundles`)) {
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_A,
          project_id: "proj-a",
          plans: [
            {
              bundle_id: "STALE-A-BUNDLE",
              status: "planned",
              counts: { total: 1, runnable: 1, pending_review: 0, completed: 0 },
              coordinator: {},
            },
          ],
          truncated: false,
          pagination: {},
        });
      }
      if (url.includes(`/repositories/${REPO_B}/bundles`)) {
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_B,
          project_id: "proj-b",
          plans: [],
          truncated: false,
          pagination: {},
        });
      }
      if (url.includes(`/repositories/${REPO_B}/prds/mobile`)) {
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_B,
          prd_id: "mobile",
          title: "Mobile App",
          status: "reviewed",
          revision: 2,
          is_default: false,
          content_available: true,
          decisions: [],
          counts_by_kind: {},
          markdown: "# Mobile PRD\n[NEEDS DECISION]",
        });
      }
      return jsonResponse({});
    });

    const client = new AnvilApiClient({ fetchImpl: fetchMock });
    render(<App client={client} createEventSource={passiveSource} />);

    // Open Bundles lens on REPO_A so STALE-A-BUNDLE is cached
    fireEvent.click(await screen.findByRole("button", { name: "Bundles" }));
    await waitFor(() => {
      expect(screen.getByText("STALE-A-BUNDLE")).toBeTruthy();
    });

    fireEvent.click(screen.getByRole("button", { name: /Review Inbox/i }));
    await waitFor(() => {
      expect(screen.getByText(/offline-repo/)).toBeTruthy();
      expect(screen.getByText("Verify menu bar notification")).toBeTruthy();
      expect(screen.getByText("Pick packaging signed team")).toBeTruthy();
    });

    // Click pending task in repo-b -> switches repo, selects PRD 'mobile', loads inspection
    fireEvent.click(screen.getByRole("button", { name: /Verify menu bar notification/ }));
    await waitFor(() => {
      expect(screen.getByText("Delivered menu bar hook.")).toBeTruthy();
      expect((screen.getByLabelText("Active PRD") as HTMLSelectElement).value).toBe("mobile");
    });

    // Switching to Bundles lens must NOT show REPO_A's STALE-A-BUNDLE
    fireEvent.click(screen.getByRole("button", { name: "Bundles" }));
    await waitFor(() => {
      expect(screen.queryByText("STALE-A-BUNDLE")).toBeNull();
    });

    // Jump via decision item -> opens PRD editor view directly
    fireEvent.click(screen.getByRole("button", { name: /Review Inbox/i }));
    fireEvent.click(await screen.findByRole("button", { name: /Pick packaging signed team/ }));
    await waitFor(() => {
      expect(screen.getByText(/# Mobile PRD/)).toBeTruthy();
    });
  });
});
