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

describe("ColumnsView drag-and-drop & Preview -> Confirm flow", () => {
  it("opens Preview -> Confirm modal on drag drop and moves card only after confirm + snapshot refresh", async () => {
    let taskStatus = "drafted";
    let versionHash = "a".repeat(64);
    let confirmed = false;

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
          csrf_token: "csrf-kanban",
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
            prds: [{ ref: { prd_id: "default" }, title: "Main", status: "approved" }],
            tasks: [
              {
                ref: { prd_id: "default", task_id: "T001" },
                local_id: "T001",
                prd_ref: { prd_id: "default" },
                title: "Kanban draggable card",
                status: taskStatus,
                priority: "medium",
                dependency_refs: [],
                acceptance_criteria: ["Passes gate"],
              },
            ],
          },
          task_revisions: { "default:T001": 1 },
          task_editability: {},
          workflow: {
            enabled: true,
            versions: { "default:T001": versionHash },
            actions: {
              "default:T001":
                taskStatus === "drafted"
                  ? [
                      {
                        id: "ready",
                        label: "Make ready",
                        column: "ready",
                        requires_reason: false,
                      },
                      {
                        id: "block",
                        label: "Mark blocked",
                        column: "blocked",
                        requires_reason: true,
                      },
                    ]
                  : [],
            },
          },
        });
      }
      if (url.endsWith(`/tasks/default/T001/preview`)) {
        return jsonResponse({
          preview_id: "p".repeat(43),
          title: "Promote T001 to Ready",
          details: ["Task default:T001 drafted -> ready"],
          requires_confirmation: true,
          requires_reason: false,
          resolutions: [],
        });
      }
      if (url.endsWith(`/tasks/default/T001/confirm`)) {
        confirmed = true;
        taskStatus = "ready";
        versionHash = "b".repeat(64);
        return jsonResponse({ ok: true });
      }
      return jsonResponse({});
    });

    const client = new AnvilApiClient({ fetchImpl: fetchMock });
    render(<App client={client} createEventSource={passiveSource} />);

    await waitFor(() => {
      expect(screen.getByRole("tab", { name: "Columns" })).toBeTruthy();
    });
    fireEvent.click(screen.getByRole("tab", { name: "Columns" }));

    const card = await screen.findByTestId("kanban-card-T001");
    const backlogCol = screen.getByLabelText("Backlog column");
    const readyCol = screen.getByLabelText("Ready column");
    const reviewCol = screen.getByLabelText("Needs Review column");

    expect(backlogCol.contains(card)).toBe(true);

    // Dropping onto an illegal column (Needs Review) must refuse without previewing
    const dtIllegal = { setData: vi.fn(), getData: () => "default:T001", dropEffect: "move" };
    fireEvent.dragStart(card, { dataTransfer: dtIllegal });
    fireEvent.drop(reviewCol, { dataTransfer: dtIllegal });
    expect(screen.getByText(/cannot move directly to needs_review/)).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();

    // Dropping onto legal Ready column triggers Preview -> Confirm modal
    const dtValid = { setData: vi.fn(), getData: () => "default:T001", dropEffect: "move" };
    fireEvent.dragStart(card, { dataTransfer: dtValid });
    fireEvent.dragOver(readyCol, { dataTransfer: dtValid });
    fireEvent.drop(readyCol, { dataTransfer: dtValid });

    await waitFor(() => {
      expect(screen.getByRole("dialog")).toBeTruthy();
      expect(screen.getByText("Promote T001 to Ready")).toBeTruthy();
    });

    // Before Confirm: card stays in Backlog (zero optimistic mutation!)
    expect(backlogCol.contains(screen.getByTestId("kanban-card-T001"))).toBe(true);
    expect(readyCol.contains(screen.getByTestId("kanban-card-T001"))).toBe(false);
    expect(confirmed).toBe(false);

    // Click Confirm -> card moves canonically after snapshot refresh
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => {
      expect(confirmed).toBe(true);
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(screen.getByLabelText("Ready column").contains(screen.getByTestId("kanban-card-T001"))).toBe(true);
    });
  });
});
