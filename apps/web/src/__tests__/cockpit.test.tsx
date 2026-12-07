import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { AnvilApiClient } from "../api/client";
import type { FrontierEventSourceLike } from "../api/useFrontierEvents";
import { formatRemainingLease, inferHarnessLabel } from "../utils/claimTelemetry";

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

  it("renders claim harness badges, expiring TTL warning, Preview -> Confirm Renew/Release, and Claims & Conflicts / Merge-Check inspector", async () => {
    const now = Date.now();
    let currentTelemetry = {
      claim_id: "C9001",
      claimed_by: "t005-dev",
      session_id: "codex:sess-42",
      created_at: new Date(now - 30 * 60_000).toISOString(),
      lease_expires_at: new Date(now + 10 * 60_000).toISOString(),
      last_heartbeat_at: new Date(now - 5 * 60_000).toISOString(),
      last_renewed_at: new Date(now - 5 * 60_000).toISOString(),
      renewal_count: 2,
      latest_progress_phase: "implementing_ui",
    };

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
          csrf_token: "csrf-claims-1",
        });
      }
      if (url.endsWith("/api/v2/inbox")) {
        return jsonResponse({
          api_version: "2.0",
          observed_at: new Date(now).toISOString(),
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
          observed_at: new Date(now).toISOString(),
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
                  ref: { prd_id: "default", task_id: "T010" },
                  local_id: "T010",
                  prd_ref: { prd_id: "default" },
                  title: "Claimed UI Task",
                  status: "claimed",
                  priority: "high",
                  dependency_refs: [],
                  acceptance_criteria: ["Show telemetry"],
                },
              ],
            },
          },
          claim_telemetry: {
            "default:T010": currentTelemetry,
          },
          task_revisions: { "default:T010": 1 },
          task_editability: { "default:T010": { editable: true, reason: null } },
          workflow: {
            enabled: true,
            versions: { "default:T010": "v".repeat(64) },
            actions: {
              "default:T010": [
                { id: "release", label: "Release", column: "ready", requires_reason: false },
              ],
            },
          },
        });
      }
      if (url.endsWith(`/tasks/default/T010/inspection`)) {
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_ID,
          prd_id: "default",
          task_id: "T010",
          stored_task_id: "T010",
          revision: 1,
          editable: true,
          task: {
            id: "T010",
            title: "Claimed UI Task",
            status: "claimed",
            priority: "high",
            description: "Inspect claim telemetry",
            updated_at: new Date(now).toISOString(),
          },
          actions: [{ id: "release", label: "Release", column: "ready", requires_reason: false }],
          execution: {},
          evidence: null,
          claim_telemetry: currentTelemetry,
          attempt_view: { current: { claim: { id: "C9001", claimed_by: "t005-dev" } } },
          evidence_preflight: {},
          reviews: [],
          git_diff: { available: false, files_changed_count: 0 },
        });
      }
      if (url.endsWith(`/tasks/default/T010/claim/renew/preview`)) {
        return jsonResponse({
          preview_id: "r".repeat(43),
          title: "Renew claim C9001",
          details: ["Task: default:T010", "Claim: C9001"],
          requires_confirmation: true,
          requires_reason: false,
          resolutions: [],
        });
      }
      if (url.endsWith(`/tasks/default/T010/claim/renew/confirm`)) {
        const renewedExpiry = new Date(now + 240 * 60_000).toISOString();
        const renewedAt = new Date(now).toISOString();
        currentTelemetry = {
          ...currentTelemetry,
          lease_expires_at: renewedExpiry,
          last_heartbeat_at: renewedAt,
          last_renewed_at: renewedAt,
          renewal_count: 3,
        };
        return jsonResponse({
          ok: true,
          claim_id: "C9001",
          renewed: true,
          lease_expires_at: renewedExpiry,
          last_heartbeat_at: renewedAt,
          last_renewed_at: renewedAt,
          renewal_count: 3,
          progress_source: "explicit",
        });
      }
      if (url.endsWith(`/tasks/default/T010/preview`)) {
        return jsonResponse({
          preview_id: "x".repeat(43),
          title: "Release claim C9001",
          details: ["Task: default:T010"],
          requires_confirmation: true,
          requires_reason: false,
          resolutions: [],
        });
      }
      if (url.endsWith(`/tasks/default/T010/confirm`)) {
        return jsonResponse({ ok: true, action: "release", claim_id: "C9001" });
      }
      if (url.includes(`/repositories/${REPO_ID}/conflicts`)) {
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_ID,
          project_id: "anvil-ui-v2",
          prd_id: "default",
          count: 1,
          conflict_groups: [
            {
              id: "CG-1",
              name: "Web Shared UI",
              reason: "Shares App.tsx",
              task_ids: ["T010", "T011"],
              active_task_ids: ["T010"],
            },
          ],
          active_claims: [
            {
              ...currentTelemetry,
              prd_id: "default",
              task_id: "default:T010",
              local_task_id: "T010",
              branch: "agent/t010-ui",
            },
          ],
        });
      }
      if (url.endsWith(`/tasks/default/T010/merge-check`)) {
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_ID,
          prd_id: "default",
          task_id: "T010",
          stored_task_id: "T010",
          available: true,
          ok: false,
          branch: "agent/t010-ui",
          base_ref: "main",
          behind_count: 2,
          has_conflicts: true,
          conflict_probe: "merge-tree",
          reason: "Overlaps with sibling branch",
          siblings: {
            conflicts: [
              {
                branch: "agent/t011-other",
                files: ["apps/web/src/App.tsx"],
                tasks: [{ task_id: "T011", claimed_by: "other-dev", claim_id: "C9002" }],
              },
            ],
            shared_surfaces: [
              {
                branch: "agent/t012-css",
                surfaces: [
                  {
                    surface: "styles",
                    files: ["apps/web/src/styles/global.css"],
                    sibling_files: ["apps/web/src/styles/global.css"],
                  },
                ],
                tasks: [{ task_id: "T012", claimed_by: "css-dev", claim_id: "C9003" }],
              },
            ],
          },
        });
      }
      return jsonResponse({});
    });

    expect(inferHarnessLabel("t005-dev", "codex:sess-42")).toBe("codex");
    expect(formatRemainingLease(new Date(now + 10 * 60_000).toISOString(), now).isExpiring).toBe(
      true,
    );

    const client = new AnvilApiClient({ fetchImpl: fetchMock });
    render(<App client={client} createEventSource={passiveSource} />);

    // List row shows harness/actor badge, expiring TTL warning, 2x renewed, and progress phase
    const listTelemetry = await screen.findByTestId("claim-telemetry-list");
    expect(within(listTelemetry).getByText("t005-dev")).toBeTruthy();
    expect(within(listTelemetry).getByText("codex")).toBeTruthy();
    expect(within(listTelemetry).getByText("2x renewed")).toBeTruthy();
    expect(within(listTelemetry).getByText("implementing_ui")).toBeTruthy();
    const listTtl = within(listTelemetry).getByText(/m left/);
    expect(listTtl.className).toContain("is-expiring");

    // Board card renders compact claim badges cleanly inside 220px column
    fireEvent.click(screen.getByRole("tab", { name: "Board" }));
    const boardCard = screen.getByTestId("kanban-card-T010");
    const boardTelemetry = within(boardCard).getByTestId("claim-telemetry-board");
    expect(within(boardTelemetry).getByText("t005-dev")).toBeTruthy();
    expect(within(boardTelemetry).getByText("2x renewed")).toBeTruthy();
    expect(within(boardTelemetry).getByText("implementing_ui")).toBeTruthy();

    // Open Task Inspector -> shows detail telemetry + Renew & Release
    fireEvent.click(within(boardCard).getByRole("button", { name: /Claimed UI Task/ }));
    const detailTelemetry = await screen.findByTestId("claim-telemetry-detail");
    expect(within(detailTelemetry).getByText("C9001")).toBeTruthy();
    expect(within(detailTelemetry).getByText("2x renewed")).toBeTruthy();

    // Click Renew -> Preview -> Confirm -> immediate TTL + renewal_count update
    fireEvent.click(within(detailTelemetry).getByRole("button", { name: "Renew claim lease" }));
    const renewDialog = await screen.findByRole("dialog");
    expect(within(renewDialog).getByText("Renew claim C9001")).toBeTruthy();
    fireEvent.click(within(renewDialog).getByRole("button", { name: "Confirm" }));

    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
      const updatedDetail = screen.getByTestId("claim-telemetry-detail");
      expect(within(updatedDetail).getByText("3x renewed")).toBeTruthy();
      expect(within(updatedDetail).getByText("4h left")).toBeTruthy();
    });

    // Review & Evidence tab also exposes Check Merge
    fireEvent.click(screen.getByRole("tab", { name: "Review & Evidence" }));
    const cockpitMergePanel = await screen.findByTestId("merge-check-panel");
    fireEvent.click(within(cockpitMergePanel).getByRole("button", { name: "Check Merge" }));
    await waitFor(() => {
      expect(within(cockpitMergePanel).getByText("CONFLICTS")).toBeTruthy();
      expect(within(cockpitMergePanel).getByText("2 behind")).toBeTruthy();
      expect(within(cockpitMergePanel).getByText(/apps\/web\/src\/App\.tsx/)).toBeTruthy();
    });

    // Claims & Conflicts lens shows active claim, conflict group, and Merge Check + Release
    fireEvent.click(screen.getByRole("button", { name: "Claims & Conflicts" }));
    const claimsRegion = await screen.findByRole("region", {
      name: "Active Claims and Conflicts",
    });
    expect(within(claimsRegion).getByText("Web Shared UI")).toBeTruthy();
    expect(within(claimsRegion).getByText("1 active")).toBeTruthy();
    expect(within(claimsRegion).getAllByText("agent/t010-ui").length).toBeGreaterThanOrEqual(1);

    // Release from Claims & Conflicts routes through Preview -> Confirm
    fireEvent.click(within(claimsRegion).getByRole("button", { name: "Release claim" }));
    const releaseDialog = await screen.findByRole("dialog");
    expect(within(releaseDialog).getByText("Release claim C9001")).toBeTruthy();
    fireEvent.click(within(releaseDialog).getByRole("button", { name: "Confirm" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
  });
});
