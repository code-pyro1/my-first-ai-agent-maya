/* Optional visual-baseline verification for the B1 review gate.
 *
 * Start the app first, then:
 *   npm install
 *   npm run check:visual
 *
 * Verifies the PRD section 5.3 baseline: type scale, contrast ratios of real
 * rendered elements, control target sizes, focus outline, and corner radii.
 */
const { chromium } = require("playwright");

const BASE = process.env.BASE_URL || "http://127.0.0.1:8000";

const CONTRAST_HELPER = `
  function parseColour(value) {
    const match = value.match(/rgba?\\(([^)]+)\\)/);
    if (!match) return null;
    const parts = match[1].split(",").map((part) => parseFloat(part.trim()));
    return { r: parts[0], g: parts[1], b: parts[2], a: parts.length > 3 ? parts[3] : 1 };
  }
  function luminance({ r, g, b }) {
    const channel = (c) => {
      const s = c / 255;
      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
    };
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
  }
  function effectiveBackground(el) {
    let node = el;
    while (node) {
      const bg = parseColour(getComputedStyle(node).backgroundColor);
      if (bg && bg.a > 0.99) return bg;
      node = node.parentElement;
    }
    return { r: 255, g: 255, b: 255, a: 1 };
  }
  function ratioFor(el) {
    const fg = parseColour(getComputedStyle(el).color);
    const bg = effectiveBackground(el);
    const lf = luminance(fg);
    const lb = luminance(bg);
    const ratio = (Math.max(lf, lb) + 0.05) / (Math.min(lf, lb) + 0.05);
    return {
      ratio: Math.round(ratio * 100) / 100,
      fg: getComputedStyle(el).color,
      bg: "rgb(" + bg.r + ", " + bg.g + ", " + bg.b + ")",
    };
  }
`;

(async () => {
  const browser = await chromium.launch({ channel: "chrome", headless: true });
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const failures = [];

  const measure = (selector) =>
    page.evaluate(
      ([sel, helper]) => {
        const el = document.querySelector(sel);
        if (!el) return null;
        return new Function("el", `${helper}; return ratioFor(el);`)(el);
      },
      [selector, CONTRAST_HELPER]
    );

  await page.goto(BASE + "/", { waitUntil: "networkidle" });

  const bodyType = await page.evaluate(() => {
    const style = getComputedStyle(document.body);
    return { size: style.fontSize, lineHeight: style.lineHeight };
  });
  console.log(`body_type = ${bodyType.size} / ${bodyType.lineHeight}`);
  if (bodyType.size !== "16px") failures.push(`body font-size ${bodyType.size}`);
  const lineHeightPx = parseFloat(bodyType.lineHeight);
  if (!(lineHeightPx >= 23.9 && lineHeightPx <= 24.1)) failures.push(`body line-height ${bodyType.lineHeight}`);

  const samples = { body: "p", muted: ".muted", primary_button: ".button", heading: "h1" };
  for (const [name, selector] of Object.entries(samples)) {
    const result = await measure(selector);
    if (!result) {
      failures.push(`missing sample ${name} (${selector})`);
      continue;
    }
    console.log(`contrast ${name} = ${result.ratio}:1 (fg ${result.fg} on ${result.bg})`);
    if (result.ratio < 4.5) failures.push(`${name} contrast ${result.ratio}:1`);
  }

  const targets = await page.evaluate(() => {
    const out = [];
    document.querySelectorAll(".button, .icon-button").forEach((el) => {
      if (el.closest("[hidden]")) return;
      if (el.offsetParent === null) return;
      const rect = el.getBoundingClientRect();
      if (rect.width === 0 && rect.height === 0) return;
      out.push({ text: el.textContent.trim().slice(0, 24), w: Math.round(rect.width), h: Math.round(rect.height) });
    });
    return out;
  });
  for (const control of targets) {
    if (control.h < 44 || control.w < 44) failures.push(`target ${control.text} is ${control.w}x${control.h}`);
  }
  console.log(`targets_checked = ${targets.length}`);

  // Error colours only exist after a failed submit.
  await page.goto(BASE + "/enquiry", { waitUntil: "networkidle" });
  await page.click("[data-enquiry-form] [data-submit]");
  await page.waitForTimeout(200);
  const alertVisible = await page.evaluate(() => {
    const alert = document.querySelector("[data-form-error]");
    return alert && !alert.hidden;
  });
  console.log(`error_alert_visible = ${alertVisible}`);
  if (!alertVisible) failures.push("form error alert did not appear");
  const errorContrast = await measure("[data-form-error]");
  if (errorContrast) {
    console.log(`contrast error = ${errorContrast.ratio}:1`);
    if (errorContrast.ratio < 4.5) failures.push(`error contrast ${errorContrast.ratio}`);
  }

  const focus = await page.evaluate(() => {
    const input = document.querySelector("[data-enquiry-form] input");
    input.focus();
    const style = getComputedStyle(input);
    return { width: style.outlineWidth, style: style.outlineStyle, offset: style.outlineOffset };
  });
  console.log(`focus = ${focus.width} ${focus.style} offset ${focus.offset}`);
  if (focus.style === "none" || parseFloat(focus.width) < 2) failures.push("focus outline missing or thin");
  if (parseFloat(focus.offset) <= 0) failures.push("focus outline has no offset");

  const radii = await page.evaluate(() => {
    const card = document.querySelector(".card");
    const input = document.querySelector("[data-enquiry-form] input");
    return {
      card: card ? getComputedStyle(card).borderRadius : null,
      input: input ? getComputedStyle(input).borderRadius : null,
    };
  });
  console.log(`radii = card ${radii.card}, input ${radii.input}`);
  if (radii.card && radii.card !== "12px") failures.push(`card radius ${radii.card}`);
  if (radii.input && radii.input !== "8px") failures.push(`input radius ${radii.input}`);

  await browser.close();
  if (failures.length) {
    console.log("VISUAL_CHECK_FAILURES");
    for (const failure of failures) console.log(" - " + failure);
    process.exit(1);
  }
  console.log("VISUAL_CHECK_OK");
})().catch((error) => {
  console.error(error);
  process.exit(2);
});
