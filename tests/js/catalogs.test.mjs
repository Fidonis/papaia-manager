// Add-on catalogs (pages/catalogs.js) against a stand-in document: the listeners the module adds
// in place of the former on* attributes, the add and edit requests, and the row component.
import assert from "node:assert/strict";
import { test } from "node:test";

import { catalogReview, catalogRow, installCatalogPage } from "../../src/app/static/js/pages/catalogs.js";

class ClassList {
  constructor() { this.names = new Set(); }
  add(n) { this.names.add(n); }
  remove(n) { this.names.delete(n); }
  contains(n) { return this.names.has(n); }
}

function element(props = {}) {
  const listeners = {};
  return {
    value: "", checked: false, required: false, disabled: false, dataset: {}, classList: new ClassList(),
    opened: 0, closed: 0,
    showModal() { this.opened += 1; }, close() { this.closed += 1; },
    addEventListener(name, l) { (listeners[name] ||= []).push(l); },
    fire(name, event = {}) { (listeners[name] || []).forEach((l) => l(event)); },
    ...props,
  };
}

function page({ status = 201, body = {} } = {}) {
  const ids = {};
  for (const id of ["add-catalog-modal", "edit-catalog-modal", "catalog-type-select", "edit-name", "edit-type",
    "edit-url", "edit-ref", "edit-path", "edit-enabled", "edit-field-url", "edit-field-ref", "edit-field-path",
    "edit-auto-refresh", "edit-field-auto-refresh", "edit-attached-hint"]) {
    ids[id] = element();
  }
  for (const id of ["field-url", "field-ref", "field-path"]) {
    const field = element();
    field.input = element();
    field.querySelector = () => field.input;
    ids[id] = field;
  }
  const named = { name: element({ value: "extra" }), type: element({ value: "git" }), url: element({ value: "https://git.example.test/a.git" }),
    ref: element({ value: "main" }), path: element({ value: "/srv" }) };
  ids["add-catalog-form"] = element({ elements: named });
  ids["edit-catalog-form"] = element();
  const open = element({ dataset: { dialogOpen: "add-catalog-modal" } });
  const close = element({ dataset: { dialogClose: "edit-catalog-modal" } });
  const doc = {
    getElementById: (id) => ids[id],
    querySelector: () => ({ value: "csrf-1" }),
    querySelectorAll: (sel) => (sel === "[data-dialog-open]" ? [open] : sel === "[data-dialog-close]" ? [close] : []),
  };
  const sent = [];
  const alerts = [];
  const swaps = [];
  const updates = [];
  const asked = [];
  const posted = [];
  const api = installCatalogPage(doc, {
    texts: { addFailed: "Add catalog failed:" },
    actions: {
      send: (...a) => {
        posted.push(a);
        return Promise.resolve({ ok: false, failure: { status, body } });
      },
      authGuard: () => false,
      catalogUpdate: (name, b) => { updates.push([name, b]); return Promise.resolve(true); },
    },
    fetchImpl: (url, init) => {
      sent.push([url, init]);
      return Promise.resolve({ ok: status < 300, status, json: () => Promise.resolve(body) });
    },
    htmx: () => ({ ajax: (...a) => swaps.push(a) }),
    alert: (t) => alerts.push(t),
    ask: (detail) => asked.push(detail),
  });
  return { ids, named, open, close, api, sent, alerts, swaps, updates, asked, posted };
}

test("the buttons open and close their dialogs", () => {
  const { ids, open, close } = page();
  open.fire("click");
  close.fire("click");
  assert.equal(ids["add-catalog-modal"].opened, 1);
  assert.equal(ids["edit-catalog-modal"].closed, 1);
});

test("a git catalog is added with url and branch, then the list is redrawn", async () => {
  const { ids, sent, swaps } = page();
  let prevented = false;
  ids["add-catalog-form"].fire("submit", { preventDefault: () => { prevented = true; } });
  await new Promise((r) => setImmediate(r));
  assert.ok(prevented);
  assert.equal(sent[0][0], "/api/v1/catalogs");
  assert.equal(sent[0][1].headers["X-CSRF-Token"], "csrf-1");
  assert.deepEqual(JSON.parse(sent[0][1].body), { name: "extra", type: "git", url: "https://git.example.test/a.git", ref: "main" });
  assert.equal(ids["add-catalog-modal"].closed, 1);
  assert.deepEqual(swaps, [["GET", "/partials/catalogs", { target: "#catalog-list", swap: "innerHTML" }]]);
});

test("a refused add says why and keeps the dialog open", async () => {
  const { ids, alerts } = page({ status: 409, body: { detail: "exists" } });
  ids["add-catalog-form"].fire("submit", { preventDefault() {} });
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(alerts, ["Add catalog failed: exists"]);
  assert.equal(ids["add-catalog-modal"].closed, 0);
});

test("the type switches the fields, and closing the dialog resets it to git", () => {
  const { ids } = page();
  ids["catalog-type-select"].fire("change", { target: { value: "local" } });
  assert.ok(ids["field-url"].classList.contains("hidden"));
  assert.equal(ids["field-path"].input.required, true);
  assert.equal(ids["field-url"].input.disabled, true);
  ids["add-catalog-modal"].fire("close");
  assert.equal(ids["catalog-type-select"].value, "git");
  assert.ok(ids["field-path"].classList.contains("hidden"));
  assert.equal(ids["field-url"].input.required, true);
});

test("the edit dialog is filled from the row and saves through the update action", async () => {
  const { ids, api, updates } = page();
  api.openEditCatalogModal("main", "git", "https://git.example.test/a.git", "", "", true, false);
  assert.equal(ids["edit-ref"].value, "main");
  assert.equal(ids["edit-enabled"].checked, true);
  assert.equal(ids["edit-auto-refresh"].checked, false);
  assert.ok(!ids["edit-field-auto-refresh"].classList.contains("hidden"));
  assert.equal(ids["edit-catalog-modal"].opened, 1);
  ids["edit-url"].value = "https://git.example.test/b.git";
  ids["edit-catalog-form"].fire("submit", { preventDefault() {} });
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(updates, [["main", { enabled: true, url: "https://git.example.test/b.git", ref: "main", auto_refresh: false }]]);
  assert.equal(ids["edit-catalog-modal"].closed, 1);
});

test("a row refreshes with its job id, deletes only after yes and opens the edit dialog", async () => {
  const calls = [];
  let answer = false;
  const opened = [];
  const row = catalogRow({
    actions: {
      catalogAction: (name, verb, onJob) => { calls.push([name, verb]); onJob("job-7"); assert.equal(row.jobId, "job-7"); return Promise.resolve(true); },
      catalogDelete: (name) => { calls.push(["delete", name]); return Promise.resolve(true); },
    },
    confirm: () => answer,
    openEdit: (...a) => opened.push(a),
  });
  const refreshing = row.refresh("main");
  assert.equal(row.busy, true);
  await refreshing;
  assert.equal(row.busy, false);
  assert.equal(row.jobId, null);
  await row.remove("main", "Delete?");
  answer = true;
  await row.remove("main", "Delete?");
  assert.deepEqual(calls, [["main", "refresh"], ["delete", "main"]]);
  row.edit({ dataset: { name: "disk", type: "local", url: "", ref: "", path: "/srv", enabled: "false" } });
  row.edit({ dataset: { name: "main", type: "git", url: "u", ref: "", path: "", enabled: "true", autoRefresh: "false" } });
  // A row without the attribute (an older page) keeps the refresh on.
  assert.deepEqual(opened, [
    ["disk", "local", "", "", "/srv", false, true, false],
    ["main", "git", "u", "", "", true, false, false],
  ]);
});

const PROPOSAL = { catalog: "extra", confirmation: "sha256:" + "a".repeat(64) };

test("an add that needs a confirmation hands the proposal to the review", async () => {
  const { ids, asked, alerts, swaps } = page({ status: 409, body: { detail: { proposal: PROPOSAL } } });
  ids["add-catalog-form"].fire("submit", { preventDefault() {} });
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(asked, [{
    url: "/api/v1/catalogs",
    body: { name: "extra", type: "git", url: "https://git.example.test/a.git", ref: "main" },
    proposal: PROPOSAL,
  }]);
  assert.deepEqual(alerts, []);
  assert.deepEqual(swaps, []);
});

test("attach without a proposal tells the reason", async () => {
  const { api, asked, alerts, posted } = page({ status: 409, body: { detail: "handle 'extra' is taken" } });
  assert.equal(await api.catalogRequest("extra", "attach"), false);
  assert.deepEqual(posted, [["POST", "/api/v1/catalogs/extra/attach", {}]]);
  assert.deepEqual(alerts, ["handle 'extra' is taken"]);
  assert.deepEqual(asked, []);
});

test("a new branch of an attached catalog goes through confirm, not the update", async () => {
  const { ids, api, updates, posted, asked } = page({ status: 409, body: { detail: { proposal: PROPOSAL } } });
  api.openEditCatalogModal("extra", "git", "https://git.example.test/a.git", "main", "", true, true, true);
  assert.equal(ids["edit-url"].readOnly, true);
  ids["edit-ref"].value = "next";
  ids["edit-catalog-form"].fire("submit", { preventDefault() {} });
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(updates, [["extra", { enabled: true, auto_refresh: true }]]);
  assert.deepEqual(posted, [["POST", "/api/v1/catalogs/extra/confirm", { ref: "next" }]]);
  assert.equal(asked[0].proposal, PROPOSAL);
});

function review(answers) {
  const posted = [];
  const swaps = [];
  const component = catalogReview({
    actions: {
      send: (...a) => {
        posted.push(a);
        return Promise.resolve(answers.shift());
      },
    },
    htmx: () => ({ ajax: (...a) => swaps.push(a) }),
  });
  component.$refs = { dialog: element() };
  return { component, posted, swaps };
}
const refused = (detail) => ({ ok: false, failure: { status: 409, body: { detail } } });

test("confirming sends the request again with the hash of the shown proposal", async () => {
  const { component, posted, swaps } = review([{ ok: true }]);
  component.open({ url: "/api/v1/catalogs", body: { name: "extra" }, proposal: PROPOSAL });
  await component.accept();
  assert.deepEqual(posted, [["POST", "/api/v1/catalogs", { name: "extra", accept: PROPOSAL.confirmation }]]);
  assert.equal(component.$refs.dialog.closed, 1);
  assert.equal(swaps.length, 1);
});

test("another proposal is shown and has to be confirmed again", async () => {
  const next = { ...PROPOSAL, confirmation: "sha256:" + "b".repeat(64) };
  const { component, posted } = review([refused({ proposal: next }), { ok: true }]);
  component.open({ url: "/u", body: {}, proposal: PROPOSAL });
  await component.accept();
  assert.equal(component.changed, true);
  assert.equal(component.proposal, next);
  assert.equal(posted.length, 1);
  await component.accept();
  assert.equal(posted[1][2].accept, next.confirmation);
});

test("a typed key is checked before anything can be confirmed with it", async () => {
  const signed = { ...PROPOSAL, key: "SHA256:x", confirmation: "sha256:" + "c".repeat(64) };
  const { component, posted } = review([refused({ proposal: signed })]);
  component.open({ url: "/u", body: {}, proposal: PROPOSAL });
  component.key = "-----BEGIN PUBLIC KEY-----";
  assert.equal(component.keyChanged, true);
  await component.accept();
  assert.equal(posted.length, 0);
  await component.check();
  assert.deepEqual(posted[0][2], { key: "-----BEGIN PUBLIC KEY-----" });
  assert.equal(component.keyChanged, false);
  assert.equal(component.changed, false);
  assert.equal(component.proposal, signed);
});

test("a refusal in the review keeps it open with the reason", async () => {
  const { component } = review([refused("namespace 'acme' is claimed")]);
  component.open({ url: "/u", body: {}, proposal: PROPOSAL });
  await component.accept();
  assert.equal(component.error, "namespace 'acme' is claimed");
  assert.equal(component.$refs.dialog.closed, 0);
});

test("an answer to an earlier review does not change the one shown now", async () => {
  const stale = { ...PROPOSAL, confirmation: "sha256:" + "d".repeat(64) };
  const later = { ...PROPOSAL, catalog: "other" };
  const { component } = review([refused({ proposal: stale })]);
  component.open({ url: "/u", body: {}, proposal: PROPOSAL });
  const pending = component.accept();
  component.open({ url: "/v", body: {}, proposal: later });
  await pending;
  assert.equal(component.proposal, later);
  assert.equal(component.changed, false);
  assert.equal(component.url, "/v");
});
