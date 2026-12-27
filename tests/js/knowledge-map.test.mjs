// The knowledge map's component (pages/knowledge-map/component.js) without a browser: the
// requests it sends, and the methods that took over what the CSP build of Alpine does not
// evaluate in the template (statements, arrow functions, Number, Math, Object, Boolean).
import assert from "node:assert/strict";
import { test } from "node:test";

import { createKnowledgeMap, NO_ROLE } from "../../src/app/static/js/pages/knowledge-map/component.js";

const T = {
  kind_source: "Source",
  kind_mcp: "Server",
  count_source: ["{n} source", "{n} sources"],
  count_mcp: ["{n} server", "{n} servers"],
  all_roles: "all roles",
  not_set: "not set",
  telemetry_kept: "Question texts are kept for {days} days.",
  telemetry_kept_off: "No question texts are recorded, only results without text, for {days} days.",
  telemetry_kept_aggregate: "Kept {days} days, masked; names can be included.",
  telemetry_kept_full: "Kept {days} days, word for word.",
  telemetry_none: "No question texts are recorded.",
  telemetry_explicit: "The operator has set this.",
  telemetry_professional_secrecy: "The installation works under professional secrecy.",
  telemetry_default: "This is the standard setting.",
  telemetry_not_a_number: "The value in the settings is not a number.",
  telemetry_restart: "The settings now say: {value}. That applies after the map server is restarted.",
  telemetry_days_short: "{days} days",
  telemetry_none_short: "record nothing",
  error: "Something went wrong: {detail}",
  unreachable: "The map server can't be asked: {detail}",
  saved: "Saved.",
  usage_title: "Use in the last {days} days",
  floor: "listed at least 3 times by at least {n} different role profiles",
  cover_short: "covers only the last {days} days",
  cover_unknown: "retention unknown",
  cover_off: "recording off",
  cover_learning_off: "learning off",
  job_running: "Rendering …",
  subjects: { employees: "employees", customers: "customers" },
  tiers: { local: "local" },
  parts: { all: "all", development: "development", holdout: "held out" },
  quality: {
    name: "has a name",
    description: "the description says what is in it",
    hand_over: "says when to hand over",
    address: "has an address",
    topic: "has at least one topic",
    examples: "has three example questions or more",
    place: "names the place",
    access: "has an access path",
    probe: "the probe finds it for every example question",
  },
};

const doc = {
  getElementById: () => null,
  documentElement: { lang: "en" },
  querySelector(selector) {
    return selector === "input[name=pk_csrf]" ? { value: "csrf-of-the-session" } : null;
  },
};

function reply(status, body) {
  return { ok: status >= 200 && status < 300, status, statusText: "status", json: async () => body };
}

function setup(answer = () => reply(200, {})) {
  const sent = [];
  const map = createKnowledgeMap(T, {
    doc,
    fetchImpl: async (url, options) => {
      sent.push({ url, options });
      return answer(url, options);
    },
  });
  map.$nextTick = (fn) => fn();
  return { map, sent };
}

test("a request carries the CSRF token of the session and a JSON body", async () => {
  const { map, sent } = setup(() => reply(200, { abstention: true }));
  map.sim.need = "open invoices";
  await map.simulate();
  assert.equal(sent.length, 1);
  assert.equal(sent[0].url, "/api/v1/knowledge-map/simulate");
  assert.equal(sent[0].options.method, "POST");
  assert.equal(sent[0].options.headers["X-CSRF-Token"], "csrf-of-the-session");
  assert.deepEqual(JSON.parse(sent[0].options.body), { need: "open invoices", roles: null });
  assert.deepEqual(map.sim.result, { abstention: true });
  assert.equal(map.sim.busy, false);
});

test("a refusal shows the server's reason", async () => {
  const { map } = setup(() => reply(503, { detail: "map server down" }));
  await map.simulate();
  assert.equal(map.message, "The map server can't be asked: map server down");
  assert.equal(map.messageClass, "alert-error");
});

test("a tab that loads on opening shows and loads in one call", async () => {
  const { map, sent } = setup((url) =>
    reply(200, url.endsWith("/eval/history") ? { runs: [{ hit_at_1: 1 }] } : { suggestions: [] }),
  );
  map.showUsage();
  assert.equal(map.tab, "usage");
  map.showSuggestions();
  assert.equal(map.tab, "suggestions");
  map.showGovernance();
  assert.equal(map.tab, "governance");
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.deepEqual(
    sent.map((s) => s.url),
    [
      "/api/v1/knowledge-map/stats?days=14",
      "/api/v1/knowledge-map/suggestions?days=28",
      "/api/v1/knowledge-map/governance",
      "/api/v1/knowledge-map/eval/history",
    ],
  );
});

test("a row of the entries opens it on the map", () => {
  const { map } = setup();
  const entry = { id: "wiki.main", kind: "source" };
  map.tab = "entries";
  map.showEntry(entry);
  assert.equal(map.selected, entry);
  assert.equal(map.tab, "map");
});

test("the values the template used to compute itself", () => {
  const { map } = setup();
  assert.equal(map.confidenceText({ confidence: 0.8 }), "0.80");
  assert.equal(map.confidenceText({ confidence: "0.456" }), "0.46");
  assert.equal(map.pct(0.25), "25 %");
  assert.equal(map.pct(0), "0 %");
  assert.equal(map.subjectsText({ data_subjects: ["employees", "customers", "robots"] }),
    "employees, customers, robots");
  assert.equal(map.subjectsText({ data_subjects: [] }), "");
  assert.equal(map.hasProposal({ open_proposal: {} }), false);
  assert.equal(map.hasProposal({ open_proposal: { classification: "internal" } }), true);
  assert.equal(map.exceptionNote({ reason: "pilot", accepted_by_role: null, risk_ref: "R-7" }),
    "pilot · R-7");
  assert.equal(map.exceptionNote({ reason: "", accepted_by_role: null, risk_ref: null }), "");
});

test("the gold-set history shows the last eight runs, newest first", () => {
  const { map } = setup();
  map.history = Array.from({ length: 10 }, (_, i) => ({ at: String(i) }));
  assert.deepEqual(map.recentRuns().map((r) => r.at), ["9", "8", "7", "6", "5", "4", "3", "2"]);
  assert.equal(map.history.length, 10, "the history itself is left as it is");
});

test("discarding a draft brings back the saved file", () => {
  const { map } = setup();
  map.file = { key: "sources", content: "sources: []\n" };
  map.draft = "sources: [broken";
  map.problems = ["line 1: broken"];
  map.discardDraft();
  assert.equal(map.draft, "sources: []\n");
  assert.deepEqual(map.problems, []);
});

test("confirming a suggested tier saves exactly that tier", async () => {
  const { map, sent } = setup(() => reply(202, { job_id: "j-1" }));
  map.follow = async () => true;
  map.gov.data = { revision: "r-1" };
  const model = { name: "eu/large", tier: "", suggested_tier: "local", choice: "" };
  await map.confirmTier(model);
  assert.equal(model.choice, "local");
  assert.equal(sent[0].url, "/api/v1/knowledge-map/governance/models/eu/large");
  assert.equal(sent[0].options.method, "PUT");
  assert.deepEqual(JSON.parse(sent[0].options.body), { revision: "r-1", tier: "local" });
});

test("the texts the server used to write into the script come from the island", () => {
  const { map } = setup();
  assert.equal(map.partLabel("holdout"), "held out");
  map.ed = { f: { ...map.blankForm(), system: "Calendar" }, probe: null };
  assert.deepEqual(map.qualityChecks().map((c) => [c.label, c.ok]), [
    ["has a name", true],
    ["the description says what is in it", false],
    ["has at least one topic", false],
    ["has three example questions or more", false],
    ["has an access path", false],
    ["the probe finds it for every example question", false],
  ]);
  map.ed.f = { ...map.blankForm(), kind: "agent", delegate_when: "x", access: [{ via: "a2a", target: "https://a.test" }] };
  assert.deepEqual(map.qualityChecks().map((c) => c.label),
    ["has a name", "the description says what is in it", "says when to hand over", "has an address"]);
  map.ed.f = { ...map.blankForm(), kind: "reference", location: "binder" };
  assert.ok(map.qualityChecks().some((c) => c.label === "names the place" && c.ok));
});

test("the summary counts the entries per kind in singular and plural", () => {
  const { map } = setup();
  map.entries = [{ kind: "source" }, { kind: "source" }, { kind: "mcp" }, { kind: "agent" }];
  assert.equal(map.kindSummary(), "2 sources · 1 server · 1 agent");
});

// ── a drafted entry for a collection (Collections page → ?draft_collection=)

const DRAFT_T = {
  ...T,
  draft_running: "Drafting {name} …",
  draft_failed: "No draft: {detail}",
  draft_note: "Drafted by {model} from {excerpts} excerpts of {documents} documents of {name}.",
};

function draftSetup(exists, existing = {}) {
  const sent = [];
  const answers = {
    "POST /api/v1/knowledge-map/drafts/collection": () => reply(200, {
      collection: "Contracts", entry_id: "rag.contracts", exists, model: "papaia-chat-fast",
      sampled: { documents: 12, excerpts: 4 },
      fields: { kind: "source", system: "Contracts", coverage: "Supplier contracts and their terms.",
        topics: [{ id: "terms", label: "Terms" }], example_queries: ["When does the contract end?"],
        access: [{ via: "rag", target: "Qdrant", collection: "Contracts", key_tools: ["search_collection_by_text"] }],
        required_roles: ["purchasing"] },
    }),
    "GET /api/v1/knowledge-map/entries/rag.contracts": () => reply(200, {
      id: "rag.contracts", origin: "own", declared_by: "operator", overridden: [], revision: "r1", fields: existing,
    }),
    "POST /api/v1/knowledge-map/entries/probe": () => reply(200, { results: [] }),
    "POST /api/v1/knowledge-map/entries": () => reply(202, { job_id: "j1" }),
  };
  const map = createKnowledgeMap(DRAFT_T, {
    doc,
    fetchImpl: async (url, options) => {
      sent.push({ url, options });
      const answer = answers[options.method + " " + url];
      return answer ? answer() : reply(404, { detail: "unexpected " + url });
    },
  });
  map.$nextTick = (fn) => fn();
  return { map, sent };
}

test("a draft for a new entry opens the editor with its id, probes it, and waits for the confirmation", async () => {
  const { map, sent } = draftSetup(false);
  await map.draftFor("Contracts");
  assert.equal(map.ed.mode, "new");
  assert.equal(map.ed.id, "rag.contracts");
  assert.equal(map.ed.f.coverage, "Supplier contracts and their terms.");
  assert.deepEqual(map.ed.f.required_roles, ["purchasing"]);
  assert.equal(map.ed.draftNote, "Drafted by papaia-chat-fast from 4 excerpts of 12 documents of Contracts.");
  assert.ok(sent.some(s => s.url === "/api/v1/knowledge-map/entries/probe"));
  assert.equal(map.saveBlocked(), true);
  await map.saveEditor();
  assert.ok(!sent.some(s => s.url === "/api/v1/knowledge-map/entries"), "nothing is saved unconfirmed");
  map.ed.draftConfirmed = true;
  assert.equal(map.saveBlocked(), false);
});

test("a draft for an entry the map has replaces only the drafted parts", async () => {
  const { map } = draftSetup(true, {
    kind: "source", system: "Contracts (purchasing)", coverage: "old",
    access: [{ via: "rag", target: "Qdrant", collection: "Contracts" }], required_roles: ["legal"],
  });
  await map.draftFor("Contracts");
  assert.equal(map.ed.mode, "edit");
  assert.equal(map.ed.f.system, "Contracts (purchasing)");
  assert.deepEqual(map.ed.f.required_roles, ["legal"]);
  assert.equal(map.ed.f.coverage, "Supplier contracts and their terms.");
  assert.deepEqual(map.ed.f.example_queries, ["When does the contract end?"]);
  assert.equal(map.edDirty(), true);
  assert.equal(map.saveBlocked(), true);
});

test("the page drafts once per click: it drops ?draft_collection= from the address", async () => {
  const replaced = [];
  const page = {
    ...doc,
    location: {
      href: "https://manager.example/knowledge-map?tab=x&draft_collection=Contracts#top",
      search: "?tab=x&draft_collection=Contracts",
    },
    defaultView: { history: { state: { kept: true }, replaceState: (...args) => replaced.push(args) } },
  };
  const drafts = [];
  const map = createKnowledgeMap(DRAFT_T, {
    doc: page,
    fetchImpl: async (url, options) => {
      if (url === "/api/v1/knowledge-map") return reply(200, { entries: [], findings: [], warnings: [], files: [] });
      if (url === "/api/v1/knowledge-map/drafts/collection") drafts.push(JSON.parse(options.body));
      return reply(409, { detail: "not now" });
    },
  });
  map.$nextTick = () => {};
  await map.start();
  assert.deepEqual(replaced, [[{ kept: true }, "", "/knowledge-map?tab=x#top"]]);
  assert.equal(drafts.length, 1);
});

test("without ?draft_collection= the page leaves the address alone and drafts nothing", async () => {
  const replaced = [];
  const page = {
    ...doc,
    location: { href: "https://manager.example/knowledge-map", search: "" },
    defaultView: { history: { state: null, replaceState: (...args) => replaced.push(args) } },
  };
  const urls = [];
  const map = createKnowledgeMap(DRAFT_T, {
    doc: page,
    fetchImpl: async (url) => {
      urls.push(url);
      return reply(200, { entries: [], findings: [], warnings: [], files: [] });
    },
  });
  map.$nextTick = () => {};
  await map.start();
  assert.deepEqual(replaced, []);
  assert.ok(!urls.includes("/api/v1/knowledge-map/drafts/collection"));
});

test("a refused draft says why and opens nothing", async () => {
  const sent = [];
  const map = createKnowledgeMap(DRAFT_T, {
    doc,
    fetchImpl: async (url, options) => { sent.push(url); return reply(409, { detail: "model not cleared" }); },
  });
  await map.draftFor("Contracts");
  assert.equal(map.ed, null);
  assert.equal(map.message, "No draft: model not cleared");
  assert.equal(map.messageClass, "alert-error");
});

test("the marker of the render is not offered as a role", () => {
  const { map } = setup();
  map.entries = [
    { id: "a", required_roles: [NO_ROLE], access: [{ required_roles: [NO_ROLE, "staff"] }] },
    { id: "b", required_roles: ["legal"], access: [] },
  ];
  assert.deepEqual(map.allRoles(), ["legal", "staff", "user"]);
  assert.equal(map.rolesText(map.entries[0]), NO_ROLE);
});

test("the access paths of a reference are sent back although the form shows none", () => {
  const { map } = setup();
  const access = [{ via: "none", location: "binder", required_roles: ["legal"] }];
  map.openEditor({ f: map.toForm({ kind: "reference", system: "Binder", access }) });
  assert.deepEqual(map.fieldsOut().access, access);
  map.openEditor({ f: map.toForm({ kind: "reference", system: "Binder" }) });
  assert.equal("access" in map.fieldsOut(), false);
});

test("a role typed but not confirmed with Enter is saved with the entry", async () => {
  const { map, sent } = setup(() => reply(202, { job_id: "j1" }));
  map.follow = async () => true;
  map.openEditor({ id: "a.b", f: map.toForm({ required_roles: ["hr"] }) });
  map.ed.f.required_roles.splice(0, 1);
  map.ed.newRole = " legal ";
  await map.saveEditor();
  assert.deepEqual(JSON.parse(sent[0].options.body).fields.required_roles, ["legal"]);
});

test("a refused decision reloads the list and keeps the reason", async () => {
  const answers = [
    () => reply(409, { detail: "changed, so it was not accepted" }),
    () => reply(200, { suggestions: [{ id: "bbbbbbbbbbbb", kind: "example_query" }] }),
  ];
  const { map, sent } = setup(() => answers.shift()());
  map.suggestions = [{ id: "aaaaaaaaaaaa", kind: "example_query", confirmed: true }];
  await map.decide(map.suggestions[0], "accepted");
  assert.equal(sent[1].url, "/api/v1/knowledge-map/suggestions?days=28");
  assert.deepEqual(map.suggestions.map((s) => s.id), ["bbbbbbbbbbbb"]);
  assert.match(map.message, /not accepted/);
  assert.equal(map.busy, false);
});

test("an own entry with an override is edited like an adjusted one", () => {
  const { map } = setup();
  map.openEditor({ mode: "edit", id: "own.canteen", origin: "own", adjusted: true, overridden: ["example_queries"],
    f: { ...map.blankForm(), system: "Canteen" } });
  assert.equal(map.adjusts(), true);
  assert.match(map.yamlPreview(), /^sources:\n  own\.canteen:/);
  map.openEditor({ mode: "edit", id: "own.canteen", origin: "own", adjusted: false, overridden: [], f: { ...map.blankForm(), system: "Canteen" } });
  assert.equal(map.adjusts(), false);
  assert.match(map.yamlPreview(), /^sources:\n  - id: /m);
  map.openEditor({ mode: "edit", id: "wiki.main", origin: "declared", overridden: [], f: { ...map.blankForm(), system: "Wiki" } });
  assert.equal(map.adjusts(), true);
});

test("an own entry with any override names what it holds and can drop it whole", async () => {
  const { map, sent } = setup(() => reply(202, { job_id: "j1" }));
  map.follow = async () => true;
  map.editEntry = async () => {};
  map.T.ed_adjust_fields = "holds: {fields}";
  map.T.ed_adjust_empty = "empty";
  map.T.ed_adjust_ask = "goes: {fields}";
  map.openEditor({ mode: "edit", id: "own.canteen", origin: "own", adjusted: false, adjustment: ["counter_examples", "owner"], revision: "r1",
    f: { ...map.blankForm(), system: "Canteen" } });
  assert.equal(map.hasAdjustment(), true);
  assert.equal(map.adjustmentText(), "holds: counter_examples, owner");
  assert.equal(map.resetAllText(), "goes: counter_examples, owner");
  await map.resetAll();
  assert.equal(sent[0].url, "/api/v1/knowledge-map/entries/own.canteen/adjustment");
  assert.equal(sent[0].options.method, "DELETE");
  assert.deepEqual(JSON.parse(sent[0].options.body), { revision: "r1" });
  map.openEditor({ mode: "edit", id: "own.canteen", origin: "own", adjustment: [], f: { ...map.blankForm() } });
  assert.equal(map.adjustmentText(), "empty");
  map.openEditor({ mode: "edit", id: "own.canteen", origin: "own", f: { ...map.blankForm() } });
  assert.equal(map.hasAdjustment(), false);
  map.openEditor({ mode: "edit", id: "wiki.main", origin: "declared", adjustment: null, f: { ...map.blankForm() } });
  assert.equal(map.hasAdjustment(), false);
});

test("removing the adjustment warns before unsaved changes are lost", async () => {
  const { map, sent } = setup(() => reply(202, { job_id: "j1" }));
  map.follow = async () => true;
  map.editEntry = async () => {};
  map.openEditor({ mode: "edit", id: "own.canteen", origin: "own", adjustment: ["owner"], revision: "r1",
    f: { ...map.blankForm(), system: "Canteen" } });
  map.ed.f.system = "Canteen South";
  await map.resetAll();
  assert.equal(sent.length, 0);
  await map.resetAll();
  assert.equal(sent[0].options.method, "DELETE");
});

function telemetryLine(telemetry, live, mode) {
  const { map } = setup();
  map.telemetry = telemetry;
  map.usage = live === undefined ? { totals: {} } : { totals: {}, telemetry: { retention_days: live, learning_mode: mode } };
  return map.telemetryLine();
}

test("the telemetry line names the days and the source the render reports", () => {
  assert.equal(telemetryLine({ retention_days: 14, source: "explicit" }, 14),
    "Question texts are kept for 14 days. The operator has set this.");
  assert.equal(telemetryLine({ retention_days: 0, source: "explicit" }, 0),
    "No question texts are recorded. The operator has set this.");
  assert.equal(telemetryLine({ retention_days: 0, source: "professional_secrecy" }, 0),
    "No question texts are recorded. The installation works under professional secrecy.");
  assert.equal(telemetryLine({ retention_days: 30, source: "default" }, 30),
    "Question texts are kept for 30 days. This is the standard setting.");
});

test("without the render's block the line stays empty; without a server value the render's value shows", () => {
  assert.equal(telemetryLine(null, 30), "");
  assert.equal(telemetryLine({ retention_days: 30, source: "default" }), "Question texts are kept for 30 days. This is the standard setting.");
});

test("a value that is no number is said so, and the server's value stays the one in effect", () => {
  assert.equal(telemetryLine({ retention_days: null, source: "explicit" }), "The value in the settings is not a number.");
  assert.equal(telemetryLine({ retention_days: null, source: "explicit" }, 30),
    "Question texts are kept for 30 days. The value in the settings is not a number.");
});

test("another value on the server is the one in effect and a restart is due", () => {
  assert.equal(telemetryLine({ retention_days: 0, source: "professional_secrecy" }, 30),
    "Question texts are kept for 30 days. The settings now say: record nothing. That applies after the map server is restarted.");
  assert.equal(telemetryLine({ retention_days: 7, source: "explicit" }, 0),
    "No question texts are recorded. The settings now say: 7 days. That applies after the map server is restarted.");
});

test("the telemetry line says what the learning mode keeps", () => {
  const set = { retention_days: 30, source: "default" };
  assert.equal(telemetryLine(set, 30, "off"),
    "No question texts are recorded, only results without text, for 30 days. This is the standard setting.");
  assert.equal(telemetryLine(set, 30, "aggregate"),
    "Kept 30 days, masked; names can be included. This is the standard setting.");
  assert.equal(telemetryLine(set, 30, "full"), "Kept 30 days, word for word. This is the standard setting.");
  assert.equal(telemetryLine({ retention_days: 0, source: "explicit" }, 0, "off"),
    "No question texts are recorded. The operator has set this.");
});

test("a server that records nothing is not said to keep question texts", () => {
  const { map } = setup();
  map.telemetry = { retention_days: 30, source: "default" };
  map.usage = { totals: {}, telemetry: { enabled: false, retention_days: 30, learning_mode: "aggregate" } };
  assert.equal(map.telemetryLine(), "No question texts are recorded.");
});

test("the usage tab asks for the chosen period and names what the list lacks", async () => {
  const { map, sent } = setup();
  map.setDays(30);
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.ok(sent.some((s) => s.url === "/api/v1/knowledge-map/stats?days=30"));
  assert.equal(
    map.csvHref(),
    "/api/v1/knowledge-map/unmatched.csv?days=30&confirm_no_personal_data=true",
  );
  map.usage = { telemetry: { retention_days: 30, min_profiles: 5 } };
  assert.equal(map.coverageNote(), "");
  assert.match(map.floorText(), /at least 5 different/);
  map.usage = { telemetry: { retention_days: 7 } };
  assert.match(map.coverageNote(), /7 days/);
  map.usage = { telemetry: { enabled: false, retention_days: 0 } };
  assert.equal(map.coverageNote(), T.cover_off);
  map.usage = { telemetry: { retention_days: 30, learning_mode: "off" } };
  assert.equal(map.coverageNote(), T.cover_learning_off);
  map.usage = {};
  assert.equal(map.coverageNote(), T.cover_unknown);
  map.days = 14;
  assert.equal(map.coverageNote(), "");
});

test("only the last answer after a quick change of period is shown", async () => {
  const pending = {};
  const map = createKnowledgeMap(T, {
    doc,
    fetchImpl: (url) => new Promise((resolve) => { pending[url] = resolve; }),
  });
  map.setDays(30);
  map.setDays(14);
  pending["/api/v1/knowledge-map/stats?days=14"](reply(200, { window_days: 14 }));
  await new Promise((resolve) => setTimeout(resolve, 0));
  pending["/api/v1/knowledge-map/eval/history"]?.(reply(200, {}));
  pending["/api/v1/knowledge-map/stats?days=30"](reply(200, { window_days: 30 }));
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(map.usage.window_days, 14);
});

test("the download waits for the tick box and shows an error instead of saving it", async () => {
  const { map, sent } = setup(() => reply(503, { detail: "The AI map server refused the admin token." }));
  await map.downloadCsv();
  assert.equal(sent.length, 0);
  map.csvConfirmed = true;
  await map.downloadCsv();
  assert.equal(sent.length, 1);
  assert.equal(map.messageClass, "alert-error");
  assert.match(map.message, /refused the admin token/);
});

test("a successful download is saved from the blob under the server's file name", async () => {
  const clicked = [];
  const link = { click() { clicked.push(link); }, remove() {} };
  const saved = {
    ...doc,
    createElement: () => link,
    body: { appendChild() {} },
  };
  const map = createKnowledgeMap(T, {
    doc: saved,
    fetchImpl: async () => ({
      ok: true,
      status: 200,
      blob: async () => new Blob(["question\r\n"]),
      headers: { get: () => 'attachment; filename="knowledge-map-unmatched-14d-20261226.csv"' },
    }),
  });
  map.csvConfirmed = true;
  await map.downloadCsv();
  assert.equal(clicked.length, 1);
  assert.equal(link.download, "knowledge-map-unmatched-14d-20261226.csv");
  assert.equal(map.message, "");
});

test("a tick does not carry over to another period or a reloaded list", async () => {
  const { map } = setup();
  map.csvConfirmed = true;
  map.setDays(30);
  assert.equal(map.csvConfirmed, false);
  await new Promise((resolve) => setTimeout(resolve, 0));
  map.csvConfirmed = true;
  map.showUsage();
  assert.equal(map.csvConfirmed, false);
});
