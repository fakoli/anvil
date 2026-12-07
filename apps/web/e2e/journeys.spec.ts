import { expect, test } from "@playwright/test";

test.describe.serial("Anvil Web v2 — CLI-Parity & UI-Native User Journeys", () => {
  test("J01–J11 full workbench and overseer workflows over live schema-28 fixture", async ({
    browser,
    page,
  }) => {
    test.setTimeout(60_000);
    const consoleErrors: string[] = [];
    const pageErrors: string[] = [];
    const unexpectedApiErrors: string[] = [];

    page.on("console", (msg) => {
      if (msg.type() === "error") {
        consoleErrors.push(msg.text());
      }
    });
    page.on("pageerror", (err) => pageErrors.push(String(err)));
    page.on("response", (resp) => {
      if (resp.url().includes("/api/") && resp.status() >= 400) {
        unexpectedApiErrors.push(`${resp.status()} ${resp.url()}`);
      }
    });

    // J01: Initial load, live SSE frontier, & Repository dropdown switching (Alpha <-> Beta)
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator('[data-status="connected"]')).toBeVisible();

    const repoSelect = page.getByLabel("Select repository");
    await expect(repoSelect).toBeVisible();
    await expect(page.getByText("Implement multiply and tests")).toBeVisible();

    // Verify no horizontal rail clipping on selector or footer
    const railClipped = await page.evaluate(() => {
      const els = Array.from(
        document.querySelectorAll(".nav-rail .rail-repo-select, .nav-rail .rail-repo-sub"),
      );
      return els.some(
        (el) =>
          el.scrollWidth > el.clientWidth + 2 &&
          getComputedStyle(el).textOverflow !== "ellipsis",
      );
    });
    expect(railClipped).toBe(false);

    // Switch to Beta Service via repository dropdown, verify Beta task loads, then return to Alpha App
    await repoSelect.selectOption({ label: "Beta Service" });
    await expect(page.getByText("Implement health check handler")).toBeVisible();
    await repoSelect.selectOption({ label: "Alpha App" });
    await expect(page.getByText("Implement multiply and tests")).toBeVisible();

    // J02: Workspace-only view controls (List / Board / Dependencies) absent on Inbox, Bundles, Frontier
    await expect(page.getByRole("tab", { name: "List" })).toBeVisible();
    await expect(page.getByRole("tab", { name: "Board" })).toBeVisible();
    await expect(page.getByRole("tab", { name: "Dependencies" })).toBeVisible();

    await page.getByRole("button", { name: /Review Inbox/i }).click();
    await expect(page.getByRole("heading", { name: "Review Inbox" })).toBeVisible();
    await expect(page.getByRole("tab", { name: "Board" })).toHaveCount(0);

    await page.getByRole("button", { name: "Bundles" }).click();
    await expect(page.getByRole("heading", { name: "Execution Bundles" })).toBeVisible();
    await expect(page.getByText(/coordinated agent milestone/i)).toBeVisible();
    await expect(page.getByRole("tab", { name: "Board" })).toHaveCount(0);

    await page.getByRole("button", { name: "Event Frontier" }).click();
    await expect(page.getByRole("heading", { name: "Event Frontier" })).toBeVisible();
    await expect(page.getByRole("tab", { name: "Board" })).toHaveCount(0);

    await page.getByRole("button", { name: "Workspace" }).click();
    await expect(page.getByRole("tab", { name: "Board" })).toBeVisible();

    // J03: Inline Task Word Processor (T004 ready edit -> v2 persists across reload; T001 read-only lock)
    await page.getByRole("button", { name: /T001/i }).first().click();
    await expect(page.getByText(/Locked read-only:/i)).toBeVisible();

    await page.getByRole("button", { name: /T004/i }).first().click();
    await expect(page.locator("#task-title-input")).toBeEnabled();
    await page.locator("#task-title-input").fill("Document public math API (updated)");
    await page.locator("#task-note-input").fill("E2E inline revision");
    await page.getByRole("button", { name: "Save New Version (v2)" }).click();
    await expect(page.locator(".right-preview-header").getByText("v2")).toBeVisible();

    await page.reload({ waitUntil: "domcontentloaded" });
    await expect(page.getByText("Document public math API (updated)")).toBeVisible();

    // J04: Mutating Review Transition (T001 needs_review -> Review & Evidence -> Request changes + confirm)
    await page.getByRole("button", { name: /T001/i }).first().click();
    await page.getByRole("tab", { name: "Review & Evidence" }).click();
    await expect(
      page.getByRole("region", { name: "Verification Proofs" }).getByText("src/math_ops.py", { exact: true }),
    ).toBeVisible();
    await expect(
      page.getByRole("region", { name: "Unified Git Diff" }).getByText("tests/test_math.py", { exact: true }),
    ).toBeVisible();

    await page.getByRole("button", { name: "Request changes" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();
    await dialog
      .getByLabel("Reason (required)")
      .fill("Add multiplication edge case for negative inputs");
    await dialog.getByRole("button", { name: "Confirm", exact: true }).click();
    await expect(dialog).toBeHidden();
    await expect(page.locator(".right-preview-header")).toContainText("drafted");

    // J05 & J06: Board 220px layout, zero card overflow, Expand/Collapse Board + Escape, & Board Move transition
    await page.getByRole("tab", { name: "Board" }).click();
    const expandBtn = page.getByTestId("board-expand-toggle");
    await expect(expandBtn).toHaveText("Expand Board");

    const boardCheck = await page.evaluate(() => {
      const cols = Array.from(document.querySelectorAll(".kanban-column")).map((c) => ({
        width: Math.round(c.getBoundingClientRect().width),
      }));
      const cards = Array.from(document.querySelectorAll(".kanban-card")).map((card) => ({
        scrollWidth: card.scrollWidth,
        clientWidth: card.clientWidth,
      }));
      return { cols, cards };
    });
    for (const col of boardCheck.cols) {
      expect(col.width).toBeGreaterThanOrEqual(216);
      expect(col.width).toBeLessThanOrEqual(224);
    }
    for (const card of boardCheck.cards) {
      expect(card.scrollWidth).toBeLessThanOrEqual(card.clientWidth + 2);
    }

    const leftBefore = (await page.locator('[aria-label="Workbench left pane"]').boundingBox())!.width;
    await expandBtn.click();
    await expect(expandBtn).toHaveText("Collapse Board");
    await expect(page.locator('[aria-label="Workbench right pane"]')).toHaveCount(0);
    const leftAfter = (await page.locator('[aria-label="Workbench left pane"]').boundingBox())!.width;
    expect(leftAfter).toBeGreaterThan(leftBefore + 200);

    // Escape collapses board back cleanly
    await page.keyboard.press("Escape");
    await expect(expandBtn).toHaveText("Expand Board");
    await expect(page.locator('[aria-label="Workbench right pane"]')).toBeVisible();

    // Mutate T003 from Ready -> Backlog via Board Move select (no optimistic move before Confirm)
    const readyCol = page.getByLabel("Ready column");
    const backlogCol = page.getByLabel("Backlog column");
    await expect(readyCol.getByTestId("kanban-card-T003")).toBeVisible();
    await page.getByLabel("Move T003").selectOption("backlog");
    await expect(page.getByRole("dialog")).toBeVisible();
    await expect(readyCol.getByTestId("kanban-card-T003")).toBeVisible();
    await page.getByRole("dialog").getByRole("button", { name: "Confirm", exact: true }).click();
    await expect(page.getByRole("dialog")).toBeHidden();
    await expect(backlogCol.getByTestId("kanban-card-T003")).toBeVisible();

    // J07: Dependencies DAG multi-layer rendering & node selection
    await page.getByRole("tab", { name: "Dependencies" }).click();
    await expect(page.locator(".dag-node", { hasText: "T003" }).first()).toBeVisible();
    await page.locator(".dag-node", { hasText: "T001" }).first().click();
    await expect(page.locator(".right-preview-header")).toContainText("default:T001");

    // J08: PRD Word Processor & Decision Resolution on mobile-companion PRD
    await page.getByRole("tab", { name: "List" }).click();
    await page.locator("#prd-selector").selectOption("mobile-companion");
    await page.getByRole("button", { name: "Edit PRD" }).click();
    await expect(page.getByLabel("PRD markdown document")).toBeVisible();
    await page.getByLabel("Resolution for OQ001").fill("Persist history under ~/.anvil/history");
    await page
      .locator(".cockpit-card", { hasText: "OQ001" })
      .getByRole("button", { name: "Resolve", exact: true })
      .click();
    await expect(page.getByRole("dialog")).toBeVisible();
    await page.getByRole("dialog").getByRole("button", { name: "Confirm", exact: true }).click();
    await expect(page.getByRole("dialog")).toBeHidden();
    await expect(page.getByLabel("Resolution for OQ001")).toHaveCount(0);

    // Switch back to default PRD
    await page.locator("#prd-selector").selectOption("default");

    // J09: Command Palette & Theme persistence across reload
    await page.getByRole("button", { name: "Open command palette" }).click();
    await expect(page.getByRole("dialog")).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.getByRole("dialog")).toHaveCount(0);

    const initialTheme = await page.locator(".workbench-shell").getAttribute("data-theme");
    const nextTheme = initialTheme === "forge_dark" ? "drafting_table" : "forge_dark";
    await page.getByRole("button", { name: /Switch theme/i }).click();
    await expect(page.locator(".workbench-shell")).toHaveAttribute("data-theme", nextTheme);
    await page.reload({ waitUntil: "domcontentloaded" });
    await expect(page.locator(".workbench-shell")).toHaveAttribute("data-theme", nextTheme);
    await expect(page.locator('[data-status="connected"]')).toBeVisible();
    await expect(page.getByText("Document public math API (updated)")).toBeVisible();

    // J10: Live Multi-Client SSE Sync — second page sees mutation made on first page without reload
    const page2 = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    try {
      await page2.goto("/", { waitUntil: "domcontentloaded" });
      await expect(page2.locator('[data-status="connected"]')).toBeVisible();
      await expect(page2.getByText("Document public math API (updated)")).toBeVisible();

      await page.getByRole("button", { name: /T004/i }).first().click();
      await page.locator("#task-title-input").fill("Document public math API (synced SSE)");
      await page.getByRole("button", { name: "Save New Version (v3)" }).click();

      await expect(page2.getByText("Document public math API (synced SSE)")).toBeVisible();
    } finally {
      await page2.close();
    }

    // J11: Swarm Overseer Loop — Score Tasks, Promote Ready, Claims & Renew & Merge-Check, Create PRD, Plan, Bundle Create/Claim/Checkpoint
    await page.getByRole("button", { name: "Score", exact: true }).click();
    const scoreModal = page.getByRole("dialog", { name: "Score Tasks" });
    await expect(scoreModal).toBeVisible();
    await scoreModal.getByRole("button", { name: "Preview Score" }).click();
    const scoreConfirm = page.getByRole("dialog");
    await expect(scoreConfirm).toBeVisible();
    await scoreConfirm.getByRole("button", { name: "Confirm", exact: true }).click();
    await expect(scoreConfirm).toBeHidden();
    await expect(page.getByTestId("score-job-banner")).toContainText("Score: succeeded");

    await page.getByRole("button", { name: "Promote Ready", exact: true }).click();
    const promoteConfirm = page.getByRole("dialog");
    await expect(promoteConfirm).toBeVisible();
    await promoteConfirm.getByRole("button", { name: "Confirm", exact: true }).click();
    await expect(promoteConfirm).toBeHidden();
    await expect(page.locator(".notice-banner")).toContainText(/Promoted [1-9]\d* task\(s\) to ready/);

    // Claims & Conflicts lens -> Renew lease & Check Merge on T002
    await page.getByRole("button", { name: "Claims & Conflicts" }).click();
    const claimsRegion = page.getByRole("region", { name: "Active Claims and Conflicts" });
    await expect(claimsRegion).toBeVisible();
    await expect(claimsRegion.getByText("default:T002")).toBeVisible();
    await claimsRegion.getByRole("button", { name: "Renew claim lease" }).click();
    const renewConfirm = page.getByRole("dialog");
    await expect(renewConfirm).toBeVisible();
    await renewConfirm.getByRole("button", { name: "Confirm", exact: true }).click();
    await expect(renewConfirm).toBeHidden();
    await expect(claimsRegion.getByText("1x renewed")).toBeVisible();

    await claimsRegion.getByRole("button", { name: "Check Merge" }).click();
    await expect(claimsRegion.getByTestId("merge-check-panel")).toContainText(
      /MERGE READY|CONFLICTS|NOT READY/,
    );

    // Return to Workspace -> Create named PRD -> Plan default PRD
    await page.getByRole("button", { name: "Workspace" }).click();
    await page.getByRole("button", { name: "Create PRD" }).click();
    const createPrdDialog = page.getByRole("dialog", { name: "Create New PRD" });
    await expect(createPrdDialog).toBeVisible();
    await createPrdDialog.getByLabel("PRD ID").fill("e2e-campaign");
    await createPrdDialog.getByLabel("Title").fill("E2E Campaign");
    await createPrdDialog.getByRole("button", { name: "Preview Create PRD" }).click();
    const createPrdConfirm = page.getByRole("dialog");
    await expect(createPrdConfirm).toBeVisible();
    await createPrdConfirm.getByRole("button", { name: "Confirm", exact: true }).click();
    await expect(createPrdConfirm).toBeHidden();
    await expect(page.locator(".right-preview-header")).toContainText("PRD: e2e-campaign");

    await page.locator("#prd-selector").selectOption("default");
    await page.getByRole("button", { name: "Plan", exact: true }).click();
    const planConfirm = page.getByRole("dialog");
    await expect(planConfirm).toBeVisible();
    await planConfirm.getByRole("button", { name: "Confirm", exact: true }).click();
    await expect(planConfirm).toBeHidden();
    await expect(page.locator(".notice-banner")).toContainText("Planned");

    // Bundles lens -> Create Bundle -> Claim Bundle -> Checkpoint Bundle
    await page.getByRole("button", { name: "Bundles" }).click();
    const bundlesRegion = page.getByRole("region", { name: "Execution Bundles" });
    await expect(bundlesRegion).toBeVisible();
    await bundlesRegion.getByRole("button", { name: "Create Bundle" }).click();
    await bundlesRegion.getByLabel("Bundle ID").fill("B-E2E");
    await bundlesRegion.getByLabel(/Task IDs/i).fill("T004");
    await bundlesRegion.getByRole("button", { name: "Preview Create Bundle" }).click();
    const createBundleConfirm = page.getByRole("dialog");
    await expect(createBundleConfirm).toBeVisible();
    await createBundleConfirm.getByRole("button", { name: "Confirm", exact: true }).click();
    await expect(createBundleConfirm).toBeHidden();
    await expect(bundlesRegion.getByText("B-E2E", { exact: true })).toBeVisible();

    await bundlesRegion.getByRole("button", { name: "Claim Bundle" }).click();
    const claimBundleConfirm = page.getByRole("dialog");
    await expect(claimBundleConfirm).toBeVisible();
    await claimBundleConfirm.getByRole("button", { name: "Confirm", exact: true }).click();
    await expect(claimBundleConfirm).toBeHidden();

    await bundlesRegion.getByRole("button", { name: "Checkpoint B-E2E" }).click();
    await bundlesRegion.getByLabel(/PR URL/i).fill("https://example.test/pull/42");
    await bundlesRegion.getByRole("button", { name: "Preview Checkpoint" }).click();
    const checkpointConfirm = page.getByRole("dialog");
    await expect(checkpointConfirm).toBeVisible();
    await checkpointConfirm.getByRole("button", { name: "Confirm", exact: true }).click();
    await expect(checkpointConfirm).toBeHidden();
    await expect(bundlesRegion.getByText(/Checkpoint:.*https:\/\/example\.test\/pull\/42/i)).toBeVisible();

    expect(consoleErrors).toEqual([]);
    expect(pageErrors).toEqual([]);
    expect(unexpectedApiErrors).toEqual([]);
  });
});
