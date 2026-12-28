import { expect, test, type Page } from "@playwright/test";

const NEXT_STATIC_PREFETCH_MISMATCH_RE =
  /\/(staff|audit)\/__next\.(staff|audit)\.__PAGE__\.txt(?:\?|$)/;

function attachErrorWatchers(page: Page): {
  pageErrors: string[];
  consoleErrors: string[];
} {
  const pageErrors: string[] = [];
  const consoleErrors: string[] = [];

  page.on("pageerror", (error) => {
    pageErrors.push(error.message);
  });
  page.on("console", (message) => {
    if (message.type() !== "error") {
      return;
    }
    const text = message.text();
    const locationUrl = message.location().url;
    // Next.js 16 static export writes __next.<route>/__PAGE__.txt while Link prefetches
    // __next.<route>.__PAGE__.txt; allowlist only that exact static prefetch 404.
    if (
      text.includes("status of 404") &&
      NEXT_STATIC_PREFETCH_MISMATCH_RE.test(locationUrl)
    ) {
      return;
    }
    consoleErrors.push(locationUrl ? `${text} (${locationUrl})` : text);
  });

  return { pageErrors, consoleErrors };
}

async function selectDevRole(page: Page, roleLabel: string): Promise<void> {
  const switcher = page.getByRole("group", {
    name: "Local development role switcher",
  });
  await expect(switcher).toBeVisible();
  const button = switcher.getByRole("button", { name: roleLabel, exact: true });
  await button.click();
  await expect(button).toHaveAttribute("aria-pressed", "true");
}

async function sendChatMessage(page: Page, text: string): Promise<void> {
  const input = page.getByRole("textbox", {
    name: "Message to ResolveDesk assistant",
  });
  await expect(input).toBeVisible();
  await input.fill(text);
  await page.getByRole("button", { name: "Send", exact: true }).click();
}

test.describe.serial("ResolveDesk end-to-end flows", () => {
  let disputeCaseId = "";
  let blockedCaseId = "";

  test("customer confirms an unauthorized charge dispute and receives a DSP reference", async ({
    page,
  }) => {
    const { pageErrors, consoleErrors } = attachErrorWatchers(page);

    await page.goto("/");
    await selectDevRole(page, "Maya Carter (cust_001)");
    const caseIdBadge = page.getByTestId("active-case-id");
    await expect(caseIdBadge).toBeVisible();
    disputeCaseId = (await caseIdBadge.innerText()).trim();
    expect(disputeCaseId.length).toBeGreaterThan(0);

    await sendChatMessage(page, "Please dispute unauthorized charge txn_002");

    const confirmationCard = page.getByRole("region", {
      name: "Action confirmation required",
    });
    await expect(confirmationCard).toBeVisible();
    await expect(confirmationCard).toContainText("txn_002");

    await confirmationCard.getByRole("button", { name: "Confirm action" }).click();

    await expect(confirmationCard).toBeHidden();
    const executedBanner = page.getByRole("status").filter({
      hasText: "Action completed",
    });
    await expect(executedBanner).toBeVisible();
    await expect(executedBanner).toContainText(/DSP-[A-Z0-9]+/);

    expect(pageErrors).toEqual([]);
    expect(consoleErrors).toEqual([]);
  });

  test("policy blocks over-limit fee refund and customer refusal prevents execution", async ({
    page,
  }) => {
    const { pageErrors, consoleErrors } = attachErrorWatchers(page);

    await page.goto("/");
    await selectDevRole(page, "Maya Carter (cust_001)");
    const caseIdBadge = page.getByTestId("active-case-id");
    await expect(caseIdBadge).toBeVisible();
    blockedCaseId = (await caseIdBadge.innerText()).trim();
    expect(blockedCaseId.length).toBeGreaterThan(0);

    // 2a: Request above the $100 fee refund limit is blocked without a confirmation card.
    await sendChatMessage(page, "Please refund a $250 overdraft fee");

    const blockedAlert = page.getByRole("alert").filter({
      hasText: "Action blocked",
    });
    await expect(blockedAlert).toBeVisible();
    await expect(blockedAlert).toContainText("amount_exceeds_limit");
    await expect(
      page.getByRole("region", { name: "Action confirmation required" }),
    ).toBeHidden();
    await expect(
      page.getByRole("status").filter({ hasText: "Action completed" }),
    ).toBeHidden();

    // 2b: Eligible $35 fee refund asks for confirmation; refusing prevents execution.
    await page.getByRole("button", { name: "New conversation" }).click();
    await expect(blockedAlert).toBeHidden();
    await expect(page.getByTestId("active-case-id")).toBeVisible();

    await sendChatMessage(page, "Please refund a $35 monthly fee");

    const confirmationCard = page.getByRole("region", {
      name: "Action confirmation required",
    });
    await expect(confirmationCard).toBeVisible();
    await expect(confirmationCard).toContainText("$35.00");

    await confirmationCard.getByRole("button", { name: "Refuse" }).click();

    await expect(confirmationCard).toBeHidden();
    await expect(
      page.getByText(/cancelled the issue_fee_refund request/i),
    ).toBeVisible();
    await expect(
      page.getByRole("status").filter({ hasText: "Action completed" }),
    ).toBeHidden();

    expect(pageErrors).toEqual([]);
    expect(consoleErrors).toEqual([]);
  });

  test("customer handover flows through staff approval and manager audit trail", async ({
    page,
  }) => {
    const { pageErrors, consoleErrors } = attachErrorWatchers(page);

    await page.goto("/");
    await selectDevRole(page, "Maya Carter (cust_001)");
    const caseIdBadge = page.getByTestId("active-case-id");
    await expect(caseIdBadge).toBeVisible();
    const handoverCaseId = (await caseIdBadge.innerText()).trim();

    await sendChatMessage(page, "Please connect me to a human specialist");

    const handoverBanner = page.getByRole("status").filter({
      hasText: /human is taking over/i,
    });
    await expect(handoverBanner).toBeVisible();
    const handoverIdText = (await handoverBanner.locator("code").first().innerText()).trim();
    expect(handoverIdText.length).toBeGreaterThan(0);

    // Switch to Support Staff and approve the escalated case.
    await selectDevRole(page, "Support Staff");
    await page
      .getByRole("navigation", { name: "Primary" })
      .getByRole("link", { name: "Staff Console" })
      .click();
    await expect(
      page.getByRole("heading", { name: "Staff Console" }),
    ).toBeVisible();

    const handoverCard = page.locator("article").filter({
      hasText: handoverIdText,
    });
    await expect(handoverCard).toBeVisible();
    await expect(handoverCard).toContainText("customer_requested_handover");
    await expect(handoverCard).toContainText("pol_handover_001");

    const staffNote = "Verified customer request and approved specialist follow-up.";
    await handoverCard.getByLabel(/decision note/i).fill(staffNote);
    await handoverCard.getByRole("button", { name: "Approve" }).click();

    await expect(
      page.getByRole("status").filter({
        hasText: `Handover ${handoverIdText} marked as approved.`,
      }),
    ).toBeVisible();
    await expect(handoverCard).toBeHidden();

    // Confirm decision appears under All handovers and follow the audit link.
    await page.getByRole("button", { name: "All handovers" }).click();
    await expect(handoverCard).toBeVisible();
    await expect(handoverCard).toContainText("Approved");
    await expect(handoverCard).toContainText(staffNote);

    await selectDevRole(page, "Support Manager");
    await handoverCard.getByRole("link", { name: "View case audit" }).click();

    await expect(
      page.getByRole("heading", { name: "Manager Audit" }),
    ).toBeVisible();
    const caseFilterInput = page.getByLabel(/filter by case id/i);
    await expect(caseFilterInput).toHaveValue(handoverCaseId);
    await expect(page.getByText("No audit records found")).toBeVisible();

    // Verify persisted audit records for the executed dispute and blocked fee refund cases.
    await caseFilterInput.fill(disputeCaseId);
    await page.getByRole("button", { name: "Search" }).click();
    const auditTable = page.getByRole("table");
    await expect(auditTable).toBeVisible();
    await expect(auditTable).toContainText("file_dispute");
    await expect(auditTable).toContainText(disputeCaseId);

    await caseFilterInput.fill(blockedCaseId);
    await page.getByRole("button", { name: "Search" }).click();
    await expect(auditTable).toBeVisible();
    await expect(auditTable).toContainText("issue_fee_refund");
    await expect(auditTable).toContainText("amount_exceeds_limit");
    await expect(auditTable).toContainText(blockedCaseId);

    expect(pageErrors).toEqual([]);
    expect(consoleErrors).toEqual([]);
  });
});
