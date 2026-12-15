// Open a kestrel report.html offline at phone width, check it, and optionally save screenshots.
//
// Plan 03c (D01, items 5 and 6). Uses Node Playwright with its bundled Chromium; no network:
// the browser context is offline and every request that is not file:, data:, blob: or about: is
// aborted and reported. Checks, each a failure when it does not hold:
//   - no request left the page (blocked list empty) and no console or page error;
//   - every chart rendered (one Plotly plot per embedded figure, each with an SVG);
//   - the page has no horizontal scroll at 375 px (wide tables scroll inside their own box);
//   - the verdict banner is the first section and says "Validation verdict".
//
// Usage (PowerShell and bash alike):
//   node scripts/screenshot_report.mjs path/to/report.html                  # checks only
//   node scripts/screenshot_report.mjs path/to/report.html --out-dir docs/img   # also screenshots
//
// Prints one JSON line with the measurements; exits 1 when a check fails, 2 when Playwright is
// not installed. Screenshots: report_mobile.png (top of the page through the equity chart and its
// caption) and report_verdict.png (title, verdict banner and notices), both 375 px wide; the
// verdict image at device scale 2, the long mobile image at CSS scale to keep it small.
// `uv run python scripts/checks/03c.py --screenshots` renders the demo report and calls this.

import { execSync } from "node:child_process";
import { mkdirSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { pathToFileURL } from "node:url";

const WIDTH = 375;
const HEIGHT = 812;
const SCALE = 2;

function loadPlaywright() {
  const require = createRequire(import.meta.url);
  try {
    return require("playwright");
  } catch {
    try {
      const root = execSync("npm root -g", { encoding: "utf8" }).trim();
      return require(path.join(root, "playwright"));
    } catch {
      return null;
    }
  }
}

function parseArgs(argv) {
  const out = { file: null, outDir: null };
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === "--out-dir") {
      out.outDir = argv[i + 1];
      i += 1;
    } else if (!out.file) {
      out.file = argv[i];
    }
  }
  return out;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (!args.file) {
    console.error("usage: node scripts/screenshot_report.mjs <report.html> [--out-dir DIR]");
    return 1;
  }
  const playwright = loadPlaywright();
  if (!playwright) {
    console.log(JSON.stringify({ ok: false, error: "playwright not installed" }));
    return 2;
  }
  const file = path.resolve(args.file);
  const browser = await playwright.chromium.launch();
  const blocked = [];
  const errors = [];
  const shots = [];
  let summary = {};
  try {
    const context = await browser.newContext({
      viewport: { width: WIDTH, height: HEIGHT },
      deviceScaleFactor: SCALE,
      offline: true,
      javaScriptEnabled: true,
    });
    await context.route("**/*", (route) => {
      const url = route.request().url();
      if (/^(file|data|blob|about):/.test(url)) {
        return route.continue();
      }
      blocked.push(url);
      return route.abort();
    });
    const page = await context.newPage();
    page.on("console", (msg) => {
      if (msg.type() === "error") errors.push(`console: ${msg.text()}`);
    });
    page.on("pageerror", (err) => errors.push(`pageerror: ${err.message}`));
    await page.goto(pathToFileURL(file).href, { waitUntil: "load" });
    const expected = await page.locator("script.kestrel-figure").count();
    if (expected > 0) {
      await page.waitForSelector(`body[data-charts="${expected}"]`, { timeout: 30000 });
    }
    summary = await page.evaluate(() => {
      const first = document.querySelector("main > section");
      const plots = Array.from(document.querySelectorAll(".js-plotly-plot"));
      return {
        scrollWidth: document.documentElement.scrollWidth,
        viewportWidth: window.innerWidth,
        pageHeight: document.documentElement.scrollHeight,
        charts: plots.filter((p) => p.querySelector("svg.main-svg")).length,
        widestChart: Math.max(0, ...plots.map((p) => p.getBoundingClientRect().width)),
        firstSection: first ? first.id : null,
        verdictText: first ? first.innerText.split("\n")[0] : null,
        online: navigator.onLine,
      };
    });
    summary.expectedCharts = expected;
    if (args.outDir) {
      const outDir = path.resolve(args.outDir);
      mkdirSync(outDir, { recursive: true });
      const box = await page.evaluate(() => {
        const chart = document.querySelector("#kestrel-chart-equity");
        const notices = document.querySelectorAll("main > .notice");
        const verdictBox = document.querySelector("#verdict");
        const lastTop = notices.length ? notices[notices.length - 1] : verdictBox;
        const r = lastTop.getBoundingClientRect();
        const caption = chart ? chart.nextElementSibling : null;
        const c = (caption || chart || lastTop).getBoundingClientRect();
        return { verdictBottom: r.bottom + window.scrollY, chartBottom: c.bottom + window.scrollY };
      });
      const verdict = path.join(outDir, "report_verdict.png");
      await page.screenshot({
        path: verdict,
        clip: { x: 0, y: 0, width: WIDTH, height: Math.ceil(box.verdictBottom + 12) },
        fullPage: true,
      });
      const mobile = path.join(outDir, "report_mobile.png");
      await page.screenshot({
        path: mobile,
        clip: { x: 0, y: 0, width: WIDTH, height: Math.ceil(box.chartBottom + 16) },
        fullPage: true,
        scale: "css",
      });
      shots.push(verdict, mobile);
    }
  } finally {
    await browser.close();
  }
  const failures = [];
  if (blocked.length) failures.push(`requests attempted: ${blocked.join(", ")}`);
  if (errors.length) failures.push(`errors: ${errors.join(" | ")}`);
  if (summary.charts !== summary.expectedCharts) {
    failures.push(`charts rendered ${summary.charts} of ${summary.expectedCharts}`);
  }
  if (summary.scrollWidth > summary.viewportWidth) {
    failures.push(`page scrolls sideways: ${summary.scrollWidth}px > ${summary.viewportWidth}px`);
  }
  if (summary.widestChart > summary.viewportWidth) {
    failures.push(`a chart is wider than the screen: ${summary.widestChart}px`);
  }
  const verdictFirst = summary.firstSection === "verdict";
  if (!verdictFirst || !/^Validation verdict/.test(summary.verdictText || "")) {
    failures.push(`verdict banner is not first: ${summary.firstSection} ${summary.verdictText}`);
  }
  const ok = failures.length === 0;
  const report = { ok, file, blocked, errors, failures, screenshots: shots, ...summary };
  console.log(JSON.stringify(report));
  return ok ? 0 : 1;
}

main().then(
  (code) => process.exit(code),
  (err) => {
    console.log(JSON.stringify({ ok: false, error: String(err && err.stack ? err.stack : err) }));
    process.exit(1);
  },
);
