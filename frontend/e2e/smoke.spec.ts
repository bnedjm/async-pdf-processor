import path from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test } from "@playwright/test";

// M8 exit criterion: upload → completed, through the real edge, API and worker.
const samples = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../samples");
const apiKey = process.env.E2E_API_KEY ?? "app_local";

test("upload a PDF and read the result", async ({ page }) => {
  const problems: string[] = [];
  // CSP violations and script errors surface here: the strict CSP must not break the app.
  page.on("console", (message) => {
    if (message.type() === "error") problems.push(message.text());
  });
  page.on("pageerror", (error) => problems.push(String(error)));

  await page.goto("/");
  await page.getByLabel("API key").fill(apiKey);
  await page.getByRole("button", { name: "Continue" }).click();
  await expect(page.getByRole("heading", { name: "Process PDFs" })).toBeVisible();

  await page.getByTestId("file-input").setInputFiles(path.join(samples, "latex-4-pages.pdf"));
  await expect(page.getByText("latex-4-pages.pdf")).toBeVisible();
  await page.getByRole("button", { name: "Upload", exact: true }).click();

  // The batch view follows the document live until it's done.
  await expect(page).toHaveURL(/#\/batches\/[0-9a-f-]{36}$/);
  await expect(page.getByRole("heading", { name: "latex-4-pages.pdf" })).toBeVisible();
  await expect(page.locator(".reader-meta")).toContainText("Done");
  await expect(page.getByRole("region", { name: "Summary" })).toBeVisible();

  // Pages: the strip has one mark per page, and the text is shown.
  await expect(page.getByRole("navigation", { name: "Pages" }).getByRole("button")).toHaveCount(4);
  await expect(page.locator(".sheet")).toContainText("text without a meaning");
  await page.getByRole("button", { name: "Page 3", exact: true }).click();
  await expect(page.locator(".sheet-number")).toHaveText("Page 3");

  // History lists the upload; reloading keeps the key (session) and the batch (URL).
  await expect(page.getByRole("navigation", { name: "Your uploads" })).toContainText("1 file");
  await page.reload();
  await expect(page.getByRole("heading", { name: "latex-4-pages.pdf" })).toBeVisible();

  expect(problems).toEqual([]);
});

test("the edge serves the app with a strict CSP", async ({ request }) => {
  const response = await request.get("/");
  expect(response.status()).toBe(200);
  const csp = response.headers()["content-security-policy"] ?? "";
  expect(csp).toContain("script-src 'self'");
  expect(csp).toContain("style-src 'self'");
  expect(csp).not.toContain("unsafe-inline");
  expect(response.headers()["x-frame-options"]).toBe("DENY");
  expect(response.headers()["cache-control"]).toBe("no-cache");
});
