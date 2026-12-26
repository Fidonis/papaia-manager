// Browser path of the pages under "Memory" (memory*.html), driven by tests/test_memory_browser.py
// against the manager in the stand-in world (tests/design_serve.py --fresh-sign-in), signed in
// as Mira, who edits the memory of the company and of teams. Four eyes are on in that world.
//
// In both colour schemes: the counter, the preview and the choices of a new entry follow the
// typing, a refused text comes back with the focus on the summary of errors, whose link leads
// to the field; saving with the keyboard alone lands on the list with the focus on the notice;
// an own change cannot be confirmed, somebody else's can; a person is searched, named and
// removed. No page scrolls sideways at 320 px, also with the text spacing of WCAG 1.4.12, and
// none reports a violation of the content security policy or a script error. Once more without
// any script: the same forms work.
//
// Usage: node tests/memory_browser.mjs --base-url URL --storage-state FILE [--shots DIR]
// Prints a JSON report; exit 0 when every check holds, 1 otherwise, 2 on usage errors.
import { mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const REPO = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const TEAM = "/memory/scopes/00000001-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const RULE = `${TEAM}/entries/00000000-0000-4000-8000-000000000008`;
const PAGES = {
  overview: "/memory",
  inbox: "/memory/inbox",
  company: "/memory/scopes/company",
  team: TEAM,
  new: "/memory/scopes/company/new",
  edit: `${RULE}/edit`,
  history: `${RULE}/history`,
  withdraw: `${RULE}/withdraw`,
  editors: `${TEAM}/editors?q=a`,
};
// WCAG 1.4.12: a page has to bear the text spacing a reader sets.
const SPACING = "* { line-height: 1.5 !important; letter-spacing: 0.12em !important; word-spacing: 0.16em !important; } p { margin-bottom: 2em !important; }";

function usage(message) {
  process.stderr.write(`memory-check: ${message}\n`);
  process.exit(2);
}

function parseArgs(argv) {
  const args = {};
  for (let i = 0; i < argv.length; i += 2) {
    const [flag, value] = [argv[i], argv[i + 1]];
    if (!["--base-url", "--storage-state", "--shots"].includes(flag) || value === undefined) usage(`bad argument ${flag}`);
    args[flag.slice(2).replace("-", "_")] = value;
  }
  if (!args.base_url || !args.storage_state) usage("--base-url and --storage-state are required");
  if (!["127.0.0.1", "localhost"].includes(new URL(args.base_url).hostname)) usage("loopback only");
  return args;
}

function collectViolations() {
  window.__papaiaCsp = [];
  document.addEventListener("securitypolicyviolation", (event) => {
    window.__papaiaCsp.push({ directive: event.effectiveDirective, sample: event.sample });
  });
}

async function newContext(browser, args, options) {
  const context = await browser.newContext({
    storageState: args.storage_state, locale: "de-DE", reducedMotion: "reduce",
    viewport: { width: 1440, height: 900 }, ...options,
  });
  if (options.javaScriptEnabled !== false) await context.addInitScript(collectViolations);
  return context;
}

const url = (args, path) => new URL(path, args.base_url).href;
const focusIn = (page, selector) => page.evaluate((s) => Boolean(document.activeElement && document.activeElement.closest(s)), selector);

async function runScheme(browser, args, scheme, report) {
  const check = (name, ok, detail) => report.checks.push({ name: `${scheme}: ${name}`, ok: Boolean(ok), detail });
  const context = await newContext(browser, args, { colorScheme: scheme });
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", (error) => errors.push(String(error.message).split("\n")[0]));
  const violations = [];
  const go = async (path) => {
    violations.push(...(await page.evaluate(() => (window.__papaiaCsp || []).splice(0)).catch(() => [])));
    await page.goto(url(args, path), { waitUntil: "load" });
  };

  // Every page, wide and narrow.
  for (const [name, path] of Object.entries(PAGES)) {
    await go(path);
    for (const width of [1440, 320]) {
      await page.setViewportSize({ width, height: 900 });
      const over = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      check(`${name}: no sideways scrolling at ${width} px`, over <= 0, over);
      if (args.shots) {
        mkdirSync(args.shots, { recursive: true });
        await page.screenshot({ path: resolve(args.shots, `${name}-${width}-${scheme}.png`), fullPage: true });
      }
    }
    await page.evaluate((css) => { const s = new CSSStyleSheet(); s.replaceSync(css); document.adoptedStyleSheets = [s]; }, SPACING);
    const spaced = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    check(`${name}: bears wider text spacing at 320 px`, spaced <= 0, spaced);
    await page.setViewportSize({ width: 1440, height: 900 });
  }

  // A new entry with the keyboard alone.
  await go("/memory/scopes/company/new");
  await page.locator("#text").focus();
  await page.keyboard.type("Die Diagnose [steht] fest.");
  check("the counter follows the typing", (await page.locator("#memory-count").textContent()) === "Noch 474 Zeichen", await page.locator("#memory-count").textContent());
  await page.keyboard.press("Tab");
  await page.keyboard.press("ArrowUp");
  const line = await page.locator("#memory-preview code").textContent();
  check("the preview shows the line of the model", line === "- (organisation, binding) Die Diagnose (steht) fest.", line);
  await page.keyboard.press("Tab");
  await page.keyboard.press("Tab");
  await page.keyboard.press("Enter");
  await page.locator("#memory-errors").waitFor();
  check("a refused text: the focus is on the summary of errors", await focusIn(page, "#memory-errors"));
  check("a refused text: what was typed is still there", (await page.locator("#text").inputValue()) === "Die Diagnose [steht] fest."
    && await page.locator('input[name="group"][value="binding"]').isChecked());
  await page.locator("#memory-errors a").press("Enter");
  check("the link of the error leads to the field", await page.evaluate(() => document.activeElement.id) === "text");
  const text = `Neue Regel ${scheme}.`;
  await page.locator("#text").fill(text);
  await page.locator('#memory-form button[type="submit"]').press("Enter");
  await page.locator("#memory-notice").waitFor();
  check("after saving the focus is on the notice", await focusIn(page, "#memory-notice"));
  const own = page.locator("article", { hasText: text });
  check("an own change says why it cannot be confirmed", (await own.locator('button[type="submit"]').count()) === 0
    && (await own.textContent()).includes("Diese Änderung stammt von Ihnen"));

  // Typed text is not lost without a question.
  await go("/memory/scopes/company/new");
  await page.locator("#text").pressSequentially("Halb fertig");
  let asked = null;
  page.once("dialog", (dialog) => { asked = dialog.type(); dialog.dismiss(); });
  await page.locator("#memory-form a.pk-btn").click();
  await page.waitForTimeout(200);
  check("leaving with typed text asks first", asked === "beforeunload" && page.url().endsWith("/new"), asked);
  await page.locator("#text").fill("");

  // Name somebody, and take the right away again.
  await go(`${TEAM}/editors`);
  await page.locator("#memory-search").fill("anna");
  await page.locator("#memory-search").press("Enter");
  await page.locator(`form[action="${TEAM}/editors/add"] button`).click();
  await page.locator("#memory-notice").waitFor();
  const named = page.locator("#memory-named-list li", { hasText: "Anna" });
  check("a person is named", (await named.count()) === 1);
  await named.locator("button").click();
  await page.locator("#memory-notice").waitFor();
  check("and removed", (await page.locator("#memory-named-list li", { hasText: "Anna" }).count()) === 0);

  violations.push(...(await page.evaluate(() => window.__papaiaCsp.splice(0))));
  check("no report of the content security policy", violations.length === 0, violations);
  check("no script error", errors.length === 0, errors);
  await context.close();
}

// Without any script the forms still work: decide on somebody else's change, save a new entry.
async function runWithoutScript(browser, args, report) {
  const check = (name, ok, detail) => report.checks.push({ name: `no script: ${name}`, ok: Boolean(ok), detail });
  const context = await newContext(browser, args, { javaScriptEnabled: false });
  const page = await context.newPage();
  await page.goto(url(args, "/memory/inbox"));
  const change = page.locator("article", { hasText: "höflich" });
  await change.locator('button[type="submit"]').click();
  check("a change is confirmed", (await page.locator("#memory-notice").textContent()).includes("bestätigt")
    && (await page.locator("article", { hasText: "höflich" }).count()) === 0);
  await page.goto(url(args, "/memory/scopes/company/new"));
  await page.locator("#text").fill("Ohne Skript.");
  await page.locator('#memory-form button[type="submit"]').click();
  check("an entry is saved", (await page.locator("#memory-notice").count()) === 1);
  await context.close();
}

const args = parseArgs(process.argv.slice(2));
const { chromium } = await import(pathToFileURL(resolve(REPO, ".pk/node_modules/playwright-core/index.mjs")).href);
const browser = await chromium.launch();
const report = { format: "papaia.memory-check/1", checks: [] };
try {
  for (const scheme of ["light", "dark"]) await runScheme(browser, args, scheme, report);
  await runWithoutScript(browser, args, report);
} finally {
  await browser.close();
}
process.stdout.write(`${JSON.stringify(report, null, 2)}\n`);
process.exit(report.checks.every((c) => c.ok) ? 0 : 1);
