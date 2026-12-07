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

function fakeEventSource(): FrontierEventSourceLike {
  return {
    onopen: null,
    onmessage: null,
    onerror: null,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    close: vi.fn(),
  };
}

describe("App shell", () => {
  it("renders navigation rail, theme toggle, repository selection, and keyboard-resizable split pane", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v2/catalog")) {
        return jsonResponse({
          api_version: "2.0",
          machine: { id: "local-box", kind: "local", label: "dev-box" },
          repositories: [
            {
              id: REPO_ID,
              label: "anvil-core",
              project_id: "anvil-ui-v2",
              expected_schema_version: 28,
              native_writer: true,
              writable: true,
            },
          ],
          workflow: { enabled: true, actor: "operator", reason: null },
          csrf_token: "tok-123",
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
            decision_count: 2,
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
          machine: { id: "local-box", kind: "local", label: "dev-box" },
          repository: {
            id: REPO_ID,
            label: "anvil-core",
            project_id: "anvil-ui-v2",
            expected_schema_version: 28,
            native_writer: true,
            writable: true,
          },
          snapshot: { tasks: [] },
          task_revisions: {},
          task_editability: {},
          workflow: { enabled: true, versions: {} },
        });
      }
      return jsonResponse({});
    });

    const client = new AnvilApiClient({ fetchImpl: fetchMock });
    render(<App client={client} createEventSource={fakeEventSource} />);

    await waitFor(() => {
      expect(screen.getByText("anvil-core — Stages & Columns")).toBeTruthy();
    });
    expect(screen.getByText("write: operator")).toBeTruthy();
    expect(screen.getByLabelText("3 pending items")).toBeTruthy();

    const themeBtn = screen.getByRole("button", { name: /Switch theme/i });
    const initialTheme = document.documentElement.dataset.theme;
    fireEvent.click(themeBtn);
    expect(document.documentElement.dataset.theme).not.toBe(initialTheme);

    const separator = screen.getByRole("separator", { name: "Resize workspace panes" });
    const initialValue = Number(separator.getAttribute("aria-valuenow"));
    fireEvent.keyDown(separator, { key: "ArrowRight" });
    expect(Number(separator.getAttribute("aria-valuenow"))).toBeGreaterThan(initialValue);

    fireEvent.click(screen.getByRole("button", { name: /Review Inbox/i }));
    expect(screen.getByText(/1 task\(s\) in review, 2 open PRD decision\(s\)/)).toBeTruthy();
  });
});
