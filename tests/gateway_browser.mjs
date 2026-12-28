// Browser path of the choice of the model gateway behind a reverse proxy of the operator's own,
// driven by tests/test_settings_scripts.py against the stand-in world with --own-proxy
// (tests/design_serve.py).
//
// Modules tab (/settings/modules): the confirmation shows with agentgateway picked only, is
// empty each time it shows, the button stays off until it is ticked, and the change sends it.
// The request is answered by a route in the browser. The page is also checked at the width of
// a phone and in the dark theme, and records the reports of the enforced policy and uncaught
// script errors.
//
// Usage: node tests/gateway_browser.mjs --base-url URL --storage-state FILE [--shots DIR]
// Prints a JSON report; exit 0 when every check holds, 1 otherwise, 2 on usage errors.
import { dirname, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const REPO = resolve(dirname(fileURLToPath(import.meta.url)), "..");

function usage(message) {
  process.stderr.write(`gateway-check: ${message}\n`);
  process.exit(2);
}

function parseArgs(argv) {
  const args = {};
  for (let i = 0; i < argv.length; i += 2) {
    const [flag, value] = [argv[i], argv[i + 1]];
    if (!["--base-url", "--storage-state", "--shots"].includes(flag) || value === undefined) {
      usage(`bad argument ${flag}`);
    }
    args[flag.slice(2).replace("-", "_")] = value;
  }
  if (!args.base_url || !args.storage_state) usage("address and storage state are required");
  if (!["127.0.0.1", "localhost"].includes(new URL(args.base_url).hostname)) usage("loopback only");
  return args;
}

// Runs in the page before its scripts: collects the reports of the enforced policy.
function collectReports() {
  window.__papaiaCsp = [];
  document.addEventListener("securitypolicyviolation", (event) => {
    window.__papaiaCsp.push(`${event.violatedDirective} ${event.blockedURI || "inline"}`);
  });
}

function state() {
  const block = document.getElementById("gateway-forwards");
  return {
    shown: !block.classList.contains("hidden"),
    ticked: document.getElementById("gateway-forwards-input").checked,
    off: document.querySelector("[data-gateway-go]").disabled,
  };
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const playwright = pathToFileURL(resolve(REPO, ".pk/node_modules/playwright-core/index.mjs"));
  const { chromium } = await import(playwright.href);
  const browser = await chromium.launch();
  const report = { checks: [], errors: [], violations: [] };
  const check = (name, ok, detail) => report.checks.push({ name, ok: Boolean(ok), detail });

  try {
    for (const [scheme, width] of [["light", 1280], ["dark", 375]]) {
      const context = await browser.newContext({
        storageState: args.storage_state,
        locale: "en-GB",
        reducedMotion: "reduce",
        colorScheme: scheme,
        viewport: { width, height: 900 },
      });
      const page = await context.newPage();
      page.on("pageerror", (error) => report.errors.push(String(error.message).split("\n")[0]));
      await page.addInitScript(collectReports);
      await page.goto(new URL("/settings/modules", args.base_url).href, { waitUntil: "networkidle" });
      const at = `${scheme} ${width}px`;
      const pick = (name) => page.click(`input[name="model-gateway"][value="${name}"]`);
      const tick = () => page.click("#gateway-forwards-input");

      let now = await page.evaluate(state);
      check(`${at}: nothing is asked before agentgateway is picked`,
        !now.shown && !now.ticked && now.off, now);
      await pick("agentgateway");
      now = await page.evaluate(state);
      check(`${at}: agentgateway shows the confirmation, empty, with the button off`,
        now.shown && !now.ticked && now.off, now);
      await tick();
      now = await page.evaluate(state);
      check(`${at}: the tick switches the button on`, now.ticked && !now.off, now);
      await pick("litellm");
      await pick("agentgateway");
      now = await page.evaluate(state);
      check(`${at}: the confirmation is empty again after another choice`,
        now.shown && !now.ticked && now.off, now);

      const overflow = await page.evaluate(() => {
        const block = document.getElementById("gateway-forwards");
        const root = document.documentElement;
        return { page: root.scrollWidth - root.clientWidth, block: block.scrollWidth - block.clientWidth };
      });
      check(`${at}: the confirmation fits the width`, overflow.page <= 0 && overflow.block <= 0, overflow);
      if (args.shots) {
        await page.locator("#model-gateway").screenshot({ path: resolve(args.shots, `gateway-${scheme}.png`) });
      }

      let sent = null;
      await page.route("**/api/v1/config/gateway", (route) => {
        sent = route.request().postDataJSON();
        route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ detail: "Another change is running." }) });
      });
      await tick();
      await page.click("[data-gateway-go]");
      await page.waitForFunction(() => document.querySelector('#pk-toasts > [role="alert"] > *'));
      check(`${at}: the change sends the confirmation`,
        sent && sent.gateway === "agentgateway" && sent.forwards_removed === true, sent);
      now = await page.evaluate(state);
      check(`${at}: after a refusal the tick and the button stay`, now.ticked && !now.off, now);

      // A reload starts empty again.
      await page.reload({ waitUntil: "networkidle" });
      now = await page.evaluate(state);
      check(`${at}: a reload starts without a tick`, !now.ticked, now);
      const found = await page.evaluate(() => window.__papaiaCsp || []);
      report.violations.push(...found.map((v) => `${at}: ${v}`));
      await context.close();
    }
  } catch (error) {
    check("the path ran to the end", false, String(error && error.stack ? error.stack : error));
  } finally {
    await browser.close();
  }
  process.stdout.write(`${JSON.stringify(report, null, 2)}\n`);
  const ok = report.checks.every((c) => c.ok) && !report.errors.length && !report.violations.length;
  process.exit(ok ? 0 : 1);
}

main();
