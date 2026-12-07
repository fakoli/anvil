import { fireEvent, render, screen, waitFor } from "@testing-library/react";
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

describe("Review & Evidence cockpit and preview-first Agentic Strip", () => {
  it("renders 3-reviewer gate, command proofs, escaped unified git diff, and executes preview-first run/continue", async () => {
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
          csrf_token: "csrf-cockpit",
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
      if (url.includes(`/repositories/${REPO_ID}/snapshot`)) {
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
              prds: [{ ref: { prd_id: "default" }, title: "Main", status: "approved" }],
              features: [],
              tasks: [
                {
                  ref: { prd_id: "default", task_id: "T001" },
                  local_id: "T001",
                  prd_ref: { prd_id: "default" },
                  title: "Verify review cockpit",
                  status: "needs_review",
                  priority: "high",
                  dependency_refs: [],
                  acceptance_criteria: ["All 3 PASS"],
                },
              ],
            },
          },
          task_revisions: { "default:T001": 1 },
          task_editability: { "default:T001": { editable: false, reason: "Pending review" } },
          workflow: {
            enabled: true,
            versions: { "default:T001": "a".repeat(64) },
            actions: {
              "default:T001": [
                { id: "approve", label: "Approve", column: "closed", requires_reason: false },
              ],
            },
          },
        });
      }
      if (url.endsWith(`/tasks/default/T001/inspection`)) {
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_ID,
          prd_id: "default",
          task_id: "T001",
          stored_task_id: "T001",
          revision: 1,
          editable: false,
          editability_reason: "Pending review",
          task: {
            id: "T001",
            title: "Verify review cockpit",
            status: "needs_review",
            priority: "high",
            description: "Cockpit test task",
            updated_at: "2026-12-07T15:00:00Z",
          },
          actions: [{ id: "approve", label: "Approve", column: "closed", requires_reason: false }],
          execution: { run: true },
          evidence: {
            evidence_id: "EV1001",
            submitted_by: "agent-1",
            commands_run: ["pytest -q"],
            files_changed: ["src/main.py"],
          },
          attempt_view: {
            current: {
              reviews: [
                {
                  reviewed_by: "critic",
                  angle: "Correctness",
                  decision: "accepted",
                  reason: "Solid.",
                },
                {
                  reviewed_by: "security",
                  angle: "CSP",
                  decision: "accepted",
                  reason: "Safe.",
                },
                {
                  reviewed_by: "sentinel",
                  angle: "Evidence",
                  decision: "accepted",
                  reason: "Verified.",
                },
              ],
            },
            history: {
              reviews: [
                {
                  kind: "acceptance_invalidation",
                  reviewed_by: "stale-reviewer",
                  angle: "Prior",
                  decision: "rejected",
                  reason: "Prior attempt",
                },
              ],
            },
          },
          evidence_preflight: {
            problems: [],
            required_command_proofs: [{ command: "pytest -q", satisfied: true }],
          },
          reviews: [
            { reviewed_by: "critic", angle: "Correctness", decision: "accepted", reason: "Solid." },
            { reviewed_by: "security", angle: "CSP", decision: "accepted", reason: "Safe." },
            { reviewed_by: "sentinel", angle: "Evidence", decision: "accepted", reason: "Verified." },
            {
              kind: "acceptance_invalidation",
              reviewed_by: "stale-reviewer",
              angle: "Prior",
              decision: "rejected",
              reason: "Prior attempt",
            },
          ],
          git_diff: {
            available: true,
            base_ref: "main",
            files_changed_count: 1,
            files: [{ path: "src/main.py", additions: 2, deletions: 1, binary: false }],
            patch:
              "diff --git a/src/main.py b/src/main.py\n@@ -1,2 +1,3 @@\n-old\n+<img src=x onerror=alert(1)>\n+new",
          },
        });
      }
      if (url.endsWith(`/execution/preview`)) {
        return jsonResponse({
          preview_id: "e".repeat(43),
          inspection_id: "i".repeat(43),
          operation: "run",
          title: "Run task T001",
          details: ["Task: T001", "Source: main"],
          requires_confirmation: true,
        });
      }
      if (url.endsWith(`/execution/confirm`)) {
        return jsonResponse(
          {
            operation: "run",
            state: "dispatched",
            dispatch_state: "consumed",
            inspection_id: "i".repeat(43),
            run_id: "RUN-42",
            task_id: "T001",
            acceptance: "not_granted",
            continuation: {
              state: "requires_preview",
              prior_run_id: "RUN-42",
              reason: "Ready to continue.",
            },
          },
          202,
        );
      }
      return jsonResponse({});
    });

    const client = new AnvilApiClient({ fetchImpl: fetchMock });
    render(<App client={client} createEventSource={passiveSource} />);

    fireEvent.click(await screen.findByRole("button", { name: /T001/ }));
    fireEvent.click(await screen.findByRole("tab", { name: "Review & Evidence" }));

    expect(screen.getByText("Adversarial Review Gate (3/3 PASS)")).toBeTruthy();
    expect(screen.getByText("critic")).toBeTruthy();
    expect(screen.queryByText("stale-reviewer")).toBeNull();
    expect(screen.getByText("SATISFIED")).toBeTruthy();
    expect(screen.getByLabelText("Unified diff hunks").textContent).toContain(
      "<img src=x onerror=alert(1)>",
    );
    expect(document.querySelector("img")).toBeNull();

    // Agentic Strip Preview Run -> Confirm
    fireEvent.click(screen.getByRole("button", { name: "Preview Run" }));
    await waitFor(() => {
      expect(screen.getByRole("dialog")).toBeTruthy();
      expect(screen.getByText("Run task T001")).toBeTruthy();
    });
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));

    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(screen.getByText("RUN-42")).toBeTruthy();
      expect(screen.getByText("not_granted")).toBeTruthy();
      expect(screen.getByRole("button", { name: "Preview Continue" })).toBeTruthy();
    });
  });

  it("excludes acceptance_invalidation markers and invalidated accepted reviews inside attempt_view.current.reviews", async () => {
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
          csrf_token: "csrf-cockpit-2",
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
      if (url.includes(`/repositories/${REPO_ID}/snapshot`)) {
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
              prds: [{ ref: { prd_id: "default" }, title: "Main", status: "approved" }],
              features: [],
              tasks: [
                {
                  ref: { prd_id: "default", task_id: "T002" },
                  local_id: "T002",
                  prd_ref: { prd_id: "default" },
                  title: "Invalidated task",
                  status: "needs_review",
                  priority: "high",
                  dependency_refs: [],
                  acceptance_criteria: [],
                },
              ],
            },
          },
          task_revisions: { "default:T002": 1 },
          task_editability: {},
          workflow: { enabled: true, versions: {}, actions: {} },
        });
      }
      if (url.endsWith(`/tasks/default/T002/inspection`)) {
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_ID,
          prd_id: "default",
          task_id: "T002",
          stored_task_id: "T002",
          revision: 1,
          editable: false,
          task: {
            id: "T002",
            title: "Invalidated task",
            status: "needs_review",
            priority: "high",
            description: "Desc",
            updated_at: "2026-12-07T15:00:00Z",
          },
          actions: [],
          execution: {},
          evidence: null,
          attempt_view: {
            current: {
              reviews: [
                {
                  event_id: "EV-ACC-1",
                  reviewed_by: "stale-accepter",
                  angle: "Correctness",
                  decision: "accepted",
                  reason: "Accepted before invalidation",
                },
                {
                  kind: "acceptance_invalidation",
                  reviewed_by: "reopener",
                  decision: "rejected",
                  invalidation: { accepted_event_id: "EV-ACC-1" },
                },
              ],
            },
          },
          evidence_preflight: {},
          reviews: [],
          git_diff: { available: false, files_changed_count: 0 },
        });
      }
      return jsonResponse({});
    });

    const client = new AnvilApiClient({ fetchImpl: fetchMock });
    render(<App client={client} createEventSource={passiveSource} />);

    fireEvent.click(await screen.findByRole("button", { name: /T002/ }));
    fireEvent.click(await screen.findByRole("tab", { name: "Review & Evidence" }));

    expect(screen.getByText("Adversarial Review Gate (0/3 PASS)")).toBeTruthy();
    expect(screen.queryByText("stale-accepter")).toBeNull();
    expect(screen.queryByText("reopener")).toBeNull();
  });
});
