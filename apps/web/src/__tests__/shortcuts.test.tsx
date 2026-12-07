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

describe("Keyboard shortcuts (j/k navigation and Cmd+K command palette)", () => {
  it("steps tasks with j/k except inside inputs, and jumps via Cmd+K command palette", async () => {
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
          csrf_token: "csrf-keys",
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
                  ref: { prd_id: "default", task_id: "T001" },
                  local_id: "T001",
                  prd_ref: { prd_id: "default" },
                  title: "Alpha task",
                  status: "ready",
                  priority: "high",
                  dependency_refs: [],
                  acceptance_criteria: [],
                },
                {
                  ref: { prd_id: "default", task_id: "T002" },
                  local_id: "T002",
                  prd_ref: { prd_id: "default" },
                  title: "Beta target task",
                  status: "ready",
                  priority: "medium",
                  dependency_refs: [],
                  acceptance_criteria: [],
                },
              ],
            },
          },
          task_revisions: { "default:T001": 1, "default:T002": 1 },
          task_editability: {},
          workflow: { enabled: true, versions: {}, actions: {} },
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
          editable: true,
          task: {
            id: "T001",
            title: "Alpha task",
            status: "ready",
            priority: "high",
            description: "First detail",
            updated_at: "2026-12-07T15:00:00Z",
          },
          actions: [],
          execution: {},
          evidence: null,
          attempt_view: {},
          evidence_preflight: {},
          reviews: [],
          git_diff: { available: false, files_changed_count: 0 },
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
          editable: true,
          task: {
            id: "T002",
            title: "Beta target task",
            status: "ready",
            priority: "medium",
            description: "Second detail",
            updated_at: "2026-12-07T15:00:00Z",
          },
          actions: [],
          execution: {},
          evidence: null,
          attempt_view: {},
          evidence_preflight: {},
          reviews: [],
          git_diff: { available: false, files_changed_count: 0 },
        });
      }
      return jsonResponse({});
    });

    const client = new AnvilApiClient({ fetchImpl: fetchMock });
    render(<App client={client} createEventSource={passiveSource} />);

    await screen.findByText("Alpha task");

    // Press j from document -> selects T001; press j again -> steps to T002
    fireEvent.keyDown(window, { key: "j" });
    await waitFor(() => {
      expect((screen.getByLabelText("Title") as HTMLInputElement).value).toBe("Alpha task");
    });

    fireEvent.keyDown(window, { key: "j" });
    await waitFor(() => {
      expect((screen.getByLabelText("Title") as HTMLInputElement).value).toBe("Beta target task");
    });

    // Pressing k while focused inside Title input must NOT change selection back to T001
    const titleInput = screen.getByLabelText("Title") as HTMLInputElement;
    titleInput.focus();
    fireEvent.keyDown(titleInput, { key: "k" });
    expect((screen.getByLabelText("Title") as HTMLInputElement).value).toBe("Beta target task");

    // Blur back to document body and press k -> steps back to T001
    titleInput.blur();
    fireEvent.keyDown(document.body, { key: "k" });
    await waitFor(() => {
      expect((screen.getByLabelText("Title") as HTMLInputElement).value).toBe("Alpha task");
    });

    // Open Cmd+K command palette and jump to Beta target task
    fireEvent.keyDown(window, { key: "k", metaKey: true });
    const searchBox = await screen.findByLabelText("Search commands, PRDs, and tasks");
    fireEvent.change(searchBox, { target: { value: "Beta target" } });
    fireEvent.keyDown(searchBox, { key: "Enter" });
    await waitFor(() => {
      expect((screen.getByLabelText("Title") as HTMLInputElement).value).toBe("Beta target task");
    });
  });
});
