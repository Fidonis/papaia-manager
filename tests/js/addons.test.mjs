// The add-on pages (pages/addons.js): the component behind the add-on verbs, the install form,
// the maintenance actions, the rollback and the configuration editor, and the header's
// "Refresh catalogs". Stand-ins replace the shared actions, htmx and the dialogs.
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  addonControls,
  catalogRefresh,
  configEnv,
  inputChanged,
  installEnv,
  refreshAllCatalogs,
} from "../../src/app/static/js/pages/addons.js";

const input = (dataset, value) => ({ dataset, value });

function dialog() {
  return { opened: 0, closed: 0, showModal() { this.opened += 1; }, close() { this.closed += 1; } };
}

const NAMES = {
  hash: "sha256:" + "a".repeat(64), confirmation_required: true, refusals: [], images: ["web: x/y:1"],
};

// `planned` is what install-plan answers, `refusal` the body of a refused install or plan,
// `offers` the answers to the questions about realm roles, one per question.
function setup({ ok = true, confirmAnswer = true, win = null, planned = { supported: false }, refusal = null, offers = [] } = {}) {
  const calls = [];
  const swaps = [];
  const polls = [];
  const verb = (label) => (...args) => {
    calls.push([label, ...args]);
    return Promise.resolve(ok);
  };
  const failure = { status: 409, body: refusal, network: false };
  const redraw = (label) => (...args) => {
    calls.push([label, ...args.filter((a) => typeof a !== "function")]);
    const onRefused = args.find((a) => typeof a === "function");
    if (!ok && onRefused) onRefused(failure);
    return Promise.resolve(ok);
  };
  const actions = {
    ragRequest: (...args) => {
      calls.push(["ragRequest", ...args]);
      return Promise.resolve(offers.shift());
    },
    addonAction: redraw("addonAction"),
    galleryAction: redraw("galleryAction"),
    send: (...args) => {
      calls.push(["send", ...args]);
      return Promise.resolve(planned
        ? { ok: true, response: { json: () => Promise.resolve(planned) } }
        : { ok: false, failure });
    },
    addonMaintenanceAction: verb("addonMaintenanceAction"),
    addonPost: (...args) => {
      calls.push(["addonPost", ...args]);
      return Promise.resolve(ok ? { job_id: "job-1" } : null);
    },
    pollJob: (id, done) => {
      polls.push(id);
      done({ id, status: "succeeded" });
    },
  };
  const htmx = () => ({ ajax: (...args) => swaps.push(args) });
  const asked = [];
  const component = addonControls({
    actions,
    htmx,
    win,
    describe: () => ({ what: "Something changed meanwhile.", todo: "Reload." }),
    confirm: (text) => {
      asked.push(text);
      return confirmAnswer;
    },
  });
  component.$refs = {
    installModal: dialog(),
    removeModal: dialog(),
    uninstallModal: dialog(),
    rollbackModal: dialog(),
    saveConfigModal: dialog(),
  };
  return { component, calls, swaps, polls, asked };
}

test("the install form sends a field only when it says something", () => {
  const env = installEnv([
    input({ envKey: "URL", example: "https://x" }, " https://x "),
    input({ envKey: "NAME", example: "demo" }, "other"),
    input({ envKey: "TOKEN", omitIfEmpty: "1" }, ""),
    input({ envKey: "KEY", omitIfEmpty: "1" }, "s3"),
  ]);
  assert.deepEqual(env, { NAME: "other", KEY: "s3" });
});

test("the editor keeps a blank secret and sends a cleared field that had a value", () => {
  const env = configEnv([
    input({ envKey: "TOKEN", isSecret: "1", initial: "" }, ""),
    input({ envKey: "URL", isSecret: "", initial: "https://a" }, ""),
    input({ envKey: "NEW", isSecret: "", initial: "" }, ""),
    input({ envKey: "PORT", isSecret: "", initial: "80" }, "81"),
  ]);
  assert.deepEqual(env, { URL: "", PORT: "81" });
  assert.equal(inputChanged(input({ isSecret: "1" }, "  ")), false);
  assert.equal(inputChanged(input({ isSecret: "1" }, "x")), true);
  assert.equal(inputChanged(input({ isSecret: "", initial: "a" }, "a")), false);
  assert.equal(inputChanged(input({ isSecret: "" }, "a")), true);
});

test("a verb runs through the action of its view and stays locked on success", async () => {
  const { component, calls } = setup();
  await component.run("gallery", "wiki", "start");
  assert.deepEqual(calls, [["galleryAction", "wiki", "start", {}]]);
  assert.equal(component.busy, true);
  assert.equal(component.activeVerb, "start");
  await component.run("detail", "wiki", "stop");
  assert.deepEqual(calls.at(-1), ["addonAction", "wiki", "stop", {}]);
});

test("a refused verb frees the buttons", async () => {
  const { component } = setup({ ok: false });
  await component.run("detail", "wiki", "stop");
  assert.equal(component.busy, false);
  assert.equal(component.activeVerb, "");
});

test("an unknown view is refused", () => {
  const { component, calls } = setup();
  assert.throws(() => component.run("window", "wiki", "start"), /unknown add-on view/);
  assert.deepEqual(calls, []);
});

test("remove and uninstall close their dialog first", async () => {
  const { component, calls } = setup();
  await component.confirmRun("removeModal", "gallery", "wiki", "remove");
  await component.confirmRun("uninstallModal", "detail", "wiki", "uninstall");
  assert.equal(component.$refs.removeModal.closed, 1);
  assert.equal(component.$refs.uninstallModal.closed, 1);
  assert.deepEqual(calls, [
    ["galleryAction", "wiki", "remove", {}],
    ["addonAction", "wiki", "uninstall", {}],
  ]);
});

const installForm = () => ({
  querySelectorAll: () => [input({ envKey: "URL", example: "" }, "https://wiki")],
  querySelector: () => ({ checked: false }),
});
const PLAN_CALL = ["send", "POST", "/api/v1/addons/wiki/install-plan", { catalog: "main" }];
const REQUEST = { catalog: "main", env: { URL: "https://wiki" }, start: false };

test("a core without a names document installs at once", async () => {
  const { component, calls } = setup();
  await component.install(installForm(), "gallery", "wiki", "main");
  assert.equal(component.$refs.installModal.closed, 1);
  assert.deepEqual(calls, [PLAN_CALL, ["galleryAction", "wiki", "install", REQUEST]]);
  assert.equal(component.activeVerb, "install");
});

test("the install form first shows what the add-on brings and installs nothing", async () => {
  const { component, calls } = setup({ planned: { supported: true, revision: "r1", names: NAMES } });
  await component.install(installForm(), "detail", "wiki", "main");
  assert.deepEqual(calls, [PLAN_CALL]);
  assert.equal(component.$refs.installModal.closed, 0);
  assert.equal(component.review.names, NAMES);
  assert.equal(component.busy, false);
  assert.equal(component.acceptImages, false);
});

test("the confirmation sends the hash of the shown names and the reviewed version", async () => {
  const { component, calls } = setup({ planned: { supported: true, revision: "r1", names: NAMES } });
  await component.install(installForm(), "detail", "wiki", "main");
  component.acceptImages = true;
  await component.confirmInstall("detail", "wiki");
  assert.deepEqual(calls.at(-1), ["addonAction", "wiki", "install",
    { ...REQUEST, revision: "r1", accept_unlisted_images: true, accept_names: NAMES.hash }]);
  assert.equal(component.$refs.installModal.closed, 1);
});

test("without a required confirmation no hash is sent and no image accepted", async () => {
  const names = { ...NAMES, confirmation_required: false };
  const { component, calls } = setup({ planned: { supported: true, revision: "r1", names } });
  await component.install(installForm(), "gallery", "wiki", "main");
  await component.confirmInstall("gallery", "wiki");
  assert.deepEqual(calls.at(-1)[3], { ...REQUEST, revision: "r1", accept_unlisted_images: false });
});

test("a refused plan is shown with its reason", async () => {
  const { component, calls } = setup({ planned: null, refusal: { detail: "namespace 'acme' is taken" } });
  await component.install(installForm(), "detail", "wiki", "main");
  assert.equal(component.installRefusal, "namespace 'acme' is taken");
  assert.equal(component.review, null);
  assert.equal(component.busy, false);
  assert.equal(calls.length, 1);
});

test("a refused confirmation drops the review, so the next one is shown again", async () => {
  const { component } = setup({
    ok: false, planned: { supported: true, revision: "r1", names: NAMES }, refusal: { detail: "confirm again" },
  });
  await component.install(installForm(), "detail", "wiki", "main");
  await component.confirmInstall("detail", "wiki");
  assert.equal(component.installRefusal, "confirm again");
  assert.equal(component.review, null);
  assert.equal(component.busy, false);
  assert.equal(component.activeVerb, "");
  assert.equal(component.$refs.installModal.closed, 0);
});

function pageAt(search) {
  const replaced = [];
  return {
    location: { search, pathname: "/addons/papaia-flow" },
    history: { replaceState: (...args) => replaced.push(args) },
    replaced,
  };
}

test("the install dialog opens once when the page comes from the Modules page", () => {
  const win = pageAt("?catalog=suite&install=1");
  const { component } = setup({ win });
  component.$nextTick = (fn) => fn();
  component.openRequestedInstall();
  assert.equal(component.$refs.installModal.opened, 1);
  // The parameter is dropped, the others stay, so a redraw does not ask again.
  assert.deepEqual(win.replaced, [[null, "", "/addons/papaia-flow?catalog=suite"]]);
});

test("the install dialog stays shut without the parameter or without a dialog", () => {
  for (const search of ["?catalog=suite", "?install=0", ""]) {
    const plain = setup({ win: pageAt(search) });
    plain.component.$nextTick = (fn) => fn();
    plain.component.openRequestedInstall();
    assert.equal(plain.component.$refs.installModal.opened, 0, search);
  }
  // An add-on that is installed already has no install dialog: nothing to open.
  const win = pageAt("?install=1");
  const installed = setup({ win });
  installed.component.$nextTick = (fn) => fn();
  delete installed.component.$refs.installModal;
  installed.component.openRequestedInstall();
  assert.deepEqual(win.replaced, []);
});

test("a destructive maintenance action runs only from its dialog, confirmed", async () => {
  const { component, calls, asked } = setup();
  component.$refs.confirmAction2 = dialog();
  await component.confirmMaintain("confirmAction2", "wiki", "reset");
  assert.equal(component.$refs.confirmAction2.closed, 1);
  // The browser's confirm() is never the question: a browser can switch it off.
  assert.deepEqual(asked, []);
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0].slice(0, 4), ["addonMaintenanceAction", "wiki", "reset", true]);
  assert.equal(typeof calls[0][4], "function");
  assert.equal(component.busy, true);
  assert.equal(component.activeVerb, "reset");
});

test("an action that is not destructive runs at once, unconfirmed", async () => {
  const { component, calls } = setup();
  await component.maintain("wiki", "check", false);
  assert.deepEqual(calls[0].slice(0, 4), ["addonMaintenanceAction", "wiki", "check", false]);
  assert.equal(component.activeVerb, "check");
});

test("a refused maintenance action frees the buttons and says why in the section", async () => {
  const failure = { status: 409, body: { detail: "Locked." }, network: false, correlationId: "c-1" };
  const actions = {
    addonMaintenanceAction: (name, action, confirmed, onRefused) => {
      onRefused(failure);
      return Promise.resolve(false);
    },
  };
  const component = addonControls({
    actions,
    htmx: () => ({ ajax: () => {} }),
    describe: (f) => ({
      what: "Locked.", consequence: "", todo: "Try again later.", referenceLabel: "Reference", correlationId: f.correlationId,
    }),
  });
  await component.maintain("wiki", "check", false);
  assert.equal(component.busy, false);
  assert.equal(component.activeVerb, "");
  assert.equal(component.refused, "Locked.");
  assert.equal(component.refusedTodo, "Try again later.");
  assert.equal(component.refusedReference, "Reference: c-1");
  // The next run starts without the old refusal.
  actions.addonMaintenanceAction = () => Promise.resolve(true);
  await component.maintain("wiki", "check", false);
  assert.equal(component.refused, "");
});

test("a run that is still going keeps the buttons locked after the panel is redrawn", () => {
  const { component } = setup();
  component.resumeAction({ dataset: { runningAction: "reset" } });
  assert.equal(component.busy, true);
  assert.equal(component.activeVerb, "reset");
  const idle = setup().component;
  idle.resumeAction({ dataset: { runningAction: "" } });
  assert.equal(idle.busy, false);
});

test("the rollback opens without a choice and sends whether the data goes back", async () => {
  const { component, calls } = setup({ ok: false });
  component.mode = "data";
  component.openRollback();
  assert.equal(component.mode, "");
  assert.equal(component.$refs.rollbackModal.opened, 1);
  component.mode = "data";
  await component.rollback("wiki");
  assert.deepEqual(calls, [["addonAction", "wiki", "rollback", { restore_data: true }]]);
  assert.equal(component.busy, false);
});

test("the editor marks itself changed, resets on cancel and saves with the job", async () => {
  const { component, calls, swaps, polls } = setup();
  const fields = [
    input({ envKey: "URL", isSecret: "", initial: "https://a" }, "https://b"),
    input({ envKey: "TOKEN", isSecret: "1", initial: "" }, "new"),
  ];
  component.$el = { querySelectorAll: () => fields };
  component.noteInput({ target: { dataset: {} } });
  assert.equal(component.dirty, false);
  component.noteInput({ target: fields[0] });
  assert.equal(component.dirty, true);

  await component.saveConfig("wiki", true);
  assert.deepEqual(calls, [["addonPost", "wiki", "save-config", { env: { URL: "https://b", TOKEN: "new" }, restart: true }]]);
  assert.deepEqual(polls, ["job-1"]);
  assert.deepEqual(swaps, [["GET", "/partials/addons/wiki", { target: "#addon-detail", swap: "innerHTML" }]]);

  component.editMode = true;
  component.cancelEdit();
  assert.deepEqual(fields.map((f) => f.value), ["https://a", ""]);
  assert.equal(component.editMode, false);
  assert.equal(component.dirty, false);
});

test("a refused save frees the editor", async () => {
  const { component, polls } = setup({ ok: false });
  component.$el = { querySelectorAll: () => [] };
  await component.saveConfig("wiki", false);
  assert.equal(component.busy, false);
  assert.deepEqual(polls, []);
});

test("refreshing the catalogs fetches each enabled git catalog and redraws the gallery", async () => {
  const refreshed = [];
  const swaps = [];
  const deps = {
    actions: {
      authGuard: () => false,
      catalogAction: (name, verb) => {
        refreshed.push([name, verb]);
        return Promise.resolve(true);
      },
    },
    fetchImpl: () => Promise.resolve({
      ok: true,
      json: () => Promise.resolve([
        { name: "main", type: "git", enabled: true },
        { name: "off", type: "git", enabled: false },
        { name: "disk", type: "local", enabled: true },
      ]),
    }),
    htmx: () => ({ ajax: (...args) => swaps.push(args) }),
  };
  const button = catalogRefresh(deps);
  const done = button.refreshAll();
  assert.equal(button.busy, true);
  await done;
  assert.equal(button.busy, false);
  assert.deepEqual(refreshed, [["main", "refresh"]]);
  assert.deepEqual(swaps, [["GET", "/partials/addons", { target: "#addon-gallery", swap: "innerHTML" }]]);

  const ended = [];
  await refreshAllCatalogs({ ...deps, actions: { ...deps.actions, authGuard: () => true }, htmx: () => ({ ajax: () => ended.push(1) }) });
  assert.deepEqual(refreshed.length, 1);
  assert.deepEqual(ended, [1]);
});

for (const planned of [{ supported: true, revision: "r1", names: NAMES }, { supported: false }]) {
  test(`an answer after the dialog was closed is dropped (names: ${planned.supported})`, async () => {
    const { component, calls } = setup({ planned });
    const form = { querySelectorAll: () => [], querySelector: () => ({ checked: true }) };
    const pending = component.install(form, "detail", "wiki", "main");
    component.closeInstall();
    await pending;
    assert.equal(component.review, null);
    assert.equal(component.busy, false);
    assert.deepEqual(calls.map((c) => c[0]), ["send"]);
  });
}

const OFFER = {
  state: "listed",
  confirm: "sha256:" + "b".repeat(64),
  roles: [{ name: "docs-user", users: ["adam"], groups: [], included_in: [] }],
};
const answered = (data) => ({ ok: true, data });

test("the uninstall dialog asks for the roles and ticks nothing", async () => {
  const { component, calls } = setup({ offers: [answered(OFFER)] });
  await component.openUninstall("docs");
  assert.equal(component.$refs.uninstallModal.opened, 1);
  assert.deepEqual(calls, [["ragRequest", "GET", "/api/v1/addons/docs/uninstall-roles"]]);
  assert.deepEqual(component.roleOffer, OFFER);
  assert.equal(component.rolesLoading, false);
  assert.equal(component.deleteRoles, false);
  await component.uninstall("detail", "docs");
  assert.equal(component.$refs.uninstallModal.closed, 1);
  assert.deepEqual(calls.at(-1), ["addonAction", "docs", "uninstall", {}]);
});

test("a ticked deletion sends the confirmation of the shown list", async () => {
  const { component, calls } = setup({ offers: [answered(OFFER)] });
  await component.openUninstall("docs");
  component.deleteRoles = true;
  await component.uninstall("gallery", "docs");
  assert.deepEqual(calls.at(-1), ["galleryAction", "docs", "uninstall", { confirm_delete_roles: OFFER.confirm }]);
});

test("a tick is forgotten when a dialog opens again, and nothing is sent without a list", async () => {
  const { component, calls } = setup({
    offers: [answered(OFFER), answered({ state: "unlisted" }), { ok: false, handled: true }],
  });
  await component.openUninstall("docs");
  component.deleteRoles = true;
  await component.openUninstall("docs");
  assert.equal(component.deleteRoles, false);
  component.deleteRoles = true;
  await component.uninstall("detail", "docs");
  assert.deepEqual(calls.at(-1), ["addonAction", "docs", "uninstall", {}]);
  await component.openUninstall("docs");
  assert.deepEqual(component.roleOffer, { state: "unlisted" });
});

test("a late answer to an earlier dialog is dropped", async () => {
  const { component } = setup({ offers: [answered(OFFER), answered({ state: "none" })] });
  const first = component.openUninstall("docs");
  const second = component.openRollback("docs");
  await Promise.all([first, second]);
  assert.deepEqual(component.roleOffer, { state: "none" });
});

test("the rollback asks for the roles and sends a ticked confirmation with the choice", async () => {
  const { component, calls } = setup({ offers: [answered(OFFER)] });
  await component.openRollback("docs");
  assert.deepEqual(calls, [["ragRequest", "GET", "/api/v1/addons/docs/rollback-roles"]]);
  component.mode = "code";
  component.deleteRoles = true;
  await component.rollback("docs");
  assert.deepEqual(calls.at(-1), [
    "addonAction", "docs", "rollback", { restore_data: false, confirm_delete_roles: OFFER.confirm },
  ]);
});
