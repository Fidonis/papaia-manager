// The page "Models" (pages/model-config.js) against a stand-in document: a change is checked
// before it is applied, a server outside the installation is confirmed first, a refusal is
// shown at its field, and the key is in the request only.
import assert from "node:assert/strict";
import { test } from "node:test";

import { errorsOf, installModelConfig } from "../../src/app/static/js/pages/model-config.js";

const TEXTS = {
  actions: { add: "Add", change: "Change", remove: "Remove" },
  defaultChanged: "Default model changed: {role}",
  unchanged: "Nothing to change.",
  testing: "Testing",
  serverConfirmed: "Server confirmed: {server}",
};

function element(props = {}) {
  const listeners = {};
  const classes = new Set();
  return {
    value: "", textContent: "", checked: false, disabled: false, dataset: {}, children: [],
    open: false,
    classList: { toggle(name, on) { if (on) classes.add(name); else classes.delete(name); }, has: (n) => classes.has(n) },
    addEventListener(name, l) { (listeners[name] ||= []).push(l); },
    async fire(name, event = { preventDefault() {} }) {
      for (const l of listeners[name] || []) await l(event);
    },
    appendChild(child) { this.children.push(child); },
    replaceChildren(...children) { this.children = children; },
    showModal() { this.open = true; },
    close() { this.open = false; },
    ...props,
  };
}

function formPage(answers) {
  const ids = {};
  const byId = (id) => (ids[id] ||= element());
  byId("model-form").dataset = { revision: "sha256:1", new: "true" };
  Object.entries({
    "model-name": "new-chat", "model-url": "https://api.example.test/v1", "model-type": "chat",
    "model-price-input": "0,15", "model-key": "sk-typed",
  }).forEach(([id, value]) => { byId(id).value = value; });
  const errors = ["name", "url", "price.input"].map((field) => element({ dataset: { field } }));
  const features = [element({ value: "tools", checked: true }), element({ value: "stream" })];
  const doc = {
    getElementById: (id) => (id === "model-config" || id === "model-remove-key" || id === "config-job-status" ? null : byId(id)),
    querySelectorAll: (s) => (s === ".model-error" ? errors : s === "input.model-feature" ? features : []),
    createElement: () => element(),
  };
  const sent = [];
  const went = [];
  const said = [];
  const reported = [];
  const actions = {
    async send(method, url, body) {
      sent.push({ method, url, body });
      const next = answers.shift();
      return next.ok === false
        ? { ok: false, failure: { body: next.body } }
        : { ok: true, response: { json: async () => next.body } };
    },
  };
  installModelConfig(doc, {
    texts: TEXTS,
    actions,
    report: (f) => reported.push(f),
    toaster: { show: (kind, text) => said.push([kind, text]) },
    navigate: (url) => went.push(url),
    reload: () => went.push("reload"),
    events: element(),
  });
  return { byId, errors, sent, went, said, reported };
}

const RESULT = {
  status: "checked", changes: [{ name: "new-chat", action: "add" }], defaults_changed: [],
  trust_added: [], warnings: [], comments_lost: [], reindex: false, restart_chat: true, four_eyes: false,
  new_key: true,
};

const refusal = (error) => ({ ok: false, body: { detail: { message: "no", errors: [error] } } });

test("a change is reviewed before it is applied, and then the list is shown", async () => {
  const page = formPage([{ body: RESULT }, { body: { status: "queued", job_id: "j" } }]);
  await page.byId("model-form").fire("submit");
  assert.equal(page.sent.length, 1);
  assert.equal(page.sent[0].url, "/api/v1/model-config/check");
  assert.deepEqual(page.sent[0].body.entry.features, ["tools"]);
  assert.equal(page.sent[0].body.entry.price_input, "0,15");
  assert.equal(page.sent[0].body.key, "sk-typed");
  assert.equal(page.byId("model-review").open, true);
  assert.equal(page.byId("model-review-changes").children[0].textContent, "Add: new-chat");
  assert.equal(page.byId("model-review-chat").classList.has("hidden"), false);
  assert.equal(page.byId("model-review-reindex").classList.has("hidden"), true);
  assert.equal(page.went.length, 0);

  await page.byId("model-review-apply").fire("click");
  assert.equal(page.sent[1].url, "/api/v1/model-config/apply");
  assert.deepEqual(page.went, ["/models/manage"]);
});

test("a cancelled review applies nothing", async () => {
  const page = formPage([{ body: RESULT }]);
  await page.byId("model-form").fire("submit");
  await page.byId("model-review-cancel").fire("click");
  await page.byId("model-review-apply").fire("click");
  assert.equal(page.sent.length, 1);
});

test("a server outside the installation is confirmed, then the request is repeated with it", async () => {
  const page = formPage([
    refusal({ code: "untrusted_endpoint", origin: "https://api.example.test", field: "url", text: "x" }),
    { body: RESULT },
  ]);
  await page.byId("model-form").fire("submit");
  assert.equal(page.byId("model-trust").open, true);
  assert.equal(page.byId("model-trust-hosts").children[0].textContent, "https://api.example.test");
  await page.byId("model-trust-confirm").fire("click");
  await new Promise((done) => setImmediate(done));
  assert.deepEqual(page.sent[1].body.trust, ["https://api.example.test"]);
  assert.equal(page.byId("model-review").open, true);
});

test("a confirmed server is listed for review and does not follow to another address", async () => {
  const wrong = "https://typo.example.test";
  const page = formPage([
    refusal({ code: "untrusted_endpoint", origin: wrong, field: "url", text: "x" }),
    { body: { ...RESULT, trust_added: [wrong] } },
    { body: RESULT },
  ]);
  await page.byId("model-form").fire("submit");
  await page.byId("model-trust-confirm").fire("click");
  await new Promise((done) => setImmediate(done));
  assert.deepEqual(
    page.byId("model-review-changes").children.map((c) => c.textContent),
    ["Add: new-chat", `Server confirmed: ${wrong}`],
  );

  await page.byId("model-review-cancel").fire("click");
  page.byId("model-url").value = "https://right.example.test/v1";
  await page.byId("model-url").fire("input");
  await page.byId("model-form").fire("submit");
  assert.deepEqual(page.sent[2].body.trust, []);
});

test("a refused field is named at the field", async () => {
  const page = formPage([
    refusal({ code: "invalid_field", field: "price.input", text: "Not accepted.", message: "negative" }),
  ]);
  await page.byId("model-form").fire("submit");
  assert.equal(page.errors[2].textContent, "Not accepted. negative");
  assert.equal(page.byId("model-review").open, false);
});

test("any other failure is reported as every page reports it", async () => {
  const page = formPage([{ ok: false, body: { detail: "busy" } }]);
  await page.byId("model-form").fire("submit");
  assert.equal(page.reported.length, 1);
  assert.deepEqual(errorsOf({ body: { detail: "busy" } }), []);
});

test("the connection test says what happened and changes nothing", async () => {
  const page = formPage([{ body: { ok: false, message: "The server refused the key." } }]);
  await page.byId("model-test").fire("click");
  assert.equal(page.sent[0].url, "/api/v1/model-config/test");
  assert.equal(page.byId("model-test-result").textContent, "The server refused the key.");
  assert.match(page.byId("model-test-result").className, /text-error/);
  assert.equal(page.byId("model-test").disabled, false);
  assert.equal(page.went.length, 0);
});
