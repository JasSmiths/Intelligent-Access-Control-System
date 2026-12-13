import { expect, test, type Locator, type Page } from "playwright/test";
import type { LprZoneShadowObservation } from "../src/views/ZonesSettingsView";
import { account, installFixtures, now, pass, person } from "./gui-fixtures";

// CSS viewports for both Safari bar positions on each Duo display and in Split View.
const duo = [
  [382, 580], [382, 618], [594, 368], [594, 406],
  [669, 867], [669, 902], [951, 585], [951, 620], [385, 571], [385, 609]
] as const;
const touch = [...duo, [320, 568], [375, 667], [393, 852], [430, 932], [744, 1133], [768, 1024], [1024, 768], [1180, 820]] as const;

async function resize(page: Page, [width, height]: readonly [number, number]) {
  await page.setViewportSize({ width, height });
  await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  const overflow = await page.locator("main").evaluate(main => main.scrollWidth - main.clientWidth);
  expect(overflow, `${width}×${height} content overflow`).toBeLessThanOrEqual(1);
}

async function expectSpace(pair: Locator, minimum: number) {
  const distance = await pair.evaluateAll(nodes => {
    if (nodes.length !== 2) throw new Error(`Expected two visible controls, found ${nodes.length}`);
    const [a, b] = nodes.map(node => node.getBoundingClientRect());
    return Math.max(b.left - a.right, a.left - b.right, b.top - a.bottom, a.top - b.bottom);
  });
  expect(distance, `Gap in ${pair}`).toBeGreaterThanOrEqual(minimum - 0.5);
}

async function expectFieldSizes(fields: Locator, height: number) {
  const sizes = await fields.evaluateAll(nodes => nodes.map(node => {
    const box = node.getBoundingClientRect();
    const control = node.querySelector("input") ?? node;
    return { height: box.height, font: parseFloat(getComputedStyle(control).fontSize) };
  }));
  expect(sizes.length).toBeGreaterThan(1);
  for (const size of sizes) {
    expect(size.height).toBeCloseTo(height, 0);
    if (height === 44) expect(size.font).toBeGreaterThanOrEqual(16);
  }
}

async function expectMatchingWidths(fields: Locator) {
  const widths = await fields.evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().width));
  expect(widths.length).toBeGreaterThan(1);
  expect(Math.max(...widths) - Math.min(...widths), `Widths of ${fields}`).toBeLessThanOrEqual(1);
}

async function installVisualViewport(page: Page, phone: { width: number; height: number }) {
  await page.setViewportSize(phone);
  // An init script runs before the mobile viewport meta tag takes effect.
  await page.addInitScript(size => {
    const viewport = Object.assign(new EventTarget(), { ...size, offsetTop: 0, offsetLeft: 0, scale: 1 });
    Object.defineProperty(window, "visualViewport", { value: viewport, configurable: true });
  }, phone);
}

test.describe("touch layout", () => {
  test.use({ hasTouch: true, isMobile: true, locale: "en-GB", reducedMotion: "reduce" });

  test("zones fit beside the sidebar at tablet widths", async ({ page }) => {
    const unexpected = await installFixtures(page);
    const observation: LprZoneShadowObservation = {
      id: "zone-observation", access_event_id: null, registration_number: "SYN0001",
      detected_registration_number: null, source: "synthetic", protect_event_id: null,
      camera_id: null, camera_name: null, camera_identifier: null, observed_at: now,
      time_of_day: "day", time_of_day_source: "synthetic", zone_id: "driveway",
      zone_name: "Main driveway", zone_status: "enter", zone_level: 95,
      actual_decision: "granted", actual_direction: "entry", actual_outcome: null,
      shadow_decision: "allow", shadow_reason: "Matched local zone",
      would_suppress: false, details: {}, created_at: now
    };
    await page.route("**/api/v1/diagnostics/lpr-zone-shadow?*", route =>
      route.fulfill({ json: { observations: [observation] } }));
    await page.goto("/settings/zones");
    const panel = page.locator(".zone-shadow-table-card");
    await expect(panel.getByText("SYN0001")).toBeVisible();
    for (const width of [280, 382, 594, 981, 1024, 1133, 1180, 1280]) {
      await resize(page, [width, 768]);
      expect(await panel.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
      const mode = page.getByRole("group", { name: "LPR zone filter mode" });
      expect((await mode.getByRole("button", { name: "Shadow" }).boundingBox())!.height).toBeGreaterThanOrEqual(44);
      const day = panel.locator(".badge").first();
      expect((await day.boundingBox())!.height).toBeLessThanOrEqual(32);
    }
    expect(unexpected).toEqual([]);
  });

  test("top bar keeps its controls in one row without clipping search", async ({ page }) => {
    const unexpected = await installFixtures(page);
    await page.goto("/activity");
    const bar = page.locator(".topbar");
    const buttons = bar.locator("button:visible");
    await expect(buttons).toHaveCount(5);
    for (const size of [...touch, [280, 480], [360, 740], [361, 740]] as const) {
      await resize(page, size);
      const boxes = await buttons.evaluateAll(items => items.map(button => {
        const { top, width, height } = button.getBoundingClientRect();
        return { top, width, height };
      }));
      for (const box of boxes) {
        expect(box.top).toBeCloseTo(boxes[0].top, 0);
        expect(box.height).toBe(44);
        expect(box.width).toBeGreaterThanOrEqual(44);
      }
      const text = bar.locator(".global-search-trigger > span");
      expect(await text.evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
    }
    await page.setViewportSize({ width: 280, height: 480 });
    await page.addStyleTag({ content: ":root{--safe-left:34px;--safe-right:18px;}" });
    await expect(bar.getByRole("button", { name: "Search anything" })).toHaveCSS("width", "44px");
    await bar.getByRole("button", { name: "Search anything" }).click();
    await expect(page.getByRole("combobox", { name: "Search anything" })).toBeFocused();
    expect(unexpected).toEqual([]);
  });

  test("the sign-in form and its error fit short phone windows without scrolling", async ({ page }) => {
    const unexpected = await installFixtures(page);
    await page.route("**/api/v1/auth/status**", route => route.fulfill({
      json: { authenticated: false, setup_required: false, user: null }
    }));
    await page.route("**/api/v1/auth/login", route => route.fulfill({
      status: 401, json: { detail: "Invalid credentials" }
    }));
    await page.goto("/");
    const submit = page.getByRole("button", { name: "Sign in" });
    await expect(submit).toBeEnabled();
    const sizes = [[594, 368], [594, 406], [568, 320], [667, 375], [844, 390], [932, 430]] as const;
    for (const size of sizes) {
      await resize(page, size);
      await expect(submit).toBeInViewport({ ratio: 1 });
    }
    await page.getByLabel("Username").fill("example");
    await page.getByLabel("Password").fill("fixture");
    await submit.click();
    const error = page.getByRole("alert");
    await expect(error).toBeVisible();
    for (const size of sizes) {
      await resize(page, size);
      await expect(error).toBeInViewport({ ratio: 1 });
      await expect(submit).toBeInViewport({ ratio: 1 });
      expect(await page.evaluate(() => document.documentElement.scrollHeight - innerHeight)).toBeLessThanOrEqual(1);
    }
    expect(unexpected).toEqual([]);
  });

  test("first-run setup starts blank and shares one width for account fields", async ({ page }) => {
    const unexpected = await installFixtures(page);
    await page.route("**/api/v1/auth/status**", route => route.fulfill({
      json: { authenticated: false, setup_required: true, user: null }
    }));
    await page.goto("/");
    await expect(page.getByRole("heading", { name: "First-run setup" })).toBeVisible();
    await expect(page.getByLabel("First name")).toHaveValue("");
    await expect(page.getByLabel("Last name")).toHaveValue("");
    for (const size of [[382, 580], [594, 368], [669, 867], [951, 585]] as const) {
      await resize(page, size);
      const fields = page.locator(".setup-card > .field > .field-control");
      await expectFieldSizes(fields, 44);
      await expect(fields).toHaveCount(3);
      await expectMatchingWidths(fields);
    }
    expect(unexpected).toEqual([]);
  });

  test("keeps icon gutters, select values and filter labels clear of adjacent text", async ({ page }) => {
    const unexpected = await installFixtures(page);
    await page.goto("/integrations");
    const tiles = page.locator(".integration-tile-main");
    await expect(tiles.first()).toBeEnabled();
    for (const size of touch) {
      await resize(page, size);
      const gaps = await tiles.evaluateAll(buttons => buttons.map(button => {
        const icon = button.querySelector(".integration-icon")!.getBoundingClientRect();
        return button.querySelector("strong")!.getBoundingClientRect().left - icon.right;
      }));
      expect(Math.min(...gaps)).toBeGreaterThanOrEqual(8);
    }
    await page.goto("/logs");
    await page.locator("#investigation-range").selectOption("custom");
    for (const size of touch) {
      await resize(page, size);
      const filters = page.locator(".investigation-filter-primary");
      await expectFieldSizes(filters.locator("select, .investigation-search-field"), 44);
      await expectSpace(filters.locator("label:has(#investigation-range) > :is(span,select)"), 4);
      await expectSpace(page.locator(".investigation-custom-range input"), 12);
    }
    expect(unexpected).toEqual([]);
  });

  test("keeps native menus level with text fields and separates both pass times", async ({ page }) => {
    const unexpected = await installFixtures(page);
    await page.goto("/people");
    await page.getByRole("button", { name: "Add Person" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();
    for (const size of touch) {
      await resize(page, size);
      await expectFieldSizes(dialog.locator(".field-control:visible, .field select:visible"), 44);
      await expectMatchingWidths(dialog.locator(".person-ha-section select"));
      const feedback = dialog.locator(".person-ha-actions > span");
      expect(await feedback.evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
    }
    await page.goto("/passes");
    await page.getByRole("button", { name: "Visitor Pass", exact: true }).click();
    await dialog.getByRole("button", { name: "Duration", exact: true }).click();
    const times = dialog.locator('input[type="datetime-local"]');
    for (const size of touch) {
      await resize(page, size);
      await expectSpace(times, 12);
      await expectFieldSizes(times, 44);
      const [start, end] = await times.evaluateAll(nodes => nodes.map(node => {
        const { top, width } = node.getBoundingClientRect();
        return { top, width };
      }));
      expect(start.width).toBeCloseTo(end.width, 0);
      if (size[0] >= 594) expect(start.top).toBeCloseTo(end.top, 0);
      else expect(end.top).toBeGreaterThan(start.top);
      await times.last().scrollIntoViewIfNeeded();
      await expect(times.last()).toBeInViewport({ ratio: 0.95 });
    }
    expect(unexpected).toEqual([]);
  });

  test("the weekly grid stays below the fields and scrolls without covering Save", async ({ page }) => {
    const unexpected = await installFixtures(page);
    await page.goto("/schedules");
    await page.getByRole("button", { name: "New Schedule" }).click();
    const editor = page.getByRole("dialog", { name: "Schedule" });
    const save = editor.getByRole("button", { name: "Create Schedule" });
    const name = editor.getByLabel("Schedule name");
    await expect(editor.getByText("No assignments")).toHaveCount(0);
    await name.fill("Morning deliveries");
    for (const size of touch) {
      await resize(page, size);
      await expectSpace(editor.locator(".schedule-details-panel, .weekly-schedule-panel"), 12);
      await expect(name).toHaveValue("Morning deliveries");
      const calendar = editor.locator(".schedule-calendar");
      if (size[0] >= 594) {
        const spill = await calendar.evaluate(element => element.scrollWidth - element.clientWidth);
        expect(spill, "All seven days should fit in landscape").toBeLessThanOrEqual(1);
      }
      await expect(save).toBeInViewport({ ratio: 1 });
      const last = editor.locator(".schedule-cell").last();
      await last.scrollIntoViewIfNeeded();
      await expect(last).toBeInViewport({ ratio: 0.95 });
      await expect(save).toBeInViewport({ ratio: 1 });
    }
    expect(unexpected).toEqual([]);
  });

  test("swiping never edits slots, while tap, drawing and keyboard input each act once", async ({ page }) => {
    const unexpected = await installFixtures(page);
    await page.setViewportSize({ width: 382, height: 580 });
    await page.goto("/schedules");
    await page.getByRole("button", { name: "New Schedule" }).click();
    const editor = page.getByRole("dialog", { name: "Schedule" });
    const first = editor.locator('.schedule-cell[data-day="0"][data-slot="0"]');
    const second = editor.locator('.schedule-cell[data-day="0"][data-slot="1"]');
    const selected = editor.locator(".schedule-cell.selected");
    await first.scrollIntoViewIfNeeded();
    await expect(first).toHaveCSS("touch-action", "manipulation");
    await first.dispatchEvent("pointerdown", { pointerType: "touch", pointerId: 2, button: 0 });
    await first.dispatchEvent("pointercancel", { pointerType: "touch", pointerId: 2 });
    await expect(selected).toHaveCount(0);
    await first.tap();
    await expect(selected).toHaveCount(1);
    const draw = editor.getByRole("button", { name: "Draw", exact: true });
    await draw.tap();
    await expect(first).toHaveCSS("touch-action", "none");
    await second.tap();
    await expect(selected).toHaveCount(2);
    await draw.tap();
    await first.focus();
    await first.press("ArrowDown");
    await expect(second).toBeFocused();
    await second.press("Enter");
    await expect(selected).toHaveCount(1);
    await second.press("End");
    const midnight = editor.locator('.schedule-cell[data-day="0"][data-slot="47"]');
    await expect(midnight).toBeFocused();
    await expect(midnight).toBeInViewport({ ratio: 0.95 });
    await expect(editor.locator('.schedule-cell[tabindex="0"]')).toHaveCount(1);
    await midnight.press("Tab");
    await expect(editor.getByRole("button", { name: "Cancel" })).toBeFocused();
    expect(unexpected).toEqual([]);
  });

  for (const kind of ["Automation", "Notification"]) {
    test(`${kind} has a usable editor and footer across display changes`, async ({ page }) => {
      const unexpected = await installFixtures(page);
      await page.goto(`/settings/${kind.toLowerCase()}s`);
      await page.getByRole("button", { name: `Add ${kind}` }).click();
      const editor = page.getByRole("dialog");
      await expect(editor.getByRole("button", { name: /^Delete (automation|workflow)$/ })).toHaveCount(0);
      const name = editor.getByLabel(kind === "Automation" ? "Automation name" : "Workflow name");
      await name.fill("Arrival reminder");
      const trigger = editor.getByRole("button", { name: "Add Trigger" });
      for (const size of duo) {
        await resize(page, size);
        await trigger.scrollIntoViewIfNeeded();
        await expect(trigger).toBeInViewport({ ratio: 0.95 });
        for (const label of ["Save", "Cancel", kind === "Automation" ? "Dry Run" : "Send Test"]) {
          await expect(editor.getByRole("button", { name: label, exact: true })).toBeInViewport({ ratio: 0.95 });
        }
        await expect(name).toHaveValue("Arrival reminder");
      }
      expect(unexpected).toEqual([]);
    });
  }

  test("report period and time fields remain spaced and the calendar stays in view", async ({ page }) => {
    const unexpected = await installFixtures(page);
    await page.clock.setFixedTime(new Date(now));
    await page.goto("/reports");
    const from = page.getByRole("button", { name: "From", exact: true });
    await from.click();
    const picker = page.getByRole("dialog", { name: "From date and time" });
    await expect(picker).toBeVisible();
    const days = picker.locator(".month-picker-days button");
    await expect(days).toHaveCount(42);
    for (const size of [...touch, [568, 320], [280, 480]] as const) {
      await resize(page, size);
      await expect(picker).toBeInViewport({ ratio: 0.99 });
      await expect(picker.locator('button[aria-pressed="true"]')).toBeInViewport({ ratio: 0.99 });
      for (const day of [days.first(), days.last()]) await expect(day).toBeInViewport({ ratio: 0.99 });
      await expectSpace(page.locator(".report-date-time-trigger"), 12);
      await expectSpace(picker.locator("input"), 12);
      await expectFieldSizes(picker.locator("input"), 44);
      await expect(picker.getByRole("button", { name: "Done" })).toBeInViewport({ ratio: 0.99 });
    }
    await page.addStyleTag({ content: ":root{--safe-top:20px;--safe-bottom:24px;}" });
    await resize(page, [594, 368]);
    await expect(days.first()).toBeInViewport({ ratio: 0.99 });
    await expect(days.last()).toBeInViewport({ ratio: 0.99 });
    await picker.getByRole("button", { name: "Done" }).click();
    await expect(from).toBeFocused();
    expect(unexpected).toEqual([]);
  });

  test("both report calendars show all six weeks above an unfolded keyboard", async ({ page }) => {
    const unexpected = await installFixtures(page);
    const screen = { width: 669, height: 867 };
    await installVisualViewport(page, screen);
    await page.goto("/reports");
    for (const name of ["From", "To"]) {
      await page.getByRole("button", { name, exact: true }).click();
      const picker = page.getByRole("dialog", { name: `${name} date and time` });
      await picker.locator("input").first().focus();
      const days = picker.locator(".month-picker-days");
      for (const height of [477, screen.height]) {
        const offsetTop = height === screen.height ? 0 : 40;
        await page.evaluate(view => {
          Object.assign(window.visualViewport!, view);
          window.visualViewport!.dispatchEvent(new Event("resize"));
        }, { height, offsetTop });
        await expect.poll(() => picker.evaluate(el => el.getBoundingClientRect().bottom))
          .toBeLessThanOrEqual(offsetTop + height);
        await expect.poll(() => days.evaluate(el => el.scrollHeight - el.clientHeight)).toBeLessThanOrEqual(1);
        await expectSpace(picker.locator("input"), 12);
      }
      await picker.getByRole("button", { name: "Done" }).click();
    }
    expect(unexpected).toEqual([]);
  });

  test("Activity and visitor-pass controls stay inside asymmetric display insets", async ({ page }) => {
    const unexpected = await installFixtures(page);
    const insets = { content: ":root{--safe-left:34px;--safe-right:18px;--safe-top:20px;--safe-bottom:24px;}" };
    await page.setViewportSize({ width: 382, height: 580 });
    await page.goto("/activity?event=event-1");
    await page.addStyleTag(insets);
    const detail = page.getByRole("dialog", { name: "Ada Resident arrived" });
    await expect(detail).toBeVisible();
    for (const size of [[382, 580], [594, 368], [669, 867]] as const) {
      await resize(page, size);
      const bounds = await detail.locator("h2,button").evaluateAll(nodes => nodes.map(node => {
        const { left, right } = node.getBoundingClientRect();
        return { left, right };
      }));
      expect(bounds.length).toBeGreaterThan(1);
      for (const box of bounds) {
        expect(box.left).toBeGreaterThanOrEqual(34);
        expect(box.right).toBeLessThanOrEqual(size[0] - 18);
      }
    }

    await page.route("**/api/v1/visitor-passes/pass-1", route => route.fulfill({ json: pass }));
    await page.goto("/passes");
    await page.addStyleTag(insets);
    await page.setViewportSize({ width: 280, height: 480 });
    await page.getByRole("button", { name: /^Sam Visitor/ }).click();
    const actions = page.locator(".visitor-pass-detail-actions");
    await expect(actions).toBeVisible();
    expect(await actions.evaluate(element => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
    await actions.getByRole("button", { name: "Edit", exact: true }).click();
    const picker = page.locator(".visitor-date-picker");
    await expect(picker).toBeVisible();
    expect(await picker.evaluate(element => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
    expect(unexpected).toEqual([]);
  });

  test("distinguishes unfiltered dates, selected ranges and a cleared range", async ({ page }) => {
    const unexpected = await installFixtures(page);
    for (const route of ["/activity", "/alerts"]) {
      await page.goto(route);
      const range = page.locator('input[type="date"]');
      const hints = page.locator(".date-input > span");
      await expect(hints).toHaveText(["Any date", "Any date"]);
      await expect(range.first()).toHaveValue("");
      await range.first().fill("2026-09-22");
      await range.last().fill("2026-09-24");
      await expect(hints).toHaveCount(0);
      for (const size of duo) {
        await resize(page, size);
        await expectSpace(range, 12);
        await expectFieldSizes(range, 44);
      }
      await range.first().fill("2026-09-21");
      await expect(range.first()).toHaveValue("2026-09-21");
      await page.getByRole("button", { name: "Clear filters" }).click();
      await expect(range.last()).toHaveValue("");
      await expect(hints).toHaveText(["Any date", "Any date"]);
    }
    expect(unexpected).toEqual([]);
  });

  test("vehicle assignment search matches registration with short and long result lists", async ({ page }) => {
    const unexpected = await installFixtures(page);
    const people = Array.from({ length: 9 }, (_, i) => ({
      ...person, id: `person-${i + 1}`, display_name: `Alexandra ${i + 1} Double-Barrelled-Family-Name`
    }));
    await page.route("**/api/v1/people?*", async route => {
      const query = new URL(route.request().url()).searchParams;
      const items = query.get("q") ? people.slice(0, 1) : people;
      await route.fulfill({ json: { items, total: items.length, next_cursor: null } });
    });
    await page.goto("/vehicles");
    await page.getByRole("button", { name: "Add Vehicle" }).click();
    const editor = page.getByRole("dialog");
    const search = editor.getByRole("textbox", { name: "Search people to assign" });
    const rows = editor.locator(".vehicle-person-row");
    await expect(rows).toHaveCount(people.length);
    await rows.first().getByRole("checkbox").check();
    for (const count of [people.length, 1]) {
      if (count === 1) await search.fill("Alexandra 1");
      await expect(rows).toHaveCount(count);
      for (const size of [[1024, 768], [768, 1024], [382, 580], [280, 480]] as const) {
        await resize(page, size);
        await expectFieldSizes(editor.locator(".vehicle-registration-field .field-control, .assignment-search"), 44);
        await expectSpace(editor.locator(".assignment-controls > *"), 12);
        const buttons = editor.getByRole("group", { name: "Directory pages" }).getByRole("button");
        await expectSpace(buttons, 8);
        const tops = await buttons.evaluateAll(items => items.map(item => item.getBoundingClientRect().top));
        expect(tops[0]).toBeCloseTo(tops[1], 0);
        await expect(rows.first().getByRole("checkbox")).toBeChecked();
        const overflow = await editor.locator(".editor-body").evaluate(el => el.scrollWidth - el.clientWidth);
        expect(overflow).toBeLessThanOrEqual(1);
      }
    }
    expect(unexpected).toEqual([]);
  });

  test("assignment search stays within the editor with both display insets", async ({ page }) => {
    const unexpected = await installFixtures(page);
    await page.setViewportSize({ width: 280, height: 480 });
    for (const [route, add, label] of [
      ["/people", "Add Person", "Search vehicle assignments"],
      ["/vehicles", "Add Vehicle", "Search people to assign"]
    ]) {
      await page.goto(route);
      await page.addStyleTag({ content: ":root{--safe-left:34px;--safe-right:18px;}" });
      await page.getByRole("button", { name: add }).click();
      const editor = page.getByRole("dialog");
      const input = editor.getByRole("textbox", { name: label });
      await input.evaluate(el => el.scrollIntoView({ block: "center" }));
      await input.focus();
      await expect(input).toBeInViewport({ ratio: 0.99 });
      const width = await editor.locator(".editor-body").evaluate(el => el.scrollWidth - el.clientWidth);
      expect(width).toBeLessThanOrEqual(1);
      await expect(editor.getByRole("button", { name: "Previous directory page" })).toBeInViewport({ ratio: 0.99 });
      await editor.getByRole("button", { name: "Cancel" }).click();
    }
    expect(unexpected).toEqual([]);
  });

  test("long account details wrap at the domain and keep each contact readable", async ({ page }) => {
    const unexpected = await installFixtures(page);
    const user = {
      ...account("admin"),
      username: "alexander.operator.long.account@example.invalid",
      email: "alexandria.jones-williams.riverbrook@example.invalid",
      mobile_phone_number: "+440000000000"
    };
    await page.route("**/api/v1/users", route => route.fulfill({ json: [user] }));
    await page.goto("/settings/users");
    const details = page.locator(".account-details li");
    await expect(details).toHaveCount(3);
    await expect(details).toHaveText([`Username ${user.username}`, `Email ${user.email}`, `Mobile phone ${user.mobile_phone_number}`]);
    for (const size of [[320, 568], [382, 580], [669, 867], [768, 1024], [1024, 768]] as const) {
      await resize(page, size);
      const lines = await details.evaluateAll(rows => rows.map(row => {
        const value = row.querySelector("wbr")?.nextSibling ?? row.querySelector("li > span")?.lastChild;
        if (!value || row.scrollWidth > row.clientWidth + 1) return 0;
        const range = document.createRange();
        range.selectNodeContents(value);
        return range.getClientRects().length;
      }));
      expect(lines).toEqual([1, 1, 1]);
    }
    expect(unexpected).toEqual([]);
  });

  test("linked-person search and selection have independent labels and retain the selection", async ({ page }) => {
    const unexpected = await installFixtures(page);
    await page.route("**/api/v1/people?*", route => {
      const query = new URL(route.request().url()).searchParams;
      const items = query.has("q") && !query.has("ids") ? [] : [person];
      return route.fulfill({ json: { items, total: items.length, next_cursor: null } });
    });
    await page.setViewportSize({ width: 382, height: 580 });
    await page.goto("/settings/users");
    await page.getByRole("button", { name: "Add User" }).click();
    const editor = page.getByRole("dialog");
    const search = editor.getByRole("textbox", { name: "Search linked person" });
    const linked = editor.getByRole("combobox", { name: "Linked person" });
    await linked.selectOption(person.id);
    await search.fill("No matches");
    await expect(editor.getByText("0 results", { exact: true })).toBeVisible();
    await expect(linked).toHaveValue(person.id);
    await expect(linked.locator("option:checked")).toHaveText(person.display_name);
    await expect(editor.locator("label:has(input):has(select)")).toHaveCount(0);
    for (const size of [[280, 480], [382, 580], [669, 867], [1024, 768]] as const) {
      await resize(page, size);
      const account = editor.getByRole("textbox", { name: /^(Username|Email|Mobile phone)$/ });
      await expect(account).toHaveCount(3);
      await expectMatchingWidths(account);
      const controls = editor.locator(".directory-select > :is(input,select)");
      await expectSpace(controls, 12);
      await expectFieldSizes(controls, 44);
    }
    expect(unexpected).toEqual([]);
  });

  test("a superseded discovery does not obscure loading, success or an actual failure", async ({ page }) => {
    const unexpected = await installFixtures(page);
    const endpoint = "**/api/v1/integrations/home-assistant/entities";
    let release!: () => void;
    const pending = new Promise<void>(resolve => { release = resolve; });
    await page.route(endpoint, async route => {
      await pending;
      await route.fulfill({ json: {
        cover_entities: [], media_player_entities: [], mobile_app_notification_services: [],
        mobile_app_notification_mappings: [], input_boolean_entities: []
      } });
    });
    await page.setViewportSize({ width: 382, height: 580 });
    await page.goto("/people");
    await page.getByRole("button", { name: "Add Person" }).click();
    const editor = page.getByRole("dialog");
    const discovery = editor.locator(".person-ha-section").filter({ has: page.getByText("Home Assistant", { exact: true }) });
    try {
      await expect(discovery.getByText("Loading discovered entities")).toBeVisible();
      await expect(discovery.locator(".auth-error")).toHaveCount(0);
    } finally {
      release();
    }
    await expect(discovery.getByText("Mobile notification link")).toBeVisible();
    await expect(discovery.locator(".auth-error")).toHaveCount(0);
    await editor.getByRole("button", { name: "Cancel" }).click();
    await expect(editor).toHaveCount(0);
    await page.route(endpoint, route => route.fulfill({ status: 503, json: { detail: "Discovery unavailable" } }));
    await page.getByRole("button", { name: "Add Person" }).click();
    await expect(discovery.getByRole("alert")).toContainText("Discovery unavailable");
    expect(unexpected).toEqual([]);
  });

  test("Home Assistant results follow the active option and Escape leaves the person open", async ({ page }) => {
    const unexpected = await installFixtures(page);
    const entities = Array.from({ length: 8 }, (_, i) => ({
      entity_id: `input_boolean.household_notification_target_${i}`,
      name: `Household notification ${i}`, state: "off", available: true
    }));
    await page.route("**/api/v1/integrations/home-assistant/entities", route => route.fulfill({ json: {
      cover_entities: [], media_player_entities: [], mobile_app_notification_services: [],
      mobile_app_notification_mappings: [], input_boolean_entities: entities
    } }));
    await page.setViewportSize({ width: 382, height: 580 });
    await page.goto("/people");
    await page.getByRole("button", { name: "Edit person Ada Resident" }).click();
    const editor = page.getByRole("dialog");
    const input = editor.getByRole("combobox", { name: "Entity ID" });
    const results = editor.getByRole("listbox", { name: "Matching entities" });
    const items = results.getByRole("option");
    await input.tap();
    await expect(items).toHaveCount(8);
    for (const size of [[382, 580], [594, 368], [669, 867], [320, 568]] as const) {
      await resize(page, size);
      await expect(items.first()).toBeInViewport({ ratio: 0.98 });
    }
    await resize(page, [594, 368]);
    const larger = await page.addStyleTag({
      content: ".person-modal .editor-body :is(strong, small, span, label) { font-size: 16px !important; }"
    });
    await expect(items.first()).toBeInViewport({ ratio: 0.98 });
    await larger.evaluate(node => { node.parentNode?.removeChild(node); });
    for (let i = 1; i < entities.length; i++) await input.press("ArrowDown");
    await expect(items.last()).toHaveAttribute("aria-selected", "true");
    await expect(items.last()).toBeInViewport({ ratio: 0.98 });
    await input.press("Escape");
    await expect(results).toHaveCount(0);
    await expect(input).toBeFocused();
    await input.press("ArrowDown");
    await expect(items.first()).toHaveAttribute("aria-selected", "true");
    await items.first().tap();
    await expect(results).toHaveCount(0);
    await expect(editor.getByRole("button", { name: `Remove ${entities[0].entity_id}` })).toBeVisible();
    expect(unexpected).toEqual([]);
  });

  test("keeps a long selected Home Assistant entity and its remove action in the editor", async ({ page }) => {
    const unexpected = await installFixtures(page);
    const entity = "input_boolean.household_notifications_long_field_name_1";
    await page.route("**/api/v1/integrations/home-assistant/entities", route => route.fulfill({ json: {
      cover_entities: [], media_player_entities: [], mobile_app_notification_services: [], mobile_app_notification_mappings: [],
      input_boolean_entities: [{ entity_id: entity, name: "Arrival notifications", state: "off", available: true }]
    } }));
    await page.goto("/people");
    await page.getByRole("button", { name: "Edit person Ada Resident" }).click();
    const dialog = page.getByRole("dialog");
    await dialog.getByLabel("Entity ID").click();
    await dialog.getByRole("option", { name: /Arrival notifications/ }).click();
    const remove = dialog.getByRole("button", { name: `Remove ${entity}` });
    for (const size of [[320, 568], ...duo] as const) {
      await resize(page, size);
      const overflow = await dialog.locator(".editor-body").evaluate(el => el.scrollWidth - el.clientWidth);
      expect(overflow).toBeLessThanOrEqual(1);
      await remove.scrollIntoViewIfNeeded();
      await expect(remove).toBeInViewport({ ratio: 0.98 });
    }
    await remove.click();
    await expect(remove).toHaveCount(0);
    expect(unexpected).toEqual([]);
  });

  test("keeps the provider action row visible when the response grows the dialog", async ({ page }) => {
    const unexpected = await installFixtures(page);
    let release!: () => void;
    const pending = new Promise<void>(resolve => { release = resolve; });
    await page.route("**/api/v1/integrations/apprise/urls", async route => {
      await pending;
      await route.fulfill({ json: { urls: [{ index: 0, scheme: "example", type: "Mobile", preview: "example://fixture" }] } });
    });
    await page.setViewportSize({ width: 382, height: 580 });
    await page.goto("/integrations");
    await page.getByRole("button", { name: /^Apprise/ }).click();
    const dialog = page.getByRole("dialog", { name: "Apprise" });
    try {
      await expect(dialog.getByRole("button", { name: "Add New Apprise URL" })).toBeDisabled();
    } finally {
      release();
    }
    await expect(dialog.getByText("example://fixture")).toBeVisible();
    await expect(dialog).toBeInViewport({ ratio: 0.99 });
    await expect(dialog.getByRole("button", { name: "Done" })).toBeInViewport({ ratio: 0.99 });
    expect(unexpected).toEqual([]);
  });

  test("shows the full automation selector and keeps the date controls separated", async ({ page }) => {
    const unexpected = await installFixtures(page);
    const type = "time.specific_datetime";
    await page.route("**/api/v1/automations/catalog", route => route.fulfill({ json: {
      triggers: [{ id: "time", label: "Time and date", triggers: [{ type, label: "Scheduled date and time", description: "Run at a specific time" }] }],
      conditions: [], actions: [], variables: [], users: [], garage_doors: [], notification_rules: [], mock_context: {}
    } }));
    await page.goto("/settings/automations");
    await page.getByRole("button", { name: "Add Automation" }).click();
    await page.getByRole("button", { name: "Add Trigger" }).click();
    const option = page.getByRole("button", { name: /Scheduled date and time/ });
    for (const size of duo) {
      await resize(page, size);
      const textRatio = await option.evaluate(button => button.querySelector("strong")!.clientWidth / button.clientWidth);
      expect(textRatio).toBeGreaterThan(.5);
    }
    await option.click();
    const fields = page.locator('.workflow-builder-panel input[type="datetime-local"]');
    await expect(fields).toHaveCount(2);
    for (const size of duo) {
      await resize(page, size);
      await expectFieldSizes(fields, 44);
      await expectSpace(fields, 12);
    }
    expect(unexpected).toEqual([]);
  });

  test("workflow headings keep whole words and a new draft reopens in the editor", async ({ page }) => {
    const unexpected = await installFixtures(page);
    for (const kind of ["Automation", "Notification"]) {
      await page.goto(`/settings/${kind.toLowerCase()}s`);
      await page.addStyleTag({ content: ":root{--safe-left:34px;--safe-right:18px;}" });
      const open = page.getByRole("button", { name: `Add ${kind}`, exact: true });
      await open.click();
      const editor = page.getByRole("dialog");
      const title = editor.getByRole("heading", { name: `Add ${kind}` });
      const toggle = editor.getByRole("button", { name: "Preview", exact: true });
      const close = editor.getByRole("button", { name: `Close ${kind.toLowerCase()} editor` });
      for (const size of [[280, 480], [320, 568], [382, 580], [594, 368]] as const) {
        await resize(page, size);
        const lines = await title.evaluate(el => el.clientHeight / parseFloat(getComputedStyle(el).lineHeight));
        expect(lines).toBeLessThanOrEqual(2.05);
        await expectSpace(title.or(toggle), 8);
        await expect(toggle).toBeInViewport({ ratio: 0.99 });
      }
      await resize(page, [280, 480]);
      await toggle.tap();
      await expect(toggle).toHaveAttribute("aria-expanded", "true");
      await close.tap();
      await expect(editor).toHaveCount(0);
      await open.click();
      await expect(toggle).toHaveAttribute("aria-expanded", "false");
      await expect(editor.getByRole("button", { name: "Save", exact: true })).toBeInViewport();
      await close.click();
      await expect(editor).toHaveCount(0);
    }
    expect(unexpected).toEqual([]);
  });

  test("the alert tray fits each message and timestamp above the next row", async ({ page }) => {
    const unexpected = await installFixtures(page);
    const alerts = Array.from({ length: 8 }, (_, i) => ({
      id: `alert-${i}`, type: "gate_malfunction", severity: "warning", status: "open", grouped: false,
      message: "The status of the side entrance could not be verified. Check the latest activity for this device.",
      count: 1, registration_number: null, local_date: null, created_at: now, first_seen_at: now, last_seen_at: now,
      resolved_at: null, resolved_by: null, resolution_note: null, snapshot_url: null
    }));
    await page.route("**/api/v1/alerts?*", route => route.fulfill({ json: alerts }));
    await page.goto("/");
    await page.getByRole("button", { name: "Open alerts" }).click();
    const tray = page.getByRole("dialog", { name: "Alerts" });
    const rows = tray.getByRole("article");
    await expect(rows).toHaveCount(8);
    for (const size of [[280, 480], [320, 568], ...duo] as const) {
      await resize(page, size);
      const fits = await rows.evaluateAll(items => items.every(row => {
        const title = row.querySelector("strong")!;
        const time = row.querySelector("time")!;
        return title.scrollWidth <= title.clientWidth + 1 &&
          time.getBoundingClientRect().bottom + 10 <= row.getBoundingClientRect().bottom;
      }));
      expect(fits, `Readable alert rows at ${size.join("×")}`).toBe(true);
      await expect(tray.getByRole("button", { name: "View all alerts" })).toBeInViewport({ ratio: 0.98 });
    }
    await rows.last().locator("time").scrollIntoViewIfNeeded();
    await expect(rows.last().locator("time")).toBeInViewport();
    expect(unexpected).toEqual([]);
  });

  test("stacked in-app notifications keep their margins and actions in short views", async ({ page }) => {
    let announced = false;
    const unexpected = await installFixtures(page, "admin", socket => {
      const announce = () => socket.send(JSON.stringify({
        type: "notification.in_app",
        created_at: now,
        payload: {
          event_type: "visitor_arrival", severity: "warning", title: "Visitor arrival",
          body: "A visitor has arrived at the side entrance. Review their details.",
          actions: [
            { id: "review", label: "Review details", method: "POST", path: "/api/v1/inert" },
            { id: "dismiss", label: "Dismiss for now", method: "POST", path: "/api/v1/inert" }
          ]
        }
      }));
      socket.onMessage(raw => {
        const message = JSON.parse(String(raw));
        if (message.type !== "client.ping") return;
        socket.send(JSON.stringify({ type: "connection.pong", payload: { id: message.payload.id }, created_at: now }));
        if (announced) return;
        announced = true;
        for (let index = 0; index < 3; index++) announce();
      });
    });
    await page.goto("/");

    const stack = page.locator(".notification-toast-stack");
    const cards = stack.getByRole("article");
    await expect(cards).toHaveCount(3);
    for (const size of [[382, 580], [594, 368], [320, 568], [669, 867]] as const) {
      await resize(page, size);
      await expect(stack).toBeInViewport({ ratio: 0.99 });
      const bounds = await stack.boundingBox();
      expect(bounds!.x).toBeGreaterThanOrEqual(12);
      expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(size[0] - 12);
      const lastAction = cards.last().getByRole("button", { name: "Dismiss for now" });
      await lastAction.scrollIntoViewIfNeeded();
      await expect(lastAction).toBeInViewport({ ratio: 0.99 });
      await expectSpace(cards.last().locator(".notification-toast-actions button"), 8);
    }
    await cards.last().getByRole("button", { name: "Dismiss notification" }).click();
    await expect(cards).toHaveCount(2);
    expect(unexpected).toEqual([]);
  });

  async function openMobileReminder(page: Page, count: number, message = "A guest arrived.") {
    const unexpected = await installFixtures(page);
    const endpoints = Array.from({ length: 9 }, (_, index) => ({
      id: `mobile_app:phone${index}`,
      label: index === 0 ? "Visitor Coordinator Long Display Name" : `Recipient ${index + 1}`,
      provider: "Home Assistant", detail: "Fixture phone"
    }));
    await page.route("**/api/v1/notifications/catalog", route => route.fulfill({ json: {
      triggers: [{ id: "arrivals", label: "Arrivals", events: [{ value: "authorized_entry", label: "Authorized Entry", severity: "info", description: "Test entry" }] }],
      variables: [{ group: "Vehicle", items: [
        { name: "registration_number", token: "@registration_number", label: "Registration number" },
        { name: "make", token: "@make", label: "Vehicle make" }
      ] }],
      mock_context: {}, integrations: [{ id: "mobile", name: "Mobile", provider: "Home Assistant", configured: true, endpoints }]
    } }));
    await page.route("**/api/v1/notifications/rules", route => route.fulfill({ json: [{
      id: "reminder", name: "Arrival reminder", trigger_event: "authorized_entry", conditions: [], is_active: true,
      actions: [{ id: "notify", type: "mobile", target_mode: "selected", target_ids: endpoints.slice(0, count).map(item => item.id),
        title_template: "Welcome", message_template: message, gate_malfunction_stages: [],
        media: { attach_camera_snapshot: false, camera_id: "" }, actionable: { enabled: false, action: "" } }]
    }] }));
    await page.goto("/settings/notifications");
    await page.getByRole("button", { name: "Arrival reminder", exact: true }).click();
    return unexpected;
  }

  async function expectVisibleCaret(editor: Locator) {
    await expect.poll(() => editor.evaluate(async el => {
      // An End-key scroll may still be moving even when the cursor is visible.
      const y = el.getBoundingClientRect().y;
      for (let frame = 0; frame < 4; frame++) await new Promise(requestAnimationFrame);
      if (Math.abs(el.getBoundingClientRect().y - y) > 1) return false;
      const selection = getSelection();
      if (!selection?.rangeCount) return false;
      const range = selection.getRangeAt(0).cloneRange();
      if (!el.contains(range.endContainer) || range.endOffset < 1) return false;
      range.setStart(range.endContainer, range.endOffset - 1);
      const rect = range.getBoundingClientRect();
      return rect.top >= visualViewport!.offsetTop && rect.bottom <= visualViewport!.height + visualViewport!.offsetTop &&
        el.contains(document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2));
    })).toBe(true);
  }

  test("opening variable suggestions in a short window keeps the message caret in view", async ({ page }) => {
    await page.setViewportSize({ width: 382, height: 272 });
    const unexpected = await openMobileReminder(page, 6, "@registration_number has arrived.");
    const editor = page.locator(".variable-editor-content.multiline");
    await editor.click();
    await editor.press("End");
    await page.keyboard.type(" @");
    const menu = page.getByRole("listbox", { name: "Notification variables" });
    await expect(menu).toBeVisible();
    await expectVisibleCaret(editor);
    await resize(page, [1440, 400]);
    await expectVisibleCaret(editor);
    await expect(menu).toBeVisible();
    await page.keyboard.press("ArrowDown");
    const chosen = menu.getByRole("option", { name: /@make/ });
    await expect(chosen).toHaveAttribute("aria-selected", "true");
    await expect(editor).toHaveAttribute("aria-activedescendant", (await chosen.getAttribute("id"))!);
    await expect(menu.getByRole("option", { selected: true })).toHaveCount(1);
    await page.keyboard.press("Enter");
    await expect(menu).toHaveCount(0);
    await expect(editor.locator(".variable-pill")).toHaveText(["@registration_number", "@make"]);
    expect(unexpected).toEqual([]);
  });

  test("the message caret stays visible beside variable suggestions after rotation and keyboard entry", async ({ page }) => {
    await installVisualViewport(page, { width: 382, height: 580 });
    const unexpected = await openMobileReminder(page, 6);
    const editor = page.locator(".variable-editor-content.multiline");
    await editor.click();
    await editor.press("End");
    await page.keyboard.type(" @");
    const menu = page.getByRole("listbox", { name: "Notification variables" });
    await expect(menu).toBeVisible();
    for (const [width, height, visibleHeight, offsetTop] of [
      [594, 368, 368, 0], [669, 867, 477, 40], [382, 580, 268, 36]
    ]) {
      await resize(page, [width, height]);
      await page.evaluate(size => {
        Object.assign(visualViewport!, size);
        visualViewport!.dispatchEvent(new Event("resize"));
      }, { width, height: visibleHeight, offsetTop });
      await expectVisibleCaret(editor);
      const bounds = await menu.boundingBox();
      expect(bounds!.y).toBeGreaterThanOrEqual(offsetTop);
      expect(bounds!.y + bounds!.height).toBeLessThanOrEqual(offsetTop + visibleHeight);
    }
    await page.keyboard.press("Enter");
    await expect(editor.locator(".variable-pill")).toContainText("@registration_number");
    await expect(menu).toHaveCount(0);
    expect(unexpected).toEqual([]);
  });

  test("keeps the last recipient and footer reachable above a simulated keyboard", async ({ page }) => {
    const phone = { width: 382, height: 580 };
    await installVisualViewport(page, phone);
    const unexpected = await openMobileReminder(page, 1);
    const addRecipient = page.getByRole("button", { name: "Add Recipient", exact: true });
    await addRecipient.click();
    const picker = page.getByRole("dialog", { name: "Add recipients" });
    await expect(picker.getByLabel("Search recipients")).toBeFocused();
    await page.evaluate(() => {
      Object.assign(window.visualViewport!, { height: 268, offsetTop: 36 });
      window.visualViewport!.dispatchEvent(new Event("resize"));
    });
    await expect.poll(() => picker.evaluate(el => {
      const rect = el.getBoundingClientRect();
      return rect.top >= 36 && rect.bottom <= 304;
    })).toBe(true);
    const last = picker.getByRole("button", { name: "Recipient 9" });
    await last.click();
    await expect(last).toHaveAttribute("aria-pressed", "true");
    const add = picker.getByRole("button", { name: "Add recipient", exact: true });
    await add.scrollIntoViewIfNeeded();
    const bounds = await add.boundingBox();
    expect(bounds!.y + bounds!.height).toBeLessThanOrEqual(304);
    await add.click();
    await expect(picker).toHaveCount(0);
    await expect(page.getByText("Recipient 9", { exact: true })).toBeVisible();
    const first = page.locator(".workflow-recipient-pill").first();
    const remove = first.getByRole("button", { name: /Remove Visitor Coordinator/ });
    await expect(remove).toBeEnabled();
    for (const button of [addRecipient, remove]) {
      const box = await button.boundingBox();
      expect(Math.min(box!.width, box!.height)).toBeGreaterThanOrEqual(44);
    }
    const gap = await first.evaluate(el => {
      const name = el.querySelector(".workflow-target-name")!.getBoundingClientRect();
      return el.querySelector("button")!.getBoundingClientRect().left - name.right;
    });
    expect(gap).toBeGreaterThanOrEqual(8);
    expect(unexpected).toEqual([]);
  });
});

test("MacBook controls stay aligned and show the complete period", async ({ page }) => {
  const unexpected = await installFixtures(page);
  const mac = [[1280, 800], [1440, 900], [1512, 982], [1728, 1117]] as const;
  await page.goto("/settings/users");
  await page.getByRole("button", { name: "Add User" }).click();
  const editor = page.getByRole("dialog");
  const account = editor.getByRole("textbox", { name: /^(Username|Email|Mobile phone)$/ });
  await expect(account).toHaveCount(3);
  const automatic = editor.getByRole("checkbox", { name: "Generate a temporary password" });
  await expect(editor.getByText("1 result", { exact: true })).toBeVisible();
  for (const size of mac) {
    await resize(page, size);
    await expectMatchingWidths(account);
    const linked = editor.locator(".directory-select > :is(input,select)");
    await expectMatchingWidths(linked);
    await expectSpace(linked, 12);
    await expect(automatic).toBeInViewport({ ratio: 1 });
    const body = editor.locator(".editor-body");
    expect(await body.evaluate(el => el.scrollHeight - el.clientHeight), size.join("×")).toBeLessThanOrEqual(1);
  }
  await page.goto("/people");
  await page.getByRole("button", { name: "Add Person" }).click();
  await expect(editor.getByLabel("Mobile app notification")).toBeVisible();
  for (const size of mac) {
    await resize(page, size);
    await expectMatchingWidths(editor.locator(".person-ha-section select"));
  }
  await page.goto("/settings/general");
  await expect(page.getByLabel("Log level")).toBeVisible();
  for (const size of mac) {
    await resize(page, size);
    await expectFieldSizes(page.locator(".settings-form-grid :is(.field-control, select)"), 40);
  }
  await page.goto("/reports");
  await expect(page.getByRole("button", { name: "From", exact: true })).toBeEnabled();
  for (const size of mac) {
    await resize(page, size);
    await expectSpace(page.locator(".report-date-time-trigger"), 12);
    const clipped = await page.locator(".report-date-time-trigger strong").evaluateAll(labels =>
      labels.filter(label => label.scrollWidth > label.clientWidth + 1).map(label => label.textContent));
    expect(clipped).toEqual([]);
  }
  expect(unexpected).toEqual([]);
});
