import { expect, test } from "playwright/test";
import type { AutomationRule } from "../src/api/workflows";
import { installFixtures, now } from "./gui-fixtures";

test.use({ locale: "en-GB", reducedMotion: "reduce" });

for (const [route, opener, prompt] of [
  ["/people", "Add Person", "Upload profile picture"],
  ["/settings/users", "Add User", "Upload profile picture"],
  ["/vehicles", "Add Vehicle", "Upload vehicle photo"]
] as const) {
  test(`${opener} lets a keyboard user choose, remove and reuse a photo in the draft`, async ({ page, browserName }) => {
    const unexpected = await installFixtures(page);
    await page.setViewportSize({ width: 382, height: 580 });
    await page.goto(route);
    await page.getByRole("button", { name: opener }).click();
    const editor = page.getByRole("dialog");
    const choose = editor.getByRole("button", { name: prompt });
    const preview = editor.locator(".photo-upload img");
    const remove = editor.getByRole("button", { name: "Remove", exact: true });
    // Safari uses Option-Tab for full keyboard navigation when Tab only visits form inputs.
    const nextControl = browserName === "webkit" ? "Alt+Tab" : "Tab";
    await editor.getByRole("button", { name: "Close", exact: true }).press(nextControl);
    await expect(choose).toBeFocused();
    const file = {
      name: "fixture.png", mimeType: "image/png",
      buffer: await page.screenshot({ clip: { x: 0, y: 0, width: 4, height: 4 }, scale: "css" })
    };
    for (const width of [382, 280]) {
      await page.setViewportSize({ width, height: 580 });
      const [chooser] = await Promise.all([page.waitForEvent("filechooser"), page.keyboard.press("Enter")]);
      await chooser.setFiles(file);
      await expect(preview).toBeVisible();
      await expect.poll(() => preview.evaluate(node => (node as HTMLImageElement).naturalWidth)).toBe(4);
      await expect(editor.getByRole("button", { name: "Change photo" })).toBeVisible();
      const row = editor.locator(".photo-upload");
      expect(await row.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
      await remove.press("Space");
      await expect(choose).toBeFocused();
      await expect(preview).toHaveCount(0);
    }
    expect(unexpected).toEqual([]);
  });
}

test("Escape leaves the account menu before it leaves the navigation drawer", async ({ page }) => {
  const unexpected = await installFixtures(page);
  await page.setViewportSize({ width: 382, height: 580 });
  await page.goto("/");
  const toggle = page.getByRole("button", { name: "Expand navigation sidebar" });
  await toggle.click();
  const drawer = page.getByRole("dialog", { name: "Site navigation" });
  const account = drawer.getByRole("button", { name: /Account menu for/ });
  await account.press("Enter");
  const logout = drawer.getByRole("menuitem", { name: "Logout" });
  await expect(logout).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(account).toBeFocused();
  await expect(logout).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(toggle).toBeFocused();
  expect(unexpected).toEqual([]);
});

test("the workflow menu follows keyboard focus and dismisses back to its trigger", async ({ page }) => {
  const unexpected = await installFixtures(page);
  const rule: AutomationRule = {
    id: "reminder", name: "Morning reminder", description: "", is_active: true,
    triggers: [], trigger_keys: [], conditions: [], actions: [], run_count: 0
  };
  await page.route("**/api/v1/automations/rules", route => route.fulfill({ json: [rule] }));
  await page.goto("/settings/automations");
  const trigger = page.getByRole("button", { name: "Options for Morning reminder" });
  const list = page.locator(".notification-rule-table-wrap");
  for (const width of [981, 1024, 1180, 1280]) {
    await page.setViewportSize({ width, height: 768 });
    await expect(trigger).toBeInViewport({ ratio: 1 });
    expect(await list.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
  }
  await trigger.press("Enter");
  const menu = page.getByRole("menu");
  const edit = menu.getByRole("menuitem", { name: "Edit" });
  const remove = menu.getByRole("menuitem", { name: "Delete" });
  await expect(edit).toBeFocused();
  await page.keyboard.press("ArrowUp");
  await expect(remove).toBeFocused();
  await page.setViewportSize({ width: 594, height: 368 });
  await expect(menu).toBeInViewport({ ratio: 0.98 });
  await page.keyboard.press("ArrowDown");
  await expect(edit).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
  await expect(menu).toHaveCount(0);
  await trigger.press("Enter");
  await expect(edit).toBeFocused();
  await page.keyboard.press("Shift+Tab");
  await expect(menu).toHaveCount(0);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(unexpected).toEqual([]);
});

test("schedule shortcuts copy and paste slots in the draft and keep the editor open", async ({ page }) => {
  const unexpected = await installFixtures(page);
  await page.setViewportSize({ width: 669, height: 867 });
  await page.goto("/schedules");
  await page.getByRole("button", { name: "New Schedule" }).click();
  const editor = page.getByRole("dialog", { name: "Schedule" });
  const monday = editor.locator('.schedule-cell[data-day="0"][data-slot="1"]');
  const tuesday = editor.locator('.schedule-cell[data-day="1"][data-slot="1"]');
  await monday.press("Space");
  await expect(monday).toHaveAccessibleName(/allowed/);
  await monday.press("Shift+F10");
  const menu = editor.getByRole("menu");
  const copy = menu.getByRole("menuitem", { name: "Copy" });
  await expect(copy).toBeFocused();
  await page.keyboard.press("End");
  await expect(menu.getByRole("menuitem", { name: "Clear All" })).toBeFocused();
  await page.keyboard.press("Home");
  await expect(copy).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(monday).toBeFocused();
  await page.keyboard.press("ArrowRight");
  await expect(tuesday).toBeFocused();
  await page.keyboard.press("Shift+F10");
  await expect(menu.getByRole("menuitem", { name: "Paste" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(tuesday).toBeFocused();
  await expect(editor.locator(".schedule-cell.selected")).toHaveCount(2);
  await page.keyboard.press("Shift+F10");
  await expect(copy).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(tuesday).toBeFocused();
  await expect(menu).toHaveCount(0);
  expect(unexpected).toEqual([]);
});

test.describe("calendar controls", () => {
  test.use({ hasTouch: true, isMobile: true, timezoneId: "America/Los_Angeles" });

  test("visitor dates follow the local day and keep the selected time across daylight saving", async ({ page }) => {
    const unexpected = await installFixtures(page);
    await page.clock.setFixedTime(new Date("2026-10-31T06:15:00Z"));
    await page.setViewportSize({ width: 382, height: 580 });
    await page.goto("/passes");
    await page.getByRole("button", { name: "Visitor Pass", exact: true }).click();
    const picker = page.locator(".visitor-date-picker");
    const cursor = picker.locator('.month-picker-days button[tabindex="0"]');
    await expect(cursor).toHaveAccessibleName("30 October 2026");
    await cursor.press("ArrowRight");
    await page.keyboard.press("ArrowRight");
    await expect(cursor).toBeFocused();
    await expect(cursor).toHaveAccessibleName("1 November 2026");
    await expect(cursor).toHaveAttribute("aria-pressed", "false");
    await page.keyboard.press("Space");
    await expect(cursor).toHaveAttribute("aria-pressed", "true");
    await page.keyboard.press("Tab");
    const time = picker.getByLabel("Expected time");
    await expect(time).toBeFocused();
    await expect(time).toHaveValue("23:15");
    expect(unexpected).toEqual([]);
  });

  test("calendar arrows move focus across months without silently changing the report period", async ({ page }) => {
    const unexpected = await installFixtures(page);
    await page.clock.setFixedTime(new Date(now));
    await page.setViewportSize({ width: 594, height: 368 });
    await page.goto("/reports");
    const from = page.getByRole("button", { name: "From", exact: true });
    await expect(from).toBeEnabled();
    await from.press("Enter");
    const picker = page.getByRole("dialog", { name: "From date and time" });
    const cursor = picker.locator('.month-picker-days button[tabindex="0"]');
    await expect(cursor).toBeFocused();
    await expect(cursor).toHaveAttribute("aria-pressed", "true");
    const original = await from.innerText();
    for (let week = 0; week < 3; week++) await cursor.press("ArrowUp");
    await expect(cursor).toBeFocused();
    await expect(cursor).toHaveAccessibleName(/August 2026/);
    await expect(from).toHaveText(original);
    await cursor.press("Enter");
    await expect(cursor).toHaveAttribute("aria-pressed", "true");
    await expect(from).not.toHaveText(original);
    await cursor.press("Tab");
    const hour = picker.getByLabel("Hour", { exact: true });
    await expect(hour).toBeFocused();
    await hour.fill("08");
    await hour.press("Tab");
    const minute = picker.getByLabel("Min", { exact: true });
    await expect(minute).toBeFocused();
    await minute.fill("45");
    await minute.press("Escape");
    await expect(from).toBeFocused();
    await expect(from).toContainText("08:45");
    expect(unexpected).toEqual([]);
  });
});
