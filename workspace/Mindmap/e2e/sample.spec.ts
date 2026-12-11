import { expect, test } from "@playwright/test";

test("sample page loads", async ({ page }) => {
  await page.goto("/");
  await expect(page).toHaveTitle("Mindmap");
});
