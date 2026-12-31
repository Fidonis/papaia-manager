// The dialogs of the Users page (pages/users-dialogs.js) against stand-ins for the request,
// the toaster, the list and the window events: what each sends, what it tells, and that the
// temporary password leaves nothing behind.
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  createUserDialogs,
  usersAgo,
  usersWhen,
} from "../../src/app/static/js/pages/users-dialogs.js";

const TEXTS = {
  justNow: "just now",
  mailNoServer: "No mail server.",
  mailNoAddress: "No address.",
  userCreatedLinkSent: "User <b>{username}</b> created. Link sent.",
  userCreatedMailFailed: "User <b>{username}</b> was created, but the email was not sent:",
  userCreated: "User <b>{username}</b> created.",
  rolesSaved: "Roles of <b>{username}</b> saved.",
  sessionEnded: "Session ended.",
  sessionsEnded: "All sessions of <b>{username}</b> ended.",
  linkSent: "A link was sent to <b>{username}</b>.",
  accountEnabled: "Account <b>{username}</b> enabled.",
  accountDisabled: "Account <b>{username}</b> disabled.",
  chatsCleared: "The chats of <b>{username}</b> were cleared.",
  chatsClearFailed: 'The chats of <b>{username}</b> could not be cleared. <a href="{href}">View log</a>',
  subThreadsOne: "including {count} sub-thread",
  subThreadsOther: "including {count} sub-threads",
  filesFailedOne: "{count} file could not be removed.",
  filesFailedOther: "{count} files could not be removed.",
  librechatCleared: "The LibreChat chats of {username} were cleared.",
  librechatClearFailed: "The LibreChat chats of {username} could not be cleared.",
  workCleared: "The workplace history of {username} was cleared.",
  workClearFailed: "The workplace history of {username} could not be cleared.",
  viewLog: "View log",
  skippedOne: "{count} conversation would be kept.",
  skippedOther: "{count} conversations would be kept.",
  skippedDoneOne: "{count} conversation was kept.",
  skippedDoneOther: "{count} conversations were kept.",
};

function setup(answers = {}, { smtp = true } = {}) {
  const sent = [];
  const timers = [];
  const shown = [];
  const events = [];
  let reloads = 0;
  const dialogs = createUserDialogs({
    request: async (method, url, body) => {
      sent.push({ method, url, body });
      const answer = answers[`${method} ${url}`];
      return answer === undefined ? { ok: true, data: null } : answer;
    },
    toast: (type, html) => shown.push([type, html]),
    reload: () => {
      reloads += 1;
    },
    announce: (name, detail) => events.push([name, detail]),
    smtp: () => smtp,
    texts: TEXTS,
    copyText: async () => {},
    now: () => Date.parse("2026-11-23T12:00:00Z"),
    later: (fn, ms) => timers.push([fn, ms]),
    lang: "en",
  });
  return { dialogs, sent, shown, events, timers, reloads: () => reloads };
}

// A component as Alpine would hold it, with a dialog that records whether it is open.
function mount(component) {
  const root = {
    open: false,
    showModal() {
      this.open = true;
    },
    close() {
      this.open = false;
    },
    querySelector: () => ({ select() {} }),
  };
  return Object.assign(component, { $root: root });
}

const ROLES = { ok: true, data: { roles: [
  { name: "user", default: true, description: "" },
  { name: "sales", default: false, description: "Sales" },
] } };  // prettier-ignore

test("a new user starts with the dashboard role ticked and sends what was chosen", async () => {
  const { dialogs, sent, shown, reloads } = setup({
    "GET /api/v1/users/roles": ROLES,
    "POST /api/v1/users": { ok: true, data: { username: "jane", email_sent: false } },
  });
  const dialog = mount(dialogs.newUser());
  await dialog.open();
  assert.equal(dialog.$root.open, true);
  assert.deepEqual(dialog.selected, { user: true, sales: false });
  dialog.username = " jane ";
  dialog.email = "jane@example.test";
  dialog.credential = "none";
  dialog.selected.sales = true;
  await dialog.submit();
  assert.deepEqual(sent.at(-1), {
    method: "POST",
    url: "/api/v1/users",
    body: {
      username: "jane", email: "jane@example.test", first_name: "", last_name: "",
      credential: "none", roles: ["user", "sales"],
    },
  });  // prettier-ignore
  assert.equal(dialog.$root.open, false);
  assert.equal(reloads(), 1);
  assert.deepEqual(shown, [["success", "User <b>jane</b> created."]]);
});

test("a temporary password goes to the secret dialog, not into a toast", async () => {
  const { dialogs, shown, events } = setup({
    "GET /api/v1/users/roles": ROLES,
    "POST /api/v1/users": { ok: true, data: { username: "jane", temporary_password: "pw-1" } },
  });
  const dialog = mount(dialogs.newUser());
  await dialog.open();
  dialog.username = "jane";
  await dialog.submit();
  assert.deepEqual(events, [["user-secret", { username: "jane", password: "pw-1", created: true }]]);
  assert.deepEqual(shown, []);
});

test("a mail that was not sent is told with the server's reason escaped", async () => {
  const { dialogs, shown } = setup({
    "GET /api/v1/users/roles": ROLES,
    "POST /api/v1/users": { ok: true, data: { username: "jane", email_error: "<smtp> down" } },
  });
  const dialog = mount(dialogs.newUser());
  await dialog.open();
  dialog.username = "jane";
  await dialog.submit();
  assert.deepEqual(shown, [
    ["warning", "User <b>jane</b> was created, but the email was not sent: &lt;smtp&gt; down"],
  ]);
});

test("a refused new user keeps the dialog open and reloads the list", async () => {
  const { dialogs, reloads } = setup({
    "GET /api/v1/users/roles": ROLES,
    "POST /api/v1/users": { ok: false, error: "taken" },
  });
  const dialog = mount(dialogs.newUser());
  await dialog.open();
  await dialog.submit();
  assert.equal(dialog.error, "taken");
  assert.equal(dialog.$root.open, true);
  assert.equal(reloads(), 1);
});

test("an email link needs a mail server and an address", async () => {
  const off = mount(setup({ "GET /api/v1/users/roles": ROLES }, { smtp: false }).dialogs.newUser());
  await off.open();
  off.email = "jane@example.test";
  assert.equal(off.canMail(), false);
  assert.equal(off.mailBlocked(), "No mail server.");
  const on = mount(setup({ "GET /api/v1/users/roles": ROLES }).dialogs.newUser());
  await on.open();
  assert.equal(on.mailBlocked(), "No address.");
  on.email = "jane@example.test";
  assert.equal(on.canMail(), true);
  assert.equal(on.mailBlocked(), "");
});

test("the secret dialog forgets the password when it closes", () => {
  const { dialogs } = setup();
  const dialog = mount(dialogs.secretDialog());
  dialog.open({ username: "jane", password: "pw-1", created: true });
  assert.equal(dialog.$root.open, true);
  assert.equal(dialog.password, "pw-1");
  dialog.clear();
  assert.equal(dialog.password, "");
  assert.equal(dialog.username, "");
});

test("the roles of a user are saved only as they were changed", async () => {
  const { dialogs, sent, shown, reloads } = setup({
    "GET /api/v1/users/u%2F1/roles": { ok: true, data: { roles: [
      { name: "user", direct: true }, { name: "sales", direct: false },
    ] } },  // prettier-ignore
  });
  const dialog = mount(dialogs.editUserRoles());
  await dialog.open({ id: "u/1", username: "ben" });
  assert.equal(dialog.dirty(), false);
  dialog.selected.sales = true;
  assert.equal(dialog.dirty(), true);
  await dialog.submit();
  assert.deepEqual(sent.at(-1), {
    method: "PUT", url: "/api/v1/users/u%2F1/roles", body: { roles: ["user", "sales"] },
  });  // prettier-ignore
  assert.deepEqual(shown, [["success", "Roles of <b>ben</b> saved."]]);
  assert.equal(reloads(), 1);
});

test("disabling an account sends enabled false and says so", async () => {
  const { dialogs, sent, shown } = setup();
  const dialog = mount(dialogs.toggleUser());
  dialog.open({ id: "u-2", username: "<ben>", enabled: true });
  assert.equal(dialog.enable, false);
  await dialog.submit();
  assert.deepEqual(sent, [{ method: "PUT", url: "/api/v1/users/u-2/enabled", body: { enabled: false } }]);
  assert.deepEqual(shown, [["success", "Account <b>&lt;ben&gt;</b> disabled."]]);
});

test("sessions are listed, ended one by one and all at once", async () => {
  const list = { ok: true, data: { sessions: [{ id: "s1", clients: [] }], is_self: false } };
  const { dialogs, sent, shown } = setup({ "GET /api/v1/users/u-2/sessions": list });
  const dialog = mount(dialogs.userSessions());
  await dialog.open({ id: "u-2", username: "ben" });
  assert.equal(dialog.sessions.length, 1);
  await dialog.end("s/1");
  assert.equal(sent[1].url, "/api/v1/users/u-2/sessions/s%2F1");
  await dialog.endAll();
  assert.deepEqual(shown, [
    ["success", "Session ended."],
    ["success", "All sessions of <b>ben</b> ended."],
  ]);
});

test("a temporary password reset hands the password to the secret dialog", async () => {
  const { dialogs, events, reloads } = setup({
    "POST /api/v1/users/u-2/password/temporary": {
      ok: true, data: { username: "ben", temporary_password: "pw-2" },
    },
  });  // prettier-ignore
  const dialog = mount(dialogs.resetPassword());
  dialog.open({ id: "u-2", username: "ben", email: "" });
  assert.equal(dialog.canMail(), false);
  await dialog.temporary();
  assert.deepEqual(events, [["user-secret", { username: "ben", password: "pw-2", created: false }]]);
  assert.equal(reloads(), 1);
});

test("a handled failure changes nothing on the dialog", async () => {
  const { dialogs, shown } = setup({ "PUT /api/v1/users/u-2/enabled": { ok: false, handled: true } });
  const dialog = mount(dialogs.toggleUser());
  dialog.open({ id: "u-2", username: "ben", enabled: false });
  await dialog.submit();
  assert.equal(dialog.error, "");
  assert.equal(dialog.$root.open, true);
  assert.deepEqual(shown, []);
});

test("times are told in the reader's words", () => {
  const now = Date.parse("2026-11-23T12:00:00Z");
  assert.equal(usersWhen(""), "—");
  assert.equal(usersAgo(null, now, "just now"), "—");
  assert.equal(usersAgo("2026-11-23T11:59:50Z", now, "just now"), "just now");
  // In the language of the browser, whatever it is where the tests run.
  const twoHours = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" }).format(-2, "hour");
  assert.equal(usersAgo("2026-11-23T10:00:00Z", now, "just now"), twoHours);
  assert.notEqual(usersWhen("2026-11-23T10:00:00Z"), "—");
});

// Clearing the chats of an account (the core's `librechat clear-history`): the dry run first,
// the deletion only from the dialog's button, confirmed, then the job until it ends.
const COUNTS = { conversations: 3, sub_threads: 1, messages: 40, files: 2, shared_links: 0, tool_calls: 0, files_failed: 0, empty: false };
const CHATS = "/api/v1/users/u%201/chat-history";

test("clearing chats shows the dry run, deletes only when confirmed and follows the job", async () => {
  const { dialogs, sent, shown, timers } = setup({
    [`GET ${CHATS}`]: { ok: true, data: { counts: COUNTS } },
    [`POST ${CHATS}/clear`]: { ok: true, data: { job_id: "j-5" } },
    [`GET ${CHATS}/jobs/j-5`]: { ok: true, data: { status: "running" } },
  });
  const dialog = mount(dialogs.clearChats());
  await dialog.open({ id: "u 1", username: "anna" });
  assert.equal(dialog.$root.open, true);
  assert.equal(dialog.chat.state, "confirm");
  assert.equal(dialog.chat.counts.messages, 40);
  assert.equal(dialog.subThreads(dialog.chat), "including 1 sub-thread");
  // Without the workplace's command the dialog is LibreChat's alone.
  assert.equal(dialog.work.offered, false);
  assert.equal(dialog.choosable(), false);
  assert.deepEqual(sent.map((r) => [r.method, r.url]), [["GET", CHATS]]);

  await dialog.submit();
  assert.deepEqual(sent[1], { method: "POST", url: `${CHATS}/clear`, body: { confirmed: true } });
  assert.equal(dialog.chat.state, "running");
  assert.equal(dialog.chat.jobId, "j-5");
  assert.equal(dialog.canDelete(), false);
  // Still running: asked again later.
  assert.equal(timers.length, 1);
  assert.equal(timers[0][1], 2000);
  assert.deepEqual(shown, []);
});

test("a cleared history is told; a failed one keeps its counts and links the log", async () => {
  const done = setup({
    [`GET ${CHATS}`]: { ok: true, data: { counts: COUNTS } },
    [`POST ${CHATS}/clear`]: { ok: true, data: { job_id: "j-5" } },
    [`GET ${CHATS}/jobs/j-5`]: { ok: true, data: { status: "succeeded", counts: { ...COUNTS, files_failed: 2 } } },
  });
  const ok = mount(done.dialogs.clearChats());
  await ok.open({ id: "u 1", username: "anna" });
  await ok.submit();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(ok.chat.state, "done");
  assert.equal(ok.chat.removed, true);
  assert.equal(ok.filesFailed(ok.chat), "2 files could not be removed.");
  assert.deepEqual(done.shown, [["success", "The chats of <b>anna</b> were cleared."]]);

  const bad = setup({
    [`GET ${CHATS}`]: { ok: true, data: { counts: COUNTS } },
    [`POST ${CHATS}/clear`]: { ok: true, data: { job_id: "j-6" } },
    [`GET ${CHATS}/jobs/j-6`]: { ok: true, data: { status: "failed", error: "LibreChat is not running." } },
  });
  const failed = mount(bad.dialogs.clearChats());
  await failed.open({ id: "u 1", username: "<b>x</b>" });
  await failed.submit();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(failed.chat.state, "failed");
  assert.equal(failed.chat.error, "LibreChat is not running.");
  // What the dry run found stays, and is not called removed.
  assert.equal(failed.chat.counts.messages, 40);
  assert.equal(failed.chat.removed, false);
  assert.equal(bad.shown[0][0], "error");
  assert.ok(bad.shown[0][1].includes("&lt;b&gt;x&lt;/b&gt;"));
  assert.ok(bad.shown[0][1].includes('href="/jobs/j-6"'));
});

test("a refused dry run or deletion is shown in the dialog, and nothing is deleted", async () => {
  const { dialogs, sent } = setup({
    [`GET ${CHATS}`]: { ok: false, error: "This account has no email address." },
  });
  const dialog = mount(dialogs.clearChats());
  await dialog.open({ id: "u 1", username: "anna" });
  assert.equal(dialog.chat.state, "failed");
  assert.equal(dialog.chat.error, "This account has no email address.");
  assert.equal(dialog.canDelete(), false);
  assert.equal(sent.length, 1);

  const refused = setup({
    [`GET ${CHATS}`]: { ok: true, data: { counts: COUNTS } },
    [`POST ${CHATS}/clear`]: { ok: false, error: "Busy." },
  });
  const other = mount(refused.dialogs.clearChats());
  await other.open({ id: "u 1", username: "anna" });
  await other.submit();
  assert.equal(other.chat.state, "confirm");
  assert.equal(other.chat.error, "Busy.");
  assert.equal(other.busy, false);
});

test("a dialog opened again ignores the answer meant for the one before", async () => {
  let release;
  const { dialogs } = setup({
    [`GET ${CHATS}`]: new Promise((resolve) => { release = resolve; }),
    ["GET /api/v1/users/u2/chat-history"]: { ok: true, data: { counts: { ...COUNTS, messages: 7 } } },
  });
  const dialog = mount(dialogs.clearChats());
  const first = dialog.open({ id: "u 1", username: "anna" });
  await dialog.open({ id: "u2", username: "ben" });
  release({ ok: true, data: { counts: COUNTS } });
  await first;
  assert.equal(dialog.username, "ben");
  assert.equal(dialog.chat.counts.messages, 7);
});

// With the workplace's `work clear-history`: two histories, each counted, chosen, deleted by a job
// of its own and reported on its own.
const WORK = "/api/v1/users/u%201/work-history";
const WORK_COUNTS = { conversations: 5, sub_threads: 0, messages: 90, files: 1, shared_links: 0, tool_calls: 4, files_failed: 0, skipped: 0, empty: false };
const BOTH = { id: "u 1", username: "anna", chat: true, work: true };
const flush = () => new Promise((resolve) => setImmediate(resolve));

test("with both histories each is counted, and both chosen ones are deleted", async () => {
  const { dialogs, sent, shown } = setup({
    [`GET ${WORK}`]: { ok: true, data: { counts: WORK_COUNTS } },
    [`GET ${CHATS}`]: { ok: true, data: { counts: COUNTS } },
    [`POST ${WORK}/clear`]: { ok: true, data: { job_id: "w-1" } },
    [`POST ${CHATS}/clear`]: { ok: true, data: { job_id: "c-1" } },
    [`GET ${WORK}/jobs/w-1`]: { ok: true, data: { status: "succeeded", counts: WORK_COUNTS } },
    [`GET ${CHATS}/jobs/c-1`]: { ok: true, data: { status: "succeeded", counts: COUNTS } },
  });
  const dialog = mount(dialogs.clearChats());
  await dialog.open(BOTH);
  assert.equal(dialog.choosable(), true);
  assert.equal(dialog.work.counts.messages, 90);
  assert.equal(dialog.chat.counts.messages, 40);
  assert.equal(dialog.canDelete(), true);
  assert.equal(dialog.cancellable(), true);

  await dialog.submit();
  await flush();
  assert.deepEqual(
    sent.filter((r) => r.method === "POST").map((r) => [r.url, r.body]),
    [[`${WORK}/clear`, { confirmed: true }], [`${CHATS}/clear`, { confirmed: true }]],
  );
  assert.deepEqual([dialog.work.state, dialog.chat.state], ["done", "done"]);
  assert.equal(dialog.cancellable(), false);
  assert.deepEqual(shown, [
    ["success", "The workplace history of anna was cleared."],
    ["success", "The LibreChat chats of anna were cleared."],
  ]);
});

test("only the chosen history is deleted, and the other can still be", async () => {
  const { dialogs, sent } = setup({
    [`GET ${WORK}`]: { ok: true, data: { counts: WORK_COUNTS } },
    [`GET ${CHATS}`]: { ok: true, data: { counts: COUNTS } },
    [`POST ${WORK}/clear`]: { ok: true, data: { job_id: "w-1" } },
    [`GET ${WORK}/jobs/w-1`]: { ok: true, data: { status: "succeeded", counts: WORK_COUNTS } },
  });
  const dialog = mount(dialogs.clearChats());
  await dialog.open(BOTH);
  dialog.chat.chosen = false;
  assert.equal(dialog.anyChosen(), true);
  await dialog.submit();
  await flush();
  assert.deepEqual(sent.filter((r) => r.method === "POST").map((r) => r.url), [`${WORK}/clear`]);
  assert.deepEqual([dialog.work.state, dialog.chat.state], ["done", "confirm"]);
  assert.equal(dialog.canDelete(), true);
  assert.equal(dialog.anyChosen(), false);
});

test("a failure of one deletion is said, and the other result stays", async () => {
  const { dialogs, shown } = setup({
    [`GET ${WORK}`]: { ok: true, data: { counts: WORK_COUNTS } },
    [`GET ${CHATS}`]: { ok: true, data: { counts: COUNTS } },
    [`POST ${WORK}/clear`]: { ok: true, data: { job_id: "w-1" } },
    [`POST ${CHATS}/clear`]: { ok: true, data: { job_id: "c-1" } },
    [`GET ${WORK}/jobs/w-1`]: { ok: true, data: { status: "failed", counts: null, error: "The workplace is not running." } },
    [`GET ${CHATS}/jobs/c-1`]: { ok: true, data: { status: "succeeded", counts: COUNTS } },
  });
  const dialog = mount(dialogs.clearChats());
  await dialog.open(BOTH);
  await dialog.submit();
  await flush();
  assert.equal(dialog.work.state, "failed");
  assert.equal(dialog.work.error, "The workplace is not running.");
  assert.equal(dialog.work.removed, false);
  assert.equal(dialog.chat.state, "done");
  assert.equal(dialog.chat.error, "");
  assert.equal(dialog.chat.removed, true);
  assert.deepEqual(shown.map(([type]) => type), ["error", "success"]);
  assert.equal(
    shown[0][1],
    'The workplace history of anna could not be cleared. <a class="underline" href="/jobs/w-1">View log</a>',
  );
});

test("a history that cannot be counted leaves the other one to be cleared", async () => {
  const { dialogs, sent } = setup({
    [`GET ${WORK}`]: { ok: true, data: { counts: WORK_COUNTS } },
    [`GET ${CHATS}`]: { ok: false, error: "LibreChat has no user with this address." },
    [`POST ${WORK}/clear`]: { ok: false, error: "Busy." },
  });
  const dialog = mount(dialogs.clearChats());
  await dialog.open(BOTH);
  assert.equal(dialog.chat.error, "LibreChat has no user with this address.");
  assert.equal(dialog.canDelete(), true);
  await dialog.submit();
  assert.deepEqual(sent.filter((r) => r.method === "POST").map((r) => r.url), [`${WORK}/clear`]);
  assert.equal(dialog.work.state, "confirm");
  assert.equal(dialog.work.error, "Busy.");
  assert.equal(dialog.busy, false);
});

test("the workplace alone works without the chat, and says which conversations it keeps", async () => {
  const skipping = { ...WORK_COUNTS, skipped: 2 };
  const { dialogs, sent } = setup({
    [`GET ${WORK}`]: { ok: true, data: { counts: skipping } },
    [`POST ${WORK}/clear`]: { ok: true, data: { job_id: "w-1" } },
    [`GET ${WORK}/jobs/w-1`]: { ok: true, data: { status: "succeeded", counts: { ...skipping, skipped: 1 } } },
  });
  const dialog = mount(dialogs.clearChats());
  await dialog.open({ id: "u 1", username: "anna", chat: false, work: true });
  assert.deepEqual(sent.map((r) => r.url), [WORK]);
  assert.equal(dialog.choosable(), false);
  assert.equal(dialog.skipped(dialog.work), "2 conversations would be kept.");
  await dialog.submit();
  await flush();
  assert.equal(dialog.skipped(dialog.work), "1 conversation was kept.");
});

test("with only conversations in use there is nothing to delete, which is not an empty history", async () => {
  const none = { ...WORK_COUNTS, conversations: 0, messages: 0, files: 0, tool_calls: 0, skipped: 1, empty: true };
  const { dialogs } = setup({ [`GET ${WORK}`]: { ok: true, data: { counts: none } } });
  const dialog = mount(dialogs.clearChats());
  await dialog.open({ id: "u 1", username: "anna", chat: false, work: true });
  assert.equal(dialog.canDelete(), false);
  assert.equal(dialog.nothingToClear(dialog.work), false);
  assert.equal(dialog.skipped(dialog.work), "1 conversation would be kept.");
});
