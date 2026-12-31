// Browser path of the ingest pages on the CSP build of Alpine (T-UI-03), run by
// tests/test_ingest_browser.py against tests/design_serve.py --with-ingest.
//
// In Chromium (playwright-core of .pk/), in one colour scheme: list and filter the jobs, disable
// and enable one, start a run and abort it, filter the runs and delete runs of a job, switch the
// tabs of a job, delete a job, remove a leftover, save the defaults of the job file and check
// the file, and see the panel of a list that cannot be loaded; then, in the job editor, create a
// job and edit one (with the dialog that asks before unsaved changes are left), store a
// credential from the editor, and on the Credentials page store, replace and delete one and see
// the panel of a list that cannot be loaded. The pages, their partials and the
// manager's API are the real ones; behind them answers the fake ingester of the page tests. Every
// step is checked, and the run fails on any report of the policy, refused Alpine expression or
// script error on any page it opened. With --shots DIR it first renders each page of the group
// at 1440 and 390 pixels into DIR.
//
// Usage (from the repository root):
//   node tests/ingest_browser.mjs --base-url URL --storage-state FILE --scheme light|dark
//     --report FILE [--shots DIR]
// Exit: 0 every step passed, 1 a step or the policy failed, 2 usage.
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const REPO = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const STEP_MS = 10000;
const FLAGS = ["--base-url", "--storage-state", "--scheme", "--report", "--shots"];

function usage(message) {
  process.stderr.write(`ingest-browser: ${message}\n`);
  process.exit(2);
}

function parseArgs(argv) {
  const args = {};
  for (let i = 0; i < argv.length; i += 2) {
    const [flag, value] = [argv[i], argv[i + 1]];
    if (!FLAGS.includes(flag) || value === undefined) usage(`bad argument ${flag}`);
    args[flag.slice(2).replace("-", "_")] = value;
  }
  if (!args.base_url || !args.storage_state || !args.report) {
    usage("--base-url, --storage-state and --report are required");
  }
  if (!["light", "dark"].includes(args.scheme)) usage("--scheme must be light or dark");
  if (!["127.0.0.1", "localhost"].includes(new URL(args.base_url).hostname)) {
    usage("the base URL must be the loopback");
  }
  return args;
}

// In every document: reports of the policy go to the test through a binding, so they survive
// the navigations of the walk.
function collectViolations() {
  document.addEventListener("securitypolicyviolation", (event) => {
    window.__ingestReport({ page: location.pathname, directive: event.effectiveDirective, sample: event.sample });
  });
}

function check(condition, message) {
  if (!condition) throw new Error(message);
}

async function toast(page, text) {
  await page.locator("#pk-toasts").getByText(text).first().waitFor({ timeout: STEP_MS });
}

async function open(page, base, path) {
  await page.goto(new URL(path, base).href, { waitUntil: "networkidle" });
  const converted = await page.locator('meta[name="papaia-csp"][content="strict"]').count();
  check(converted === 1, `${path} is not marked converted`);
  check(await page.evaluate(() => Boolean(window.Alpine)), `Alpine did not start on ${path}`);
}

// The row of a job in the list, and its kebab menu opened.
function jobRow(page, id) {
  return page.locator(`#ingest-list tr[data-group]`, { has: page.locator(`a[href="/ingest/jobs/${id}"]`) });
}

async function openRowMenu(page, id) {
  await jobRow(page, id).locator('.dropdown [role="button"]').focus();
}

async function visibleRows(page) {
  return page.locator("#ingest-list tr[data-group]").evaluateAll((rows) =>
    rows.filter((row) => row.style.display !== "none").length);
}

async function walk(page, base, sent, steps) {
  const step = async (name, run) => {
    await run();
    steps.push(name);
  };
  page.on("request", (request) => {
    if (request.method() === "POST" && /\/api\/v1\/rag\/ingest\/jobs\/[^/]+\/run$/.test(request.url())) {
      sent.run = request.postDataJSON();
    }
  });

  await step("list and filter the jobs", async () => {
    await open(page, base, "/ingest/jobs");
    await page.locator("#ingest-list tr[data-group]").nth(2).waitFor({ timeout: STEP_MS });
    check(await visibleRows(page) === 3, "the list does not show three jobs");
    await page.fill("#ingest-search", "hand");
    check(await visibleRows(page) === 1, "the search does not narrow the list");
    await page.fill("#ingest-search", "nothing-like-this");
    await page.locator("#ingest-none").waitFor({ state: "visible", timeout: STEP_MS });
    await page.fill("#ingest-search", "");
    await page.locator('[data-chip="disabled"]').click();
    check(await visibleRows(page) === 1, "the chip does not narrow the list");
    check(await page.locator('[data-chip="disabled"].btn-active').count() === 1, "the chip is not marked");
    await page.locator('[data-chip="all"]').click();
    check(await visibleRows(page) === 3, "All does not show every job");
    check(await page.locator("#ingest-none").isHidden(), "No job matches stays shown");
  });

  await step("disable and enable a job", async () => {
    await openRowMenu(page, "handbook");
    await jobRow(page, "handbook").locator('[data-ingest-action="disable"]').click();
    await toast(page, /Job handbook disabled/);
    await jobRow(page, "handbook").locator('[data-ingest-action="enable"]').waitFor({ state: "attached", timeout: STEP_MS });
    await openRowMenu(page, "handbook");
    await jobRow(page, "handbook").locator('[data-ingest-action="enable"]').click();
    await toast(page, /Job handbook enabled/);
    await jobRow(page, "handbook").locator('[data-ingest-action="disable"]').waitFor({ state: "attached", timeout: STEP_MS });
  });

  await step("start a run and abort it", async () => {
    await jobRow(page, "handbook").locator("button.btn-success").click();
    const dialog = page.locator("#ingest-run[open]");
    await dialog.waitFor({ timeout: STEP_MS });
    await dialog.getByText("Run handbook").waitFor({ timeout: STEP_MS });
    check((await page.locator("#ingest-run-mode option").first().textContent()).startsWith("As the job is set up: "),
      "the first mode does not name the job's own");
    await dialog.getByRole("button", { name: "More options" }).click();
    await dialog.getByText("Keep files that disappeared from the source").waitFor({ timeout: STEP_MS });
    await dialog.getByRole("button", { name: "Start run" }).click();
    await page.waitForURL(/\/ingest\/runs\/[0-9a-f-]+$/, { timeout: STEP_MS });
    check(JSON.stringify(sent.run) === JSON.stringify({
      dry_run: false, skip_sync: false, delete_vanished: true, confirm_rebuild: false, confirm_collection: false,
    }),
      `run request body ${JSON.stringify(sent.run)}`);
    await open(page, base, new URL(page.url()).pathname);
    const abort = page.locator('[data-ingest-action="abort"]');
    await abort.waitFor({ timeout: STEP_MS });
    await abort.click();
    await toast(page, "Abort requested. The run stops after the file it is working on.");
    await abort.waitFor({ state: "detached", timeout: STEP_MS });
  });

  await step("filter the runs and delete those of a job", async () => {
    await open(page, base, "/ingest/runs");
    await page.locator("#ingest-run-rows tbody tr").nth(1).waitFor({ timeout: STEP_MS });
    await page.selectOption("#runs-job", "handbook");
    await page.waitForURL(/\/ingest\/runs\?job=handbook$/, { timeout: STEP_MS });
    await page.getByRole("button", { name: "More actions for the runs" }).focus();
    await page.locator('[data-ingest-action="delete-runs"]').click();
    const dialog = page.locator("#ingest-delete-runs[open]");
    await dialog.waitFor({ timeout: STEP_MS });
    check(await page.inputValue("#ingest-delete-runs-job") === "handbook", "the dialog does not take the filtered job");
    await dialog.getByText("2 runs (3 log lines) will be deleted.").waitFor({ timeout: STEP_MS });
    await page.fill("#ingest-delete-runs-typed", "handbook");
    await dialog.getByRole("button", { name: "Delete 2 runs" }).click();
    await toast(page, "2 runs of handbook deleted");
    await page.getByText("No runs", { exact: true }).waitFor({ timeout: STEP_MS });
  });

  await step("switch the tabs of a job", async () => {
    await open(page, base, "/ingest/jobs/handbook");
    await page.getByText("What it does").waitFor({ timeout: STEP_MS });
    for (const [tab, text] of [["runs", "No runs"], ["files", "Files this job tracks"], ["overview", "What it does"]]) {
      await page.locator(`#job-tabs [data-tab="${tab}"]`).click();
      await page.locator("#job-tab").getByText(text, { exact: true }).waitFor({ timeout: STEP_MS });
      check(await page.locator(`#job-tabs [data-tab="${tab}"]`).getAttribute("aria-selected") === "true",
        `the ${tab} tab is not selected`);
      check(new URL(page.url()).hash === `#${tab}`, `the address does not name the ${tab} tab`);
    }
  });

  await step("approve, reject, block and unblock documents", async () => {
    await open(page, base, "/ingest/jobs/handbook");
    await page.locator('#job-tabs [data-tab="quality"]').click();
    const waiting = page.locator("#quality-waiting");
    const row = (part, name) => page.locator(`#quality-${part} tr`, { has: page.getByText(name) });
    await row("flagged", "damaged.pdf").getByText("Unreadable text").waitFor({ timeout: STEP_MS });

    await row("waiting", "draft-a.pdf").getByRole("checkbox").check();
    await waiting.getByText("1 document selected").waitFor({ timeout: STEP_MS });
    await waiting.getByRole("button", { name: "Approve selected" }).click();
    await toast(page, /1 document approved/);
    await row("waiting", "draft-a.pdf").getByText("Approved, waits for the next run")
      .waitFor({ state: "visible", timeout: STEP_MS });
    check(await row("waiting", "draft-b.pdf").getByText("Approved, waits for the next run").isHidden(),
      "a document nobody approved is marked");

    await row("waiting", "draft-b.pdf").getByRole("button", { name: "Reject…" }).click();
    const dialog = page.locator("#ingest-curate[open]");
    await dialog.getByText("Reject 1 document?").waitFor({ timeout: STEP_MS });
    await page.fill("#ingest-curate-reason", "<b>draft</b>");
    await dialog.getByRole("button", { name: "Reject", exact: true }).click();
    await toast(page, "1 document rejected and blocked");
    await row("blocked", "draft-b.pdf").getByText("<b>draft</b>").waitFor({ timeout: STEP_MS });

    await page.locator('#job-tabs [data-tab="files"]').click();
    const file = page.locator("#files-table tr", { has: page.getByText("rules.md") });
    await file.locator(".dropdown [role=button]").click();
    await file.getByRole("button", { name: "Remove from the index…" }).click();
    await dialog.getByText("Remove 1 document from the index?").waitFor({ timeout: STEP_MS });
    await dialog.getByRole("button", { name: "Remove and keep out", exact: true }).click();
    await toast(page, "1 document blocked");
    await file.waitFor({ state: "detached", timeout: STEP_MS });

    await page.locator('#job-tabs [data-tab="quality"]').click();
    await row("blocked", "rules.md").getByRole("button", { name: "Allow again" }).click();
    await toast(page, /Document allowed again/);
    await row("blocked", "rules.md").waitFor({ state: "detached", timeout: STEP_MS });
  });

  await step("block a file and a folder of a collection", async () => {
    await open(page, base, "/collections/kb/files");
    const tree = page.locator('[data-tree-job="archive"][data-tree-search]');
    const button = (name) => tree.getByRole("button", { name: name, exact: true });
    const folder = (name) => tree.locator("button[aria-expanded]", { hasText: name });
    const dialog = page.locator("#ingest-curate[open]");
    await folder("Minutes").getByText("3 files").waitFor({ timeout: STEP_MS });
    await folder("Minutes").click();
    await folder("2024").click();
    await button("Remove january.pdf from the index").click();
    await dialog.getByText("Minutes/2024/january.pdf").waitFor({ timeout: STEP_MS });
    await dialog.getByRole("button", { name: "Remove and keep out", exact: true }).click();
    await toast(page, "1 document blocked");
    // Only the level of the file is read again: the folders above stay open.
    await button("Allow january.pdf again").waitFor({ state: "visible", timeout: STEP_MS });
    await button("Allow january.pdf again").click();
    await toast(page, /Document allowed again/);

    await button("Remove 2025 from the index").click();
    await dialog.getByText("Remove this folder from the index?").waitFor({ timeout: STEP_MS });
    await dialog.getByRole("button", { name: "Remove and keep out", exact: true }).click();
    await toast(page, "Folder blocked, 1 document removed from the index");
    await button("Allow 2025 again").waitFor({ state: "visible", timeout: STEP_MS });
    await folder("2025").click();
    await tree.getByText("Blocked with its folder").waitFor({ timeout: STEP_MS });
    await button("Allow 2025 again").click();
    await toast(page, /Folder allowed again/);
    await button("Allow 2025 again").waitFor({ state: "detached", timeout: STEP_MS });

    const search = page.locator('section', { has: tree }).getByRole("searchbox");
    await search.fill("lease");
    await tree.getByText("Contracts/lease.pdf").waitFor({ timeout: STEP_MS });
    await search.fill("");
    await folder("Contracts").waitFor({ timeout: STEP_MS });
  });

  await step("delete a job", async () => {
    await open(page, base, "/ingest/jobs");
    await jobRow(page, "archive").waitFor({ timeout: STEP_MS });
    await openRowMenu(page, "archive");
    await jobRow(page, "archive").getByText("Delete", { exact: true }).click();
    const dialog = page.locator("#ingest-delete[open]");
    await dialog.waitFor({ timeout: STEP_MS });
    await dialog.getByText("Delete archive?").waitFor({ timeout: STEP_MS });
    await dialog.getByText("The job has no finished runs.").waitFor({ timeout: STEP_MS });
    await dialog.getByRole("button", { name: "Delete", exact: true }).click();
    await toast(page, "Job archive deleted");
    await page.locator("#ingest-list tr[data-group]").nth(1).waitFor({ timeout: STEP_MS });
    check(await jobRow(page, "archive").count() === 0, "the deleted job is still listed");
  });

  await step("remove a leftover", async () => {
    await open(page, base, "/ingest/orphans");
    await page.getByRole("button", { name: "Remove", exact: true }).first().click();
    const dialog = page.locator("#orphan-delete[open]");
    await dialog.waitFor({ timeout: STEP_MS });
    await dialog.getByText("Remove what retired left?").waitFor({ timeout: STEP_MS });
    await dialog.getByText("This deletes its points (1,200) from kb").waitFor({ timeout: STEP_MS });
    const remove = dialog.getByRole("button", { name: "Remove", exact: true });
    check(await remove.isDisabled(), "Remove is offered before the id is typed");
    await page.fill("#orphan-typed", "retired");
    await remove.click();
    await toast(page, "Removed 1200 points and 2 records of retired");
    await page.getByText("Nothing is left over").waitFor({ timeout: STEP_MS });
  });

  await step("save the defaults and check the file", async () => {
    await open(page, base, "/ingest/catalog");
    await page.fill("#catalog-embedding-model", "bge-m3");
    await page.getByRole("button", { name: "Save defaults" }).click();
    await toast(page, /Defaults saved/);
    await page.getByRole("button", { name: "Check", exact: true }).click();
    await page.getByText("This would load.").waitFor({ timeout: STEP_MS });
  });

  await step("a list that cannot be loaded says why", async () => {
    await page.route("**/partials/ingest/orphans", (route) =>
      route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ detail: "<b>down</b>" }) }));
    await open(page, base, "/ingest/orphans");
    await page.getByText("Leftovers are not available").waitFor({ timeout: STEP_MS });
    await page.locator("#orphan-list [data-reason]").getByText("<b>down</b>").waitFor({ timeout: STEP_MS });
    await page.unroute("**/partials/ingest/orphans");
  });

  await step("create a job in the editor", async () => {
    await open(page, base, "/ingest/new");
    await page.fill("#field-id", "fresh");
    await page.locator("#field-id").blur();
    check(await page.inputValue("#field-source-label") === "fresh", "the label does not follow the id");
    await page.getByPlaceholder("/data/local/handbook").fill("/data/local/fresh");
    await page.fill("#field-target-collection", "kb");
    await page.fill("#field-embedding-model", "nomic-embed-text");
    await page.getByRole("tab", { name: "Daily" }).click();
    await page.locator("#schedule-daily-time").waitFor({ state: "visible", timeout: STEP_MS });
    await page.fill("#schedule-daily-time", "02:30");
    await page.getByText(/^Next: /).waitFor({ timeout: STEP_MS });
    await page.locator('[data-ingest-editor-action="save"]').click();
    // The page goes to the saved job; the toast of the save goes with the page it was shown on.
    await page.waitForURL(/\/ingest\/jobs\/fresh$/, { timeout: STEP_MS });
    await page.getByText("What it does").waitFor({ timeout: STEP_MS });
  });

  await step("edit a job and keep the changes when a link would leave", async () => {
    await open(page, base, "/ingest/jobs/handbook/edit");
    check(await page.inputValue("#field-id") === "handbook", "the editor does not start from the job");
    await page.fill("#field-description", "The staff handbook, revised");
    await page.locator("header, .pk-content").getByRole("link", { name: "Cancel" }).first().click();
    const leave = page.locator("#leave-editor[open]");
    await leave.waitFor({ timeout: STEP_MS });
    await leave.getByRole("button", { name: "Keep editing" }).click();
    await leave.waitFor({ state: "detached", timeout: STEP_MS });
    check(new URL(page.url()).pathname === "/ingest/jobs/handbook/edit", "the page left with unsaved changes");
    await page.locator("#job-editor").getByRole("button", { name: "Save", exact: true }).click();
    await page.waitForURL(/\/ingest\/jobs\/handbook$/, { timeout: STEP_MS });
    await open(page, base, "/ingest/jobs/handbook/edit");
    check(await page.inputValue("#field-description") === "The staff handbook, revised", "the change was not saved");
  });

  await step("store a credential from the editor", async () => {
    await open(page, base, "/ingest/new");
    await page.locator("#job-editor").getByRole("button", { name: /^WebDAV/ }).click();
    await page.getByRole("button", { name: "Advanced options" }).click();
    await page.locator("#field-source-rclone-flags").waitFor({ state: "visible", timeout: STEP_MS });
    await page.getByRole("button", { name: "Hide advanced options" }).click();
    await page.locator("#field-source-rclone-flags").waitFor({ state: "hidden", timeout: STEP_MS });
    await page.getByRole("button", { name: "New…" }).click();
    const dialog = page.locator("#ingest-credential[open]");
    await dialog.waitFor({ timeout: STEP_MS });
    await dialog.getByText("New credential", { exact: true }).waitFor({ timeout: STEP_MS });
    await page.fill("#credential-name", "DAV");
    await page.fill("#credential-value", "synthetic-value");
    await dialog.getByRole("button", { name: "Store" }).click();
    await toast(page, "Credential QI_SECRET_DAV stored");
    await dialog.waitFor({ state: "detached", timeout: STEP_MS });
    check(await page.locator('select[aria-label="Password"]').inputValue() === "QI_SECRET_DAV",
      "the stored credential is not chosen");
    check(await page.inputValue("#credential-value") === "", "the value stays in the page");
  });

  await step("store, replace and delete a credential", async () => {
    await open(page, base, "/ingest/secrets");
    await page.locator("#secret-list").getByText("QI_SECRET_DAV", { exact: true }).waitFor({ timeout: STEP_MS });
    await page.locator('[data-ingest-editor-action="credential-new"]').click();
    const dialog = page.locator("#ingest-credential[open]");
    await dialog.waitFor({ timeout: STEP_MS });
    await page.fill("#credential-name", "S3_KEY");
    await page.fill("#credential-value", "synthetic-key");
    await dialog.getByRole("button", { name: "Store" }).click();
    await toast(page, "Credential QI_SECRET_S3_KEY stored");
    const row = page.locator("#secret-list tr", { has: page.getByText("QI_SECRET_S3_KEY", { exact: true }) });
    await row.waitFor({ timeout: STEP_MS });
    await row.getByRole("button", { name: "Replace" }).click();
    await dialog.waitFor({ timeout: STEP_MS });
    await dialog.getByText("Replace the value", { exact: true }).waitFor({ timeout: STEP_MS });
    check(await page.inputValue("#credential-name") === "S3_KEY", "Replace does not keep the name");
    await dialog.getByRole("button", { name: "Several lines (key, JSON)" }).click();
    await page.fill("#credential-value-multi", "synthetic\nkey");
    // Mark the list on the page, to know when the one reloaded after the store has replaced it.
    await page.locator("#secret-list table").evaluate((table) => table.setAttribute("data-before-store", ""));
    await dialog.getByRole("button", { name: "Store" }).click();
    await toast(page, "Credential QI_SECRET_S3_KEY stored");
    await dialog.waitFor({ state: "detached", timeout: STEP_MS });
    // The list reloads after a store; open the row menu of the list that came back.
    await page.locator("#secret-list table:not([data-before-store])").waitFor({ timeout: STEP_MS });
    await page.waitForLoadState("networkidle");
    await row.locator('.dropdown [role="button"]').focus();
    await row.getByText("Delete", { exact: true }).click();
    const remove = page.locator("#ingest-credential-delete[open]");
    await remove.waitFor({ timeout: STEP_MS });
    await remove.getByText("Delete QI_SECRET_S3_KEY?").waitFor({ timeout: STEP_MS });
    await remove.getByRole("button", { name: "Delete", exact: true }).click();
    await toast(page, "Credential QI_SECRET_S3_KEY deleted");
    await row.waitFor({ state: "detached", timeout: STEP_MS });
  });

  await step("a credentials list that cannot be loaded says why", async () => {
    await page.route("**/partials/ingest/secrets", (route) =>
      route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ detail: "<b>locked</b>" }) }));
    await open(page, base, "/ingest/secrets");
    await page.getByText("Credentials are not available").waitFor({ timeout: STEP_MS });
    await page.locator("#secret-list [data-reason]").getByText("<b>locked</b>").waitFor({ timeout: STEP_MS });
    await page.unroute("**/partials/ingest/secrets");
  });
}

// The pages of the group, as they are before the walk changes anything.
const SHOTS = [
  ["jobs", "/ingest/jobs", "#ingest-list tr[data-group]"],
  ["job", "/ingest/jobs/handbook", "#job-tab dl"],
  ["runs", "/ingest/runs", "#ingest-run-rows"],
  ["orphans", "/ingest/orphans", "#orphan-list table"],
  ["catalog", "/ingest/catalog", "#catalog-embedding-model"],
  ["editor", "/ingest/jobs/handbook/edit", "#field-id"],
  ["secrets", "/ingest/secrets", "#secret-list .alert-info"],
  ["collection-files", "/collections/kb/files", "button[aria-expanded]"],
];

async function shots(browser, args) {
  mkdirSync(args.shots, { recursive: true });
  for (const width of [1440, 390]) {
    const context = await browser.newContext({
      storageState: args.storage_state,
      colorScheme: args.scheme,
      viewport: { width, height: 900 },
    });
    const page = await context.newPage();
    for (const [name, path, ready] of SHOTS) {
      await page.goto(new URL(path, args.base_url).href, { waitUntil: "networkidle" });
      await page.locator(ready).first().waitFor({ timeout: STEP_MS });
      await page.screenshot({ path: resolve(args.shots, `${name}-${width}-${args.scheme}.png`), fullPage: true });
    }
    if (width === 1440) {
      await page.goto(new URL("/ingest/jobs", args.base_url).href, { waitUntil: "networkidle" });
      await jobRow(page, "handbook").locator("button.btn-success").click();
      await page.locator("#ingest-run[open]").waitFor({ timeout: STEP_MS });
      await page.locator("#ingest-run .modal-box").getByText("Run handbook").waitFor({ timeout: STEP_MS });
      // The modal fades in.
      await page.waitForTimeout(500);
      await page.screenshot({ path: resolve(args.shots, `run-dialog-${width}-${args.scheme}.png`) });
      await page.goto(new URL("/ingest/secrets", args.base_url).href, { waitUntil: "networkidle" });
      await page.locator('[data-ingest-editor-action="credential-new"]').click();
      await page.locator("#ingest-credential[open]").waitFor({ timeout: STEP_MS });
      await page.waitForTimeout(500);
      await page.screenshot({ path: resolve(args.shots, `credential-dialog-${width}-${args.scheme}.png`) });
    }
    await context.close();
  }
}

async function run(browser, args) {
  const context = await browser.newContext({
    storageState: args.storage_state,
    colorScheme: args.scheme,
    viewport: { width: 1440, height: 900 },
  });
  const violations = [];
  await context.exposeBinding("__ingestReport", (_source, report) => violations.push(report));
  await context.addInitScript(collectViolations);
  const page = await context.newPage();
  const alpine = [];
  const errors = [];
  page.on("console", (message) => {
    const text = message.text();
    if (text.startsWith("Alpine Expression Error") || text.startsWith("Alpine Warning")) alpine.push(text.split("\n")[0]);
  });
  page.on("pageerror", (error) => errors.push(String(error.message).split("\n")[0]));
  // The browser's own prompt before an edited editor is left by navigation: leave.
  page.on("dialog", (dialog) => dialog.accept());
  const sent = {};
  const steps = [];
  let failure = null;
  try {
    await walk(page, args.base_url, sent, steps);
  } catch (error) {
    failure = String(error.message || error).split("\n").slice(0, 3).join(" | ");
  }
  await context.close();
  return { scheme: args.scheme, steps, failure, violations, alpine, errors, sent };
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const playwright = pathToFileURL(resolve(REPO, ".pk/node_modules/playwright-core/index.mjs"));
  const { chromium } = await import(playwright.href);
  const browser = await chromium.launch();
  let result;
  try {
    if (args.shots) await shots(browser, args);
    result = await run(browser, args);
  } finally {
    await browser.close();
  }
  writeFileSync(args.report, JSON.stringify(result, null, 2) + "\n");
  const clean = !result.failure && !result.violations.length && !result.alpine.length && !result.errors.length;
  process.stdout.write(`${result.scheme}: ${result.steps.length} steps${clean ? ", clean" : ""}\n`);
  if (clean) return 0;
  if (result.failure) process.stderr.write(`  failed after "${result.steps.at(-1) || "load"}": ${result.failure}\n`);
  for (const v of result.violations) process.stderr.write(`  policy: ${v.page} ${v.directive} ${v.sample || ""}\n`);
  for (const a of result.alpine) process.stderr.write(`  alpine: ${a}\n`);
  for (const e of result.errors) process.stderr.write(`  error: ${e}\n`);
  return 1;
}

main().then(
  (code) => process.exit(code),
  (error) => {
    process.stderr.write(`ingest-browser: ${error.stack || error}\n`);
    process.exit(2);
  },
);
