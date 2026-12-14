/* Optional browser verification for the B1 review gate.
 *
 * Start the app first, then:
 *   npm install
 *   ADMIN_PASSWORD='your-demo-password' npm run check:ui
 *
 * Checks responsive reflow, keyboard order, the honest assistant state, the real
 * sign-in flow and the admin pages. Screenshots are written to docs/evidence/b1/.
 * Uses the locally installed Google Chrome; no browser download is required.
 */
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright");

const BASE = process.env.BASE_URL || "http://127.0.0.1:8000";
const ADMIN_USERNAME = process.env.ADMIN_USERNAME || "admin";
const ADMIN_PASSWORD = process.env.ADMIN_PASSWORD || "";
const WIDTHS = [360, 768, 1440];
const PUBLIC_PAGES = ["/", "/enquiry", "/admin/login"];
const SHOT_DIR = path.join(__dirname, "..", "docs", "evidence", "b1");

function overflowExpression() {
  return document.documentElement.scrollWidth - document.documentElement.clientWidth;
}

(async () => {
  fs.mkdirSync(SHOT_DIR, { recursive: true });
  const browser = await chromium.launch({ channel: "chrome", headless: true });
  const context = await browser.newContext();
  const page = await context.newPage();
  const failures = [];
  const consoleErrors = [];

  page.on("console", (message) => {
    if (message.type() === "error") consoleErrors.push(message.text());
  });
  page.on("pageerror", (error) => consoleErrors.push(String(error)));

  async function checkOverflow(label, target) {
    await page.goto(BASE + target, { waitUntil: "networkidle" });
    const overflow = await page.evaluate(overflowExpression);
    console.log(`overflow ${label} ${target} = ${overflow}px`);
    if (overflow > 1) failures.push(`${label} ${target} overflow ${overflow}px`);
  }

  for (const width of WIDTHS) {
    await page.setViewportSize({ width, height: 900 });
    for (const target of PUBLIC_PAGES) await checkOverflow(`w${width}`, target);
  }

  // 200% browser zoom reflows like halving a 1440 px viewport.
  await page.setViewportSize({ width: 720, height: 900 });
  for (const target of PUBLIC_PAGES) await checkOverflow("zoom200%", target);

  // The assistant panel must offer a real question box; with no published
  // knowledge (or Ollama down) it answers honestly rather than fabricating.
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(BASE + "/", { waitUntil: "networkidle" });
  await page.click('[data-open-panel="chat"]');
  await page.waitForTimeout(600);
  const panelText = await page.locator("#assistant-panel").innerText();
  const hasQuestionBox = await page.locator("[data-chat-form]").isVisible();
  console.log(`assistant_question_box = ${hasQuestionBox}`);
  if (!hasQuestionBox) failures.push("assistant panel did not show the chat form");
  if (!panelText.includes("published information")) {
    failures.push("assistant panel did not explain published-information answers");
  }
  await page.keyboard.press("Escape");

  // Keyboard order and focus behaviour on the form.
  await page.goto(BASE + "/enquiry", { waitUntil: "networkidle" });
  await page.evaluate(() => document.body.focus());
  const order = [];
  for (let i = 0; i < 8; i += 1) {
    await page.keyboard.press("Tab");
    order.push(
      await page.evaluate(() => {
        const el = document.activeElement;
        return el ? el.id || el.className || el.tagName : "none";
      })
    );
  }
  console.log(`tab_order = ${order.join(" > ")}`);
  if (!order[0].includes("skip-link")) failures.push("skip link is not first in tab order");
  for (const suffix of ["-name", "-email", "-enquiry", "-notice"]) {
    if (!order.some((entry) => entry.endsWith(suffix))) {
      failures.push(`tab order missing field ending ${suffix}`);
    }
  }

  await page.click("[data-enquiry-form] [data-submit]");
  await page.waitForTimeout(200);
  const focused = await page.evaluate(() => document.activeElement && document.activeElement.id);
  console.log(`invalid_submit_focus = ${focused}`);
  if (!focused || !focused.endsWith("-name")) failures.push(`invalid submit focused ${focused}`);

  const shots = [
    ["landing", "/"],
    ["enquiry", "/enquiry"],
  ];

  if (ADMIN_PASSWORD) {
    await page.goto(BASE + "/admin/login", { waitUntil: "networkidle" });
    await page.fill("#login-username", ADMIN_USERNAME);
    await page.fill("#login-password", ADMIN_PASSWORD);
    await page.click("[data-login-submit]");
    await page.waitForURL("**/admin/enquiries", { timeout: 10000 });
    await page.waitForSelector("[data-inbox-list] li", { timeout: 10000 });
    console.log(`login_redirect = ${page.url()}`);

    const adminPages = ["/admin/enquiries", "/admin/system", "/admin/documents"];
    for (const width of WIDTHS) {
      await page.setViewportSize({ width, height: 900 });
      for (const target of adminPages) await checkOverflow(`admin-w${width}`, target);
    }

    const listing = await context.request.get(BASE + "/api/admin/enquiries");
    const data = await listing.json();
    shots.push(["admin-inbox", "/admin/enquiries"], ["admin-system", "/admin/system"]);
    if (data.items && data.items.length > 0) {
      const id = data.items[0].id;
      for (const width of WIDTHS) {
        await page.setViewportSize({ width, height: 900 });
        await checkOverflow(`detail-w${width}`, `/admin/enquiries/${id}`);
      }
      await page.setViewportSize({ width: 720, height: 900 });
      await checkOverflow("detail-zoom200%", `/admin/enquiries/${id}`);
      shots.push(["admin-detail", `/admin/enquiries/${id}`]);
    } else {
      console.log("no enquiry rows to check on the detail page");
    }
  } else {
    console.log("ADMIN_PASSWORD not set: skipping admin checks");
  }

  let written = 0;
  for (const width of WIDTHS) {
    await page.setViewportSize({ width, height: 900 });
    for (const [name, target] of shots) {
      await page.goto(BASE + target, { waitUntil: "networkidle" });
      await page.screenshot({ path: path.join(SHOT_DIR, `${name}-${width}.png`), fullPage: true });
      written += 1;
    }
  }
  console.log(`screenshots_written = ${written}`);

  await browser.close();

  if (consoleErrors.length) {
    console.log("CONSOLE_ERRORS");
    for (const message of consoleErrors) console.log(" - " + message);
    failures.push(`console errors: ${consoleErrors.length}`);
  }
  if (failures.length) {
    console.log("UI_CHECK_FAILURES");
    for (const failure of failures) console.log(" - " + failure);
    process.exit(1);
  }
  console.log("UI_CHECK_OK");
})().catch((error) => {
  console.error(error);
  process.exit(2);
});
