// Modules (pages/modules.js): the delegation overview loads counts, revokes after a question
// and tells the outcome. Stand-ins replace fetch, the toaster and the question.
import assert from "node:assert/strict";
import { test } from "node:test";

import { delegationOverview, localTarget, moduleInstall } from "../../src/app/static/js/pages/modules.js";

const TEXTS = {
  confirm: "End every delegation of {person} at {module}?",
  revoked: "The delegations of {person} at {module} are revoked.",
  failed: "The overview could not be loaded: {detail}",
};

function setup(answers, { answer = true, guard = false } = {}) {
  const sent = [];
  const shown = [];
  const asked = [];
  const overview = delegationOverview({
    texts: TEXTS,
    coreTexts: { requestRefused: "The request was refused: {detail}" },
    actions: { authGuard: () => guard },
    fetchImpl: (url, init) => {
      sent.push([url, init]);
      const [status, body] = answers.shift();
      return Promise.resolve({ ok: status < 300, status, json: () => Promise.resolve(body) });
    },
    show: (tone, html) => shown.push([tone, html]),
    confirm: (t) => { asked.push(t); return answer; },
    doc: { querySelector: () => ({ value: "csrf-1" }) },
  });
  return { overview, sent, shown, asked };
}

const settle = () => new Promise((r) => setImmediate(r));

test("the overview loads the counts, and a failure is said in the page", async () => {
  const ok = setup([[200, { modules: [{ module: "chat" }] }]]);
  await ok.overview.load();
  assert.deepEqual(ok.overview.modules, [{ module: "chat" }]);
  const refused = setup([[503, { detail: "down" }]]);
  await refused.overview.load();
  assert.equal(refused.overview.error, "The overview could not be loaded: down");
});

test("revoke asks with the person and module, deletes and reloads", async () => {
  const { overview, sent, shown, asked } = setup([[204, null], [200, { modules: [] }]]);
  await overview.revoke({ module: "chat", title: "Chat <b>" }, { user_id: "u 1", username: "" });
  await settle();
  assert.deepEqual(asked, ["End every delegation of u 1 at Chat <b>?"]);
  assert.equal(sent[0][0], "/api/v1/delegations/chat/persons/u%201");
  assert.equal(sent[0][1].method, "DELETE");
  assert.deepEqual(sent[0][1].headers, { "X-CSRF-Token": "csrf-1" });
  assert.deepEqual(shown, [["success", "The delegations of u 1 at Chat &lt;b&gt; are revoked."]]);
  assert.equal(sent[1][0], "/api/v1/delegations");
});

test("a declined question sends nothing, a refusal is told escaped", async () => {
  const declined = setup([], { answer: false });
  await declined.overview.revoke({ module: "chat", title: "Chat" }, { user_id: "u1", username: "ann" });
  assert.deepEqual(declined.sent, []);
  const refused = setup([[403, { detail: "<no>" }], [200, { modules: [] }]]);
  await refused.overview.revoke({ module: "chat", title: "Chat" }, { user_id: "u1", username: "ann" });
  await settle();
  assert.deepEqual(refused.shown, [["error", "The request was refused: &lt;no&gt;"]]);
});

// -- the Install button of a module that is not set up ------------------------------------------

function installSetup(answer) {
  const asked = [];
  const went = [];
  const button = moduleInstall({
    actions: { stageModule: (name) => { asked.push(name); return Promise.resolve(answer); } },
    win: { location: { assign: (url) => went.push(url) } },
  });
  return { button, asked, went };
}

test("install takes the module's files, then goes on to the page the server names", async () => {
  const { button, asked, went } = installSetup({ catalog: "suite", url: "/addons/papaia-flow?catalog=suite&install=1" });
  const done = button.install("papaia-flow");
  assert.equal(button.busy, true);
  await done;
  assert.deepEqual(asked, ["papaia-flow"]);
  assert.deepEqual(went, ["/addons/papaia-flow?catalog=suite&install=1"]);
  // The page is being left: the button stays locked.
  assert.equal(button.busy, true);
});

test("a refused install stays on the page and unlocks the button", async () => {
  const { button, went } = installSetup(null);
  await button.install("papaia-flow");
  assert.deepEqual(went, []);
  assert.equal(button.busy, false);
});

test("only an address of this site is followed", async () => {
  assert.equal(localTarget("/addons/x?catalog=suite"), "/addons/x?catalog=suite");
  for (const url of ["//evil.example/x", "https://evil.example/x", "javascript:alert(1)", "", null, 5]) {
    assert.equal(localTarget(url), null, String(url));
  }
  const { button, went } = installSetup({ url: "//evil.example/x" });
  await button.install("papaia-flow");
  assert.deepEqual(went, []);
  assert.equal(button.busy, false);
});
