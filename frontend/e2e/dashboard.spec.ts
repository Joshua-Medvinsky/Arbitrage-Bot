import { expect, test } from "@playwright/test";

const need = (name: string): string => {
  const v = process.env[name];
  if (!v) throw new Error(`${name} must be set (run via tests/e2e/test_dashboard.py)`);
  return v;
};

test("built dashboard shows the execution and the realised PnL", async ({ page }) => {
  const tx = need("EXPECT_TX");
  const pnl = need("EXPECT_PNL");
  const realized = need("EXPECT_REALIZED");
  const route = need("EXPECT_ROUTE");

  await page.goto("/");
  await expect(page.getByTestId("link")).toContainText("live");

  const row = page.getByTestId(`execution-${tx}`);
  await expect(row).toBeVisible();
  await expect(row).toContainText("success");
  // the route is shown one leg per line, with arrows
  for (const leg of route.split(" | ")) await expect(row).toContainText(leg.replaceAll("->", "\u00a0→\u00a0"));
  await expect(row.getByTestId("realized")).toHaveText(realized);
  await expect(row).toContainText(pnl);

  await expect(page.getByTestId("pnl-total")).toHaveText(pnl);
  await expect(page.getByTestId("pnl-end-label")).toHaveText(pnl);
  await expect(page.getByTestId("count-executed")).toHaveText(need("EXPECT_EXECUTED"));
});
