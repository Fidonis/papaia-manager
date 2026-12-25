// Approving, rejecting, blocking and unblocking documents (pages/ingest-curation-components.js)
// against a stand-in request: what each sends, what it says, and what it leaves alone on a refusal.
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  createCurationDialog,
  createReviewSelection,
  unblock,
} from "../../src/app/static/js/pages/ingest-curation-components.js";

const TEXTS = {
  documentsSelected: ["{count} document selected", "{count} documents selected"],
  documentsApproved: ["{count} document approved", "{count} documents approved"],
  documentsRejected: ["{count} document rejected", "{count} documents rejected"],
  documentsBlocked: ["{count} document blocked", "{count} documents blocked"],
  documentUnblocked: "Document unblocked",
  blockTitle: ["Block {count} document?", "Block {count} documents?"],
  rejectTitle: ["Reject {count} document?", "Reject {count} documents?"],
};
const JOB = "/api/v1/rag/ingest/jobs/hand%20book";

function setup(answer) {
  const sent = [];
  const toasts = [];
  const opened = [];
  const calls = { after: 0 };
  const env = {
    texts: TEXTS,
    lang: "en",
    job: "hand book",
    approved: new Set(),
    request: async (method, url, body) => {
      sent.push({ method, url, body });
      return answer;
    },
    toast: (level, html) => toasts.push([level, html]),
    closeMenu: () => {},
    openCuration: (detail) => opened.push(detail),
    afterCuration: () => { calls.after += 1; },
  };
  return { env, sent, toasts, opened, calls };
}

function selection(env, sources) {
  const boxes = sources.map((source) => ({ checked: false, dataset: { reviewSource: source, name: source.slice(1) } }));
  const made = createReviewSelection(env);
  made.$root = { querySelectorAll: () => boxes };
  return { made, boxes };
}

function dialog(env) {
  const made = createCurationDialog(env);
  made.$root = { open: false, showModal() { this.open = true; }, close() { this.open = false; } };
  return made;
}

test("the ticked documents are approved in one request", async () => {
  const { env, sent, toasts, calls } = setup({ ok: true, data: { approved: 2 } });
  const { made, boxes } = selection(env, ["/a", "/b", "/c"]);
  boxes[0].checked = true;
  boxes[2].checked = true;
  made.recount();
  assert.equal(made.selectionText(), "2 documents selected");
  await made.approveSelected();
  assert.deepEqual(sent, [{ method: "POST", url: JOB + "/review", body: { sources: ["/a", "/c"], decision: "approve" } }]);
  assert.deepEqual(toasts, [["success", "2 documents approved"]]);
  assert.equal(calls.after, 1);
  assert.equal(made.approved({ dataset: { source: "/a" } }), true);
  assert.equal(made.approved({ dataset: { source: "/b" } }), false);
});

test("a refused approval is told as text and marks nothing", async () => {
  const { env, toasts, calls } = setup({ ok: false, error: "<no>" });
  const { made } = selection(env, ["/a"]);
  await made.approveOne({ dataset: { source: "/a" } });
  assert.deepEqual(toasts, [["error", "&lt;no&gt;"]]);
  assert.equal(calls.after, 0);
  assert.equal(env.approved.size, 0);
  assert.equal(made.busy, false);
});

test("nothing ticked sends nothing, and the box of the head ticks the page", async () => {
  const { env, sent, opened } = setup({ ok: true, data: {} });
  const { made } = selection(env, ["/a", "/b"]);
  await made.approveSelected();
  made.rejectSelected();
  assert.deepEqual([sent, opened], [[], []]);
  made.toggleAll({ target: { checked: true } });
  assert.equal(made.count, 2);
  made.rejectSelected();
  assert.deepEqual(opened, [{ kind: "reject", sources: ["/a", "/b"], names: ["a", "b"] }]);
});

test("the dialog rejects or blocks with the reason and closes only on success", async () => {
  const refused = setup({ ok: false, error: "no document of this job" });
  const first = dialog(refused.env);
  first.open({ kind: "block", sources: ["/a"], names: ["a"] });
  assert.equal(first.title(), "Block 1 document?");
  await first.submit();
  assert.equal(first.$root.open, true);
  assert.equal(first.error, "no document of this job");
  assert.equal(refused.calls.after, 0);

  const { env, sent, toasts, calls } = setup({ ok: true, data: { rejected: 2, blocked: 1 } });
  env.approved.add("/a");
  const made = dialog(env);
  made.open({ kind: "reject", sources: ["/a", "/b"], names: ["a", "b"] });
  assert.equal(made.title(), "Reject 2 documents?");
  made.reason = "  draft ";
  await made.submit();
  made.open({ kind: "block", sources: ["/c"], names: ["c"] });
  assert.equal(made.reason, "", "the reason of the last one is not carried over");
  await made.submit();
  assert.deepEqual(sent, [
    { method: "POST", url: JOB + "/review", body: { sources: ["/a", "/b"], reason: "draft", decision: "reject" } },
    { method: "POST", url: JOB + "/blocks", body: { sources: ["/c"], reason: null } },
  ]);
  assert.deepEqual(toasts, [["success", "2 documents rejected"], ["success", "1 document blocked"]]);
  assert.equal(made.$root.open, false);
  assert.equal(calls.after, 2);
  assert.equal(env.approved.size, 0, "a rejected document is no longer an approved one");
});

test("unblocking escapes the source in the query", async () => {
  const { env, sent, toasts, calls } = setup({ ok: true, data: {} });
  await unblock(env, "webdav://a b/c&d.pdf");
  assert.deepEqual(sent, [{ method: "DELETE", url: JOB + "/blocks?source=webdav%3A%2F%2Fa%20b%2Fc%26d.pdf", body: undefined }]);
  assert.deepEqual(toasts, [["success", "Document unblocked"]]);
  assert.equal(calls.after, 1);
});
