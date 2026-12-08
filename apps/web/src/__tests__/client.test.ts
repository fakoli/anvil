import { describe, expect, it, vi } from "vitest";
import { AnvilApiClient, ApiV2ClientError } from "../api/client";

const REPO_ID = "0123456789abcdef01234567";

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8" },
  });
}

describe("AnvilApiClient", () => {
  it("captures CSRF token from getCatalog and injects X-Anvil-CSRF on POST", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        jsonResponse({
          api_version: "2.0",
          machine: { id: "local-box", kind: "local", label: "workstation" },
          repositories: [],
          workflow: { enabled: true, actor: "operator", reason: null },
          csrf_token: "csrf-secret-123",
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          details: ["Claim T001"],
          preview_id: "p".repeat(43),
          requires_confirmation: true,
          requires_reason: false,
          resolutions: [],
          title: "Claim task",
        }),
      );

    const client = new AnvilApiClient({ fetchImpl: fetchMock });
    const catalog = await client.getCatalog();
    expect(catalog.csrf_token).toBe("csrf-secret-123");
    expect(client.getCsrfToken()).toBe("csrf-secret-123");

    const preview = await client.previewTaskAction(REPO_ID, "default", "T001", {
      action: "claim",
      task_version: "a".repeat(64),
    });
    expect(preview.title).toBe("Claim task");

    const postCall = fetchMock.mock.calls[1];
    expect(postCall?.[0]).toBe(`/api/v2/repositories/${REPO_ID}/tasks/default/T001/preview`);
    const init = postCall?.[1] as RequestInit;
    const headers = init.headers as Record<string, string>;
    expect(headers["X-Anvil-CSRF"]).toBe("csrf-secret-123");
    expect(headers["Content-Type"]).toBe("application/json");
    expect(init.credentials).toBe("same-origin");
  });

  it("refuses POST mutations cleanly when CSRF token is absent", async () => {
    const fetchMock = vi.fn<typeof fetch>();
    const client = new AnvilApiClient({ fetchImpl: fetchMock });

    await expect(
      client.confirmBundleClaim(REPO_ID, "B001", {
        preview_id: "p".repeat(43),
        confirmed: true,
      }),
    ).rejects.toMatchObject({
      status: 403,
      code: "csrf_missing",
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects colons and traversal in prd_id/task_id and encodes bundle_id cleanly", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      jsonResponse({ ok: true, bundle_id: "ui:B001" }),
    );
    const client = new AnvilApiClient({ fetchImpl: fetchMock, csrfToken: "tok" });

    await expect(client.getPrdDocument(REPO_ID, "ui:extra")).rejects.toMatchObject({
      status: 400,
      code: "invalid_identifier",
    });
    await expect(client.getTaskInspection(REPO_ID, "default", "bad..id")).rejects.toMatchObject({
      status: 400,
      code: "invalid_identifier",
    });
    expect(fetchMock).not.toHaveBeenCalled();

    const bundleRes = await client.confirmBundleClaim(REPO_ID, "ui:B001", {
      preview_id: "p".repeat(43),
      confirmed: true,
    });
    expect(bundleRes.bundle_id).toBe("ui:B001");
    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      `/api/v2/repositories/${REPO_ID}/bundles/ui%3AB001/claim/confirm`,
    );
  });

  it("parses JSON error envelopes (including 409 outcome_unknown) and HTML/empty HTTP errors", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        jsonResponse(
          {
            ok: false,
            error: {
              code: "outcome_unknown",
              message: "Result could not be confirmed.",
            },
          },
          409,
        ),
      )
      .mockResolvedValueOnce(
        new Response("<h1>Method Not Allowed</h1>", {
          status: 405,
          headers: { "Content-Type": "text/html" },
        }),
      )
      .mockResolvedValueOnce(new Response("", { status: 503 }))
      .mockResolvedValueOnce(new Response("", { status: 503 }))
      .mockResolvedValueOnce(new Response("", { status: 503 }));

    const client = new AnvilApiClient({
      fetchImpl: fetchMock,
      csrfToken: "tok",
      getRetryDelaysMs: [1, 1],
    });

    let caughtUnknown: unknown;
    try {
      await client.confirmExecution(REPO_ID, { preview_id: "p".repeat(43), confirmed: true });
    } catch (err) {
      caughtUnknown = err;
    }
    expect(caughtUnknown).toBeInstanceOf(ApiV2ClientError);
    expect((caughtUnknown as ApiV2ClientError).isOutcomeUnknown).toBe(true);

    await expect(client.getInbox()).rejects.toMatchObject({
      status: 405,
      code: "http_405",
      isOutcomeUnknown: false,
    });

    await expect(client.listBundles(REPO_ID, { prd_id: "default" })).rejects.toMatchObject({
      status: 503,
      code: "http_503",
    });
  });

  it("validates getEventsUrl and covers all remaining API v2 endpoints cleanly", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockImplementation(async () => jsonResponse({ ok: true }));
    const client = new AnvilApiClient({
      baseUrl: "http://127.0.0.1:8780",
      fetchImpl: fetchMock,
      csrfToken: "tok",
    });

    expect(client.getEventsUrl()).toBe("http://127.0.0.1:8780/api/v2/events");
    expect(client.getEventsUrl(REPO_ID)).toBe(
      `http://127.0.0.1:8780/api/v2/events?repository_id=${REPO_ID}`,
    );

    const ac = new AbortController();
    await client.getRepositorySnapshot(REPO_ID, { signal: ac.signal });
    await client.getTaskInspection(REPO_ID, "default", "T001");
    await client.getPrdDocument(REPO_ID, "default");
    await client.reviseTask(REPO_ID, "default", "T001", {
      expected_revision: 1,
      expected_status: "ready",
      expected_updated_at: "2026-12-07T00:00:00Z",
      title: "Updated",
    });
    await client.revisePrd(REPO_ID, "default", { expected_revision: 1, markdown: "# PRD" });
    await client.confirmTaskAction(REPO_ID, "default", "T001", {
      preview_id: "p".repeat(43),
      confirmed: true,
    });
    await client.previewPrdAction(REPO_ID, "default", { action: "review", expected_revision: 1 });
    await client.confirmPrdAction(REPO_ID, "default", {
      preview_id: "p".repeat(43),
      confirmed: true,
    });
    await client.previewBundleClaim(REPO_ID, "B001");
    await client.previewExecution(REPO_ID, {
      operation: "run",
      prd_id: "default",
      task_id: "T001",
      task_version: "a".repeat(64),
    });
    await client.previewExecutionMetadata(REPO_ID);
    await client.confirmExecutionMetadata(REPO_ID, {
      preview_id: "p".repeat(43),
      confirmed: true,
    });
    await client.getSettings();
    await client.getHarnesses();
    await client.previewSettingsUpdate({ llm_provider: "agy" });
    await client.confirmSettingsUpdate({
      preview_id: "s".repeat(43),
      confirmed: true,
    });

    expect(fetchMock).toHaveBeenCalledTimes(16);
    expect(fetchMock.mock.calls[12]?.[0]).toBe("http://127.0.0.1:8780/api/v2/settings");
    expect(fetchMock.mock.calls[13]?.[0]).toBe("http://127.0.0.1:8780/api/v2/harnesses");
    expect(fetchMock.mock.calls[14]?.[0]).toBe("http://127.0.0.1:8780/api/v2/settings/preview");
    expect(fetchMock.mock.calls[15]?.[0]).toBe("http://127.0.0.1:8780/api/v2/settings/confirm");
    expect(fetchMock.mock.calls[1]?.[0]).toBe(
      `http://127.0.0.1:8780/api/v2/repositories/${REPO_ID}/tasks/default/T001/inspection`,
    );
    expect(fetchMock.mock.calls[2]?.[0]).toBe(
      `http://127.0.0.1:8780/api/v2/repositories/${REPO_ID}/prds/default`,
    );

    client.setCsrfToken("bad\ntoken");
    await expect(client.previewBundleClaim(REPO_ID, "B001")).rejects.toMatchObject({
      status: 403,
      code: "csrf_missing",
    });

    client.setCsrfToken("valid-tok");
    fetchMock.mockResolvedValueOnce(new Response("{not json", { status: 200 }));
    await expect(client.getInbox()).rejects.toMatchObject({
      status: 502,
      code: "invalid_response",
    });

    fetchMock.mockResolvedValueOnce(
      jsonResponse({ ok: false, error: { code: "", message: "bad" } }, 502),
    );
    await expect(client.getInbox()).rejects.toMatchObject({
      status: 502,
      code: "http_502",
    });
  });

  it("supports conflicts, merge-check, and claim renew preview/confirm with identifier validation", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockImplementation(async () => jsonResponse({ ok: true }));
    const client = new AnvilApiClient({
      baseUrl: "http://127.0.0.1:8780",
      fetchImpl: fetchMock,
      csrfToken: "tok-claim",
    });

    await client.getConflicts(REPO_ID);
    await client.getConflicts(REPO_ID, { prd_id: "default" });
    await client.getMergeCheck(REPO_ID, "default", "T001");
    await client.previewClaimRenew(REPO_ID, "default", "T001", {
      claim_id: "C123",
      lease_minutes: 60,
    });
    await client.confirmClaimRenew(REPO_ID, "default", "T001", {
      preview_id: "c".repeat(43),
      confirmed: true,
    });

    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      `http://127.0.0.1:8780/api/v2/repositories/${REPO_ID}/conflicts`,
    );
    expect(fetchMock.mock.calls[1]?.[0]).toBe(
      `http://127.0.0.1:8780/api/v2/repositories/${REPO_ID}/conflicts?prd_id=default`,
    );
    expect(fetchMock.mock.calls[2]?.[0]).toBe(
      `http://127.0.0.1:8780/api/v2/repositories/${REPO_ID}/tasks/default/T001/merge-check`,
    );
    expect(fetchMock.mock.calls[3]?.[0]).toBe(
      `http://127.0.0.1:8780/api/v2/repositories/${REPO_ID}/tasks/default/T001/claim/renew/preview`,
    );
    expect(fetchMock.mock.calls[4]?.[0]).toBe(
      `http://127.0.0.1:8780/api/v2/repositories/${REPO_ID}/tasks/default/T001/claim/renew/confirm`,
    );

    await expect(client.getMergeCheck(REPO_ID, "bad:prd", "T001")).rejects.toMatchObject({
      code: "invalid_identifier",
    });
    await expect(
      client.previewClaimRenew(REPO_ID, "default", "../escape"),
    ).rejects.toMatchObject({
      code: "invalid_identifier",
    });
  });

  it("supports overseer score, plan, review-tasks, prd create, and bundle create/checkpoint endpoints", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockImplementation(async () => jsonResponse({ ok: true }));
    const client = new AnvilApiClient({
      baseUrl: "http://127.0.0.1:8780",
      fetchImpl: fetchMock,
      csrfToken: "tok-overseer",
    });

    await client.previewPrdCreate(REPO_ID, { prd_id: "campaign-x", title: "Campaign X" });
    await client.confirmPrdCreate(REPO_ID, { preview_id: "p".repeat(43), confirmed: true });
    await client.previewScore(REPO_ID, { prd_id: "default", use_llm: false });
    await client.confirmScore(REPO_ID, { preview_id: "s".repeat(43), confirmed: true });
    await client.listScoreJobs(REPO_ID);
    await client.getScoreJob(REPO_ID, "job123");
    await client.previewPlan(REPO_ID, { prd_id: "default", use_llm: false });
    await client.confirmPlan(REPO_ID, { preview_id: "l".repeat(43), confirmed: true });
    await client.previewReviewTasks(REPO_ID, { prd_id: "default" });
    await client.confirmReviewTasks(REPO_ID, { preview_id: "r".repeat(43), confirmed: true });
    await client.previewBundleCreate(REPO_ID, {
      bundle_id: "B001",
      prd_id: "default",
      task_ids: ["T001", "T002"],
    });
    await client.confirmBundleCreate(REPO_ID, { preview_id: "b".repeat(43), confirmed: true });
    await client.previewBundleCheckpoint(REPO_ID, "B001", {
      commit_sha: "abc1234",
      pr_url: "https://example.test/pull/1",
    });
    await client.confirmBundleCheckpoint(REPO_ID, "B001", {
      preview_id: "k".repeat(43),
      confirmed: true,
    });

    expect(fetchMock).toHaveBeenCalledTimes(14);
    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      `http://127.0.0.1:8780/api/v2/repositories/${REPO_ID}/prds/create/preview`,
    );
    expect(fetchMock.mock.calls[3]?.[0]).toBe(
      `http://127.0.0.1:8780/api/v2/repositories/${REPO_ID}/score/confirm`,
    );
    expect(fetchMock.mock.calls[5]?.[0]).toBe(
      `http://127.0.0.1:8780/api/v2/repositories/${REPO_ID}/score/jobs/job123`,
    );
    expect(fetchMock.mock.calls[12]?.[0]).toBe(
      `http://127.0.0.1:8780/api/v2/repositories/${REPO_ID}/bundles/B001/checkpoint/preview`,
    );

    await expect(
      client.previewPrdCreate(REPO_ID, { prd_id: "create", title: "Bad" }),
    ).rejects.toMatchObject({ code: "invalid_identifier" });
    await expect(
      client.previewBundleCheckpoint(REPO_ID, "B001", { pr_url: "javascript:alert(1)" }),
    ).rejects.toMatchObject({ code: "invalid_request" });
    await expect(client.getScoreJob(REPO_ID, "bad..job")).rejects.toMatchObject({
      code: "invalid_identifier",
    });
  });

  it("calls getHostDiagnostics on /api/v2/host", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      new Response(
        JSON.stringify({
          api_version: "2.0",
          observed_at: "2026-12-07T16:00:00Z",
          host_label: "local-box",
          machine: { id: "local", kind: "local", label: "local-box" },
          anvil_version: "0.2.0",
          schema_version: 28,
          enrolled_repositories: 2,
          write_policy: {
            allow_writes: true,
            actor: "operator",
            mode: "read_write",
            writable_repositories: 2,
            read_only_repositories: 0,
            allowed_origins_count: 0,
          },
          logs: [],
          logs_truncated: false,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );
    const client = new AnvilApiClient({
      baseUrl: "http://127.0.0.1:8780",
      fetchImpl: fetchMock,
    });
    const host = await client.getHostDiagnostics();
    expect(host.host_label).toBe("local-box");
    expect(host.schema_version).toBe(28);
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8780/api/v2/host",
      expect.objectContaining({ method: "GET" }),
    );
  });

  it("retries transient 503 on GET requests cleanly without retrying POST mutations", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(new Response("", { status: 503 }))
      .mockResolvedValueOnce(jsonResponse({ api_version: "2.0", observed_at: "2026-12-08T00:00:00Z", tasks: [], decisions: [], repository_errors: [], summary: { repositories_total: 0, repositories_ok: 0, repositories_failed: 0, needs_review_count: 0, decision_count: 0 } }))
      .mockResolvedValueOnce(new Response("", { status: 503 }));

    const client = new AnvilApiClient({
      baseUrl: "http://127.0.0.1:8780",
      fetchImpl: fetchMock,
      csrfToken: "tok",
      getRetryDelaysMs: [1, 1],
    });
    const inbox = await client.getInbox();
    expect(inbox.summary.repositories_total).toBe(0);
    expect(fetchMock).toHaveBeenCalledTimes(2);

    await expect(
      client.openRepository({ root: "/data/workspaces/demo" }),
    ).rejects.toMatchObject({ status: 503, code: "http_503" });
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("calls browseFilesystem, openRepository, and closeRepository endpoints", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        jsonResponse({
          api_version: "2.0",
          current_path: "/data/workspaces",
          parent_path: "/data",
          roots: [{ label: "workspaces", path: "/data/workspaces" }],
          entries: [],
          entries_truncated: false,
          current_has_anvil_state: false,
          current_already_open: false,
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          api_version: "2.0",
          action: "opened",
          repository: {
            id: REPO_ID,
            label: "Demo Repo",
            project_id: "demo",
            expected_schema_version: 28,
            native_writer: true,
            writable: true,
            source: "web_ui",
            removable: true,
          },
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          api_version: "2.0",
          action: "closed",
          repository_id: REPO_ID,
        }),
      );

    const client = new AnvilApiClient({
      baseUrl: "http://127.0.0.1:8780",
      fetchImpl: fetchMock,
      csrfToken: "tok",
    });
    const browse = await client.browseFilesystem("/data/workspaces");
    expect(browse.current_path).toBe("/data/workspaces");
    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "http://127.0.0.1:8780/api/v2/filesystem/browse?path=%2Fdata%2Fworkspaces",
    );

    const opened = await client.openRepository({ root: "/data/workspaces/demo" });
    expect(opened.action).toBe("opened");
    expect(opened.repository.removable).toBe(true);

    const closed = await client.closeRepository(REPO_ID);
    expect(closed.repository_id).toBe(REPO_ID);
  });
});
