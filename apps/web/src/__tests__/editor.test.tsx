import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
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

describe("Task & PRD inline word processor, localStorage drafts, and CAS 409 recovery", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  it("persists dirty task draft across reload, commits Cmd+S CAS v1->v2, and recovers from 409 conflict", async () => {
    let taskRevision = 1;
    let taskTitle = "Initial task title";
    let taskDesc = "Initial description";
    let updatedAt = "2026-12-07T15:00:00Z";
    let conflictServerState: { revision: number; title: string; desc: string } | null = null;
    const savedBodies: Array<Record<string, unknown>> = [];

    const fetchMock = vi.fn<typeof fetch>().mockImplementation(async (input, init) => {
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
          csrf_token: "csrf-editor",
        });
      }
      if (url.endsWith("/api/v2/inbox")) {
        return jsonResponse({
          api_version: "2.0",
          observed_at: updatedAt,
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
          observed_at: updatedAt,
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
              prds: [{ ref: { prd_id: "default" }, title: "Main PRD", status: "approved" }],
              features: [],
              tasks: [
                {
                  ref: { prd_id: "default", task_id: "T001" },
                  local_id: "T001",
                  prd_ref: { prd_id: "default" },
                  title: taskTitle,
                  status: "ready",
                  priority: "high",
                  dependency_refs: [],
                  acceptance_criteria: ["One"],
                },
              ],
            },
          },
          task_revisions: { "default:T001": taskRevision },
          task_editability: { "default:T001": { editable: true, reason: null } },
          workflow: { enabled: true, versions: { "default:T001": "a".repeat(64) }, actions: {} },
        });
      }
      if (url.endsWith(`/tasks/default/T001/inspection`)) {
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_ID,
          prd_id: "default",
          task_id: "T001",
          stored_task_id: "T001",
          revision: taskRevision,
          editable: true,
          task: {
            id: "T001",
            title: taskTitle,
            status: "ready",
            priority: "high",
            description: taskDesc,
            acceptance_criteria: ["One"],
            verification: { commands: ["npm test"] },
            likely_files: ["src/App.tsx"],
            updated_at: updatedAt,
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
      if (url.endsWith(`/tasks/default/T001/revise`)) {
        const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        savedBodies.push(body);
        if (conflictServerState) {
          taskRevision = conflictServerState.revision;
          taskTitle = conflictServerState.title;
          taskDesc = conflictServerState.desc;
          conflictServerState = null;
          updatedAt = "2026-12-07T15:02:00Z";
          return jsonResponse(
            {
              ok: false,
              error: {
                code: "revision_conflict",
                message: "Task changed since your last read.",
              },
            },
            409,
          );
        }
        taskRevision += 1;
        taskTitle = String(body.title ?? taskTitle);
        taskDesc = String(body.description ?? taskDesc);
        updatedAt = "2026-12-07T15:01:00Z";
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_ID,
          prd_id: "default",
          task_id: "T001",
          stored_task_id: "T001",
          revision: taskRevision,
          editable: true,
          task: {
            id: "T001",
            title: taskTitle,
            status: "ready",
            priority: "high",
            description: taskDesc,
            acceptance_criteria: body.acceptance_criteria ?? ["One"],
            verification: { commands: body.verification_commands ?? ["npm test"] },
            likely_files: body.likely_files ?? ["src/App.tsx"],
            updated_at: updatedAt,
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
      return jsonResponse({});
    });

    const client = new AnvilApiClient({ fetchImpl: fetchMock });
    const firstRender = render(<App client={client} createEventSource={passiveSource} />);

    fireEvent.click(await screen.findByRole("button", { name: /T001/ }));
    const titleInput = (await screen.findByLabelText("Title")) as HTMLInputElement;
    expect(titleInput.value).toBe("Initial task title");

    // Edit title -> stored in localStorage automatically
    fireEvent.change(titleInput, { target: { value: "Edited local title" } });
    expect(window.localStorage.getItem(`anvil:draft:task:${REPO_ID}:default:T001`)).toContain(
      "Edited local title",
    );

    // Unmount and remount ("reload") -> local draft is restored cleanly
    firstRender.unmount();
    render(<App client={client} createEventSource={passiveSource} />);
    fireEvent.click(await screen.findByRole("button", { name: /T001/ }));
    await waitFor(() => {
      expect(((screen.getByLabelText("Title")) as HTMLInputElement).value).toBe(
        "Edited local title",
      );
      expect(screen.getByText("Unsaved draft")).toBeTruthy();
    });

    // Trigger Cmd+S -> CAS saves v1 -> v2 and clears draft
    fireEvent.keyDown(window, { key: "s", metaKey: true });
    await waitFor(() => {
      expect(screen.getByText("v2")).toBeTruthy();
      expect(screen.queryByText("Unsaved draft")).toBeNull();
    });
    expect(savedBodies[0]?.expected_revision).toBe(1);
    expect(savedBodies[0]?.title).toBe("Edited local title");

    // Edit again and hit a 409 conflict on save -> local draft preserved + compare modal
    fireEvent.change(screen.getByLabelText("Title"), {
      target: { value: "Winning local title" },
    });
    conflictServerState = {
      revision: 3,
      title: "Concurrent server title",
      desc: "Concurrent server desc",
    };
    fireEvent.keyDown(window, { key: "s", ctrlKey: true });

    await waitFor(() => {
      expect(screen.getByRole("dialog", { name: /Version Conflict/i })).toBeTruthy();
      expect(screen.getByText(/revision_conflict/)).toBeTruthy();
    });

    // Reload server v3, compare, and Save Over as v4
    fireEvent.click(screen.getByRole("button", { name: "Reload Latest Server Version" }));
    await waitFor(() => {
      expect(screen.getByText("Latest Server Version (v3)")).toBeTruthy();
      expect(screen.getByText(/Concurrent server title/)).toBeTruthy();
    });
    fireEvent.click(screen.getByRole("button", { name: "Save Over as v4" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(screen.getByText("v4")).toBeTruthy();
      expect((screen.getByLabelText("Title") as HTMLInputElement).value).toBe(
        "Winning local title",
      );
    });
    expect(savedBodies[2]?.expected_revision).toBe(3);

    // Trigger a same-revision 409 conflict (e.g. status/updated_at changed while revision stayed v4)
    fireEvent.change(screen.getByLabelText("Title"), {
      target: { value: "Draft against stale status" },
    });
    conflictServerState = {
      revision: 4,
      title: "Server v4 title",
      desc: "Server v4 updated desc",
    };
    fireEvent.keyDown(window, { key: "s", metaKey: true });

    await waitFor(() => {
      expect(screen.getByRole("dialog", { name: /Version Conflict/i })).toBeTruthy();
    });
    fireEvent.click(screen.getByRole("button", { name: "Reload Latest Server Version" }));
    await waitFor(() => {
      expect(screen.getByText("Latest Server Version (v4)")).toBeTruthy();
      expect(screen.getByRole("button", { name: "Discard Draft & Use Server" })).toBeTruthy();
    });
    fireEvent.click(screen.getByRole("button", { name: "Discard Draft & Use Server" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
      expect((screen.getByLabelText("Title") as HTMLInputElement).value).toBe("Server v4 title");
    });
  });

  it("renders safe PRD markdown preview and resolves PRD decisions via Preview -> Confirm", async () => {
    let prdMarkdown = "# Spec\n\n[Click](javascript:alert(1)) <script>evil()</script>\n";
    let prdRevision = 2;
    let decisionsRemaining = [
      {
        id: "D001",
        kind: "needs_decision",
        location: "Architecture",
        context_paragraph: "Choose persistence layer.",
        text: "Use SQLite WAL?",
        suggested_resolution_field: "resolution",
      },
    ];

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
          csrf_token: "csrf-prd",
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
            decision_count: decisionsRemaining.length,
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
              prds: [{ ref: { prd_id: "default" }, title: "Main Spec", status: "draft" }],
              features: [],
              tasks: [],
            },
          },
          task_revisions: {},
          task_editability: {},
          workflow: { enabled: true, versions: {}, actions: {} },
        });
      }
      if (url.endsWith(`/prds/default`)) {
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_ID,
          prd_id: "default",
          title: "Main Spec",
          status: "draft",
          revision: prdRevision,
          is_default: true,
          content_available: true,
          source_digest: "d".repeat(64),
          decisions: decisionsRemaining,
          counts_by_kind: {},
          markdown: prdMarkdown,
        });
      }
      if (url.endsWith(`/prds/default/actions/preview`)) {
        return jsonResponse({
          preview_id: "p".repeat(43),
          title: "Resolve decision D001",
          details: ["Decision: D001", "Resolution: Yes, use SQLite WAL"],
          requires_confirmation: true,
          requires_reason: false,
          resolutions: [],
        });
      }
      if (url.endsWith(`/prds/default/actions/confirm`)) {
        prdRevision += 1;
        prdMarkdown = "# Spec\nResolved.";
        decisionsRemaining = [];
        return jsonResponse({
          api_version: "2.0",
          repository_id: REPO_ID,
          prd_id: "default",
          title: "Main Spec",
          status: "draft",
          revision: prdRevision,
          is_default: true,
          content_available: true,
          source_digest: "e".repeat(64),
          decisions: [],
          counts_by_kind: {},
          markdown: prdMarkdown,
        });
      }
      return jsonResponse({});
    });

    const client = new AnvilApiClient({ fetchImpl: fetchMock });
    render(<App client={client} createEventSource={passiveSource} />);

    fireEvent.click(await screen.findByRole("button", { name: "Edit PRD" }));
    await screen.findByLabelText("PRD markdown document");

    // Verify Markdown preview blocks javascript: URI and escapes script tags
    fireEvent.click(screen.getByRole("tab", { name: "Preview" }));
    expect(document.querySelector('a[href^="javascript:"]')).toBeNull();
    expect(document.querySelector("script")).toBeNull();
    expect(screen.getByText(/<script>evil\(\)<\/script>/)).toBeTruthy();

    // Resolve decision via Preview -> Confirm
    fireEvent.change(screen.getByLabelText("Resolution for D001"), {
      target: { value: "Yes, use SQLite WAL" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Resolve" }));

    await waitFor(() => {
      expect(screen.getByRole("dialog")).toBeTruthy();
      expect(screen.getByText("Resolve decision D001")).toBeTruthy();
    });
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));

    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(screen.getByText("All PRD decisions are resolved.")).toBeTruthy();
      expect(screen.getByText("v3")).toBeTruthy();
    });
  });
});
