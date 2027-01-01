// The Sources page's dialogs and the move of a credential into the connection registry
// (pages/ingest-sources-components.js) against a stand-in request.
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  createDeleteSource,
  createMoveCredential,
  createSourceEditor,
  createSourceTest,
  groupPathProblem,
  mapRows,
  rowsMap,
  takesRights,
} from "../../src/app/static/js/pages/ingest-sources-components.js";

const TEXTS = {
  notFound: "{name} (not found)",
  sourceNewTitle: "New source",
  sourceEditTitle: "Source {name}",
  sourceUsedBy: "Used by {jobs}.",
  sourceSaved: "Source <b>{name}</b> saved",
  sourceDeleted: "Source <b>{name}</b> deleted",
  groupEmpty: "empty",
  groupNotPath: "not a path",
  groupMissing: "missing",
  groupFound: "found",
  groupsNotChecked: "Only the form was checked: {reason}",
  groupsAdded: "{count} added",
  groupsNoneNew: "none new",
  testDefinitionOk: "definition ok",
  testProblems: "{count} problems",
  testIngesterOk: "ingester ok",
  testIngesterRefused: "ingester refuses",
  testIngesterNotAsked: "not asked: {note}",
  testServed: "served",
  testNotServed: "not served",
  testServedUnknown: "unknown",
  testReachNotAvailable: "reach: not available",
  testDryRun: "dry run: {jobs}",
  testNoJob: "no job",
  moveUsedBy: "Used by {used}.",
  moveHostMismatch: "{host} is not {hosts}",
  moveNotEncrypted: "not encrypted",
  moveDone: "<b>{name}</b> moved as <b>{account}</b>",
};

const FORMS = [
  { type: "webdav", fields: [{ key: "url", kind: "url" }, { key: "vendor", kind: "select", default: "other" }, { key: "pass", kind: "secret" }] },
  { type: "local", fields: [{ key: "path", kind: "folder" }] },
];

function setup(answers = {}) {
  const sent = [];
  const toasts = [];
  const told = [];
  const env = {
    texts: TEXTS,
    request: async (method, url, body) => {
      sent.push({ method, url, body });
      const answer = answers[`${method} ${url}`];
      return typeof answer === "function" ? answer(body) : answer || { ok: true, data: {} };
    },
    toast: (level, html) => toasts.push([level, html]),
    sourcesChanged: () => told.push("sources"),
    credentialsChanged: () => told.push("credentials"),
  };
  return { env, sent, toasts, told };
}

function component(made) {
  made.$root = { open: false, showModal() { this.open = true; }, close() { this.open = false; } };
  made.$nextTick = (fn) => fn();
  return made;
}

const ING = "/api/v1/rag/ingest";

test("the group map goes to rows and back, blank rows dropped", () => {
  const rows = mapRows({ Finance: "/staff/finance", Legal: "" });
  assert.deepEqual(rows.map((r) => r.from), ["Finance", "Legal"]);
  rows.push({ from: "  ", to: "/x" });
  rows.push({ from: " HR ", to: " /staff/hr " });
  assert.deepEqual(rowsMap(rows), { Finance: "/staff/finance", Legal: "", HR: "/staff/hr" });
});

test("an identity provider group is a full path", () => {
  assert.equal(groupPathProblem("/staff/finance", TEXTS), "");
  assert.equal(groupPathProblem("finance", TEXTS), "not a path");
  assert.equal(groupPathProblem("/a//b", TEXTS), "not a path");
  assert.equal(groupPathProblem(" ", TEXTS), "empty");
  assert.equal(takesRights({ type: "webdav", vendor: "nextcloud" }), true);
  assert.equal(takesRights({ type: "webdav", vendor: "other" }), false);
});

test("the editor opens a source, keeps its rights and saves after the check", async () => {
  const { env, sent, toasts, told } = setup({
    [`GET ${ING}/sources/cloud/editor`]: {
      ok: true,
      data: {
        name: "cloud", etag: "e1", jobs: ["finance"],
        state: { type: "webdav", url: "https://c/remote.php/dav/files/u", vendor: "nextcloud", pass: "QI_SECRET_DAV",
                 rclone_flags: [], rights: { provider: "nextcloud", group_map: { Finance: "/staff/finance" }, timeout_seconds: 30 } },
      },
    },
    [`POST ${ING}/sources/validate`]: { ok: true, data: { ok: true, issues: [] } },
    [`PUT ${ING}/sources/cloud`]: { ok: true, data: { name: "cloud", applied: true, note: "" } },
  });
  const editor = component(createSourceEditor(env, { forms: FORMS, credentials: [{ name: "QI_SECRET_DAV" }], rights: true }));
  await editor.openSource({ name: "cloud" });

  assert.equal(editor.$root.open, true);
  assert.equal(editor.title(), "Source cloud");
  assert.equal(editor.usedBy(), "Used by finance.");
  assert.equal(editor.showsRights(), true);
  editor.addRow();
  editor.rows[1].from = "Legal";
  editor.rows[1].to = "/staff/legal";
  await editor.save();

  const put = sent.find((s) => s.method === "PUT");
  assert.equal(put.body.etag, "e1");
  assert.deepEqual(put.body.source.rights, {
    provider: "nextcloud", group_map: { Finance: "/staff/finance", Legal: "/staff/legal" }, timeout_seconds: 30,
  });
  assert.equal(editor.$root.open, false);
  assert.deepEqual(toasts[0], ["success", "Source <b>cloud</b> saved"]);
  assert.deepEqual(told, ["sources"]);
});

test("problems of the check stay in the dialog and nothing is saved", async () => {
  const { env, sent } = setup({
    [`GET ${ING}/sources/new/editor`]: { ok: true, data: { name: "", etag: "", jobs: [], state: { type: "local", path: "" } } },
    [`POST ${ING}/sources/validate`]: { ok: true, data: { ok: false, issues: [{ field: "sources.x.path", message: "bad" }] } },
  });
  const editor = component(createSourceEditor(env, { forms: FORMS, credentials: [], rights: false }));
  await editor.openSource({});
  editor.name = "x";
  await editor.save();
  assert.equal(editor.issueText(editor.issues[0]), "sources.x.path: bad");
  assert.ok(!sent.some((s) => s.method === "POST" && s.url === `${ING}/sources`));
  assert.equal(editor.canRights(), false, "a local source takes no rights");
});

test("the group check marks found and missing groups, or says it could not ask", async () => {
  const { env } = setup({
    [`POST ${ING}/groups/check`]: { ok: true, data: { checked: true, groups: { "/staff/finance": true, "/staff/x": false } } },
  });
  const editor = component(createSourceEditor(env, { forms: FORMS, credentials: [], rights: true }));
  editor.rows = [{ from: "Finance", to: "/staff/finance", state: "" }, { from: "X", to: "/staff/x", state: "" }, { from: "Y", to: "bad", state: "" }];
  await editor.checkGroups();
  assert.equal(editor.rowState(editor.rows[0]), "found");
  assert.equal(editor.rowMissing(editor.rows[1]), true);
  assert.equal(editor.rowProblem(editor.rows[2]), "not a path");

  const other = setup({ [`POST ${ING}/groups/check`]: { ok: true, data: { checked: false, reason: "no Keycloak", groups: {} } } });
  const second = component(createSourceEditor(other.env, { forms: FORMS, credentials: [], rights: true }));
  second.rows = [{ from: "A", to: "/a", state: "" }];
  await second.checkGroups();
  assert.equal(second.checkNote, "Only the form was checked: no Keycloak");
});

test("groups the last run met are added as rows to map", async () => {
  const { env } = setup({
    [`GET ${ING}/jobs/finance/rights`]: { ok: true, data: { rights: { nextcloud_groups: ["Finance", "Board"], unmapped_groups: ["Board"] } } },
  });
  const editor = component(createSourceEditor(env, { forms: FORMS, credentials: [], rights: true }));
  editor.jobs = ["finance"];
  editor.rows = [{ from: "Finance", to: "/staff/finance", state: "" }];
  await editor.loadGroups();
  assert.deepEqual(editor.rows.map((r) => r.from), ["Finance", "Board"]);
  assert.equal(editor.checkNote, "1 added");
});

test("the connection test says what it checked and that it cannot reach the server", async () => {
  const { env } = setup({
    [`POST ${ING}/sources/cloud/test`]: {
      ok: true,
      data: { name: "cloud", ok: true, issues: [], ingester_ok: true, ingester_note: "", served: true, reach: "not_available", jobs: ["finance"] },
    },
  });
  const check = component(createSourceTest(env));
  await check.run({ name: "cloud" });
  assert.equal(check.done(), true);
  assert.equal(check.definitionText(), "definition ok");
  assert.equal(check.ingesterText(), "ingester ok");
  assert.equal(check.servedText(), "served");
  assert.equal(check.reachText(), "reach: not available");
  assert.equal(check.dryRunText(), "dry run: finance");
  assert.equal(check.jobLink(), "/ingest/jobs/finance");
});

test("delete sends the version it saw and a refusal stays in the dialog", async () => {
  const { env, sent, told } = setup({
    [`DELETE ${ING}/sources/cloud?etag=e1`]: { ok: false, error: "still used by finance" },
  });
  const remove = component(createDeleteSource(env));
  remove.open({ name: "cloud", etag: "e1" });
  await remove.submit();
  assert.equal(sent[0].url, `${ING}/sources/cloud?etag=e1`);
  assert.equal(remove.error, "still used by finance");
  assert.equal(remove.$root.open, true);
  assert.deepEqual(told, []);
});

test("a deleted source is announced, with the operator's command when the allow list did not follow", async () => {
  const { env, toasts, told } = setup({
    [`DELETE ${ING}/sources/cloud`]: { ok: true, data: { name: "cloud", egress: true, egress_note: "" } },
    [`DELETE ${ING}/sources/old`]: {
      ok: true, data: { name: "old", egress: false, egress_note: "run <papaia-ctl rag egress>" },
    },
  });
  const remove = component(createDeleteSource(env));
  remove.open({ name: "cloud" });
  await remove.submit();
  remove.open({ name: "old" });
  await remove.submit();
  assert.deepEqual(toasts, [
    ["success", "Source <b>cloud</b> deleted"],
    ["warning", "Source <b>old</b> deleted run &lt;papaia-ctl rag egress&gt;"],
  ]);
  assert.deepEqual(told, ["sources", "sources"]);
});

test("the move plans first, proposes the target of the same server and moves", async () => {
  const { env, sent, toasts, told } = setup({
    [`GET ${ING}/secrets/QI_SECRET_DAV/move`]: {
      ok: true, data: { name: "QI_SECRET_DAV", problem: "", field: "pass", protocol: "webdav", user: "svc", used_by: ["source:cloud"], hosts: ["cloud.example.org"], servers: [{ host: "cloud.example.org", port: 443 }] },
    },
    [`GET ${ING}/registry/accounts?type=webdav`]: {
      ok: true, data: { available: true, reason: "", accounts: [], targets: [{ id: "t0", host: "other", protocol: "webdav" }, { id: "t1", host: "cloud.example.org", protocol: "webdav", port: 443, tls: true }] },
    },
    [`POST ${ING}/secrets/QI_SECRET_DAV/move`]: { ok: true, data: { account: "acc1" } },
  });
  const move = component(createMoveCredential(env));
  await move.open({ name: "QI_SECRET_DAV" });
  assert.equal(move.target, "t1");
  assert.equal(move.username, "svc");
  assert.equal(move.hostWarning(), "");
  assert.equal(move.usedByText(), "Used by source:cloud.");
  move.target = "t0";
  assert.equal(move.hostWarning(), "other is not cloud.example.org");
  move.target = "t1";
  assert.equal(move.canMove(), true);
  await move.submit();
  assert.deepEqual(sent.at(-1).body, { target: "t1", label: "QI_SECRET_DAV", username: "svc", path: "" });
  assert.deepEqual(toasts[0], ["success", "<b>QI_SECRET_DAV</b> moved as <b>acc1</b>"]);
  assert.deepEqual(told, ["credentials"]);
});

test("a target is chosen in advance only where there is no doubt", async () => {
  const good = { id: "good", host: "cloud.example.org", protocol: "webdav", port: 443, class_title: "Personal data", tls: true };
  const open = { ...good, id: "open", class_title: "Internal", tls: false };
  const here = [{ host: "cloud.example.org", port: 443 }];
  const chosen = async (targets, servers) => {
    const { env } = setup({
      [`GET ${ING}/secrets/QI_SECRET_DAV/move`]: { ok: true, data: { problem: "", protocol: "webdav", used_by: ["x"], hosts: ["cloud.example.org"], servers } },
      [`GET ${ING}/registry/accounts?type=webdav`]: { ok: true, data: { available: true, targets } },
    });
    const move = component(createMoveCredential(env));
    await move.open({ name: "QI_SECRET_DAV" });
    assert.equal(move.canMove(), move.target !== "");
    return move.target;
  };
  assert.equal(await chosen([good], here), "good");
  assert.equal(await chosen([{ ...good, host: "Cloud.Example.org" }], here), "good");
  // Two for one server, in either order; an unencrypted one; one that does not say.
  assert.equal(await chosen([open, good], here), "");
  assert.equal(await chosen([good, { ...good, id: "twin" }], here), "");
  assert.equal(await chosen([open], here), "");
  assert.equal(await chosen([{ ...good, tls: undefined }], here), "");
  // Another port or host, also as the only target; sources of two servers; no server or port.
  assert.equal(await chosen([{ ...good, port: 8443 }], here), "");
  assert.equal(await chosen([{ ...good, host: "other" }], here), "");
  assert.equal(await chosen([good], [...here, { host: "two.example.org", port: 443 }]), "");
  assert.equal(await chosen([good], [...here, { host: "", port: null }]), "");
  assert.equal(await chosen([good], [{ host: "", port: null }]), "");
  assert.equal(await chosen([good], []), "");
  assert.equal(await chosen([good], undefined), "");
  assert.equal(await chosen([{ ...good, port: null }], [{ host: "cloud.example.org", port: null }]), "");

  const move = component(createMoveCredential(setup({}).env));
  move.plan = { hosts: ["Cloud.example.org"] };
  move.targets = [{ ...good, host: "cloud.Example.org" }, { ...good, id: "else", host: "other" }];
  move.target = "good";
  assert.equal(move.hostWarning(), "");
  move.target = "else";
  assert.equal(move.hostWarning(), "other is not Cloud.example.org");
  assert.equal(move.targetLabel(good), "cloud.example.org:443 (webdav) · Personal data");
  assert.equal(move.targetLabel(open), "cloud.example.org:443 (webdav) · Internal · not encrypted");
});

test("a credential that cannot move, or a registry that cannot be used, offers no move", async () => {
  const { env } = setup({
    [`GET ${ING}/secrets/QI_SECRET_S3/move`]: { ok: true, data: { problem: "an access key id", used_by: [], hosts: [] } },
  });
  const move = component(createMoveCredential(env));
  await move.open({ name: "QI_SECRET_S3" });
  assert.equal(move.problem(), "an access key id");
  assert.equal(move.canMove(), false);

  const other = setup({
    [`GET ${ING}/secrets/QI_SECRET_DAV/move`]: { ok: true, data: { problem: "", protocol: "webdav", used_by: ["x"], hosts: [] } },
    [`GET ${ING}/registry/accounts?type=webdav`]: { ok: true, data: { available: false, reason: "no role" } },
  });
  const second = component(createMoveCredential(other.env));
  await second.open({ name: "QI_SECRET_DAV" });
  assert.equal(second.reason, "no role");
  assert.equal(second.canMove(), false);
});

test("saving without the rights feature keeps the rights the source has", async () => {
  const rights = { provider: "nextcloud", group_map: { Finance: "/staff/finance" }, timeout_seconds: 30 };
  const state = { type: "webdav", url: "https://c/remote.php/dav/files/u", vendor: "nextcloud", rclone_flags: [], rights: rights };
  const { env } = setup({
    [`GET ${ING}/sources/cloud/editor`]: { ok: true, data: { name: "cloud", etag: "e1", jobs: [], state: state } },
  });
  const editor = component(createSourceEditor(env, { forms: FORMS, credentials: [], rights: false }));
  await editor.openSource({ name: "cloud" });
  assert.deepEqual(editor.state().rights, rights);
  editor.source.vendor = "other";
  assert.equal(editor.state().rights, null, "a source that takes no rights loses them");
});
