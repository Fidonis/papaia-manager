// Unit tests of the RAG quality components (src/app/static/js/pages/rag-quality-components.js,
// node --test): the retry dialog of the overview, and the search test and gold set.
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  createQuality,
  createRetryDialog,
  fmt,
  goldItems,
  goldRow,
  percent,
} from "../../src/app/static/js/pages/rag-quality-components.js";

const TEXTS = {
  retryStarted: "Run of {id} started",
  noRouteClass: "None (as the chat)",
  page: "Page {page}",
  pages: "Pages {start} to {end}",
  chunk: "Chunk {index}",
  score: "Score {score}",
  rerankScore: "Reranked score {score}",
  questionLabel: "Question {n}",
  expectedLabel: "Expected documents of question {n}",
  notFound: "not found",
  goldSaved: "Gold set saved",
  goldRun: "Gold set run: Hit@{k} {hit}, MRR {mrr}",
  hitAt: "{value} (k = {k})",
};

function makeEnv(answers) {
  const calls = [];
  const toasts = [];
  let refreshed = 0;
  const env = {
    texts: TEXTS,
    values: {},
    lang: "en",
    fmt,
    request: async (method, url, body) => {
      calls.push({ method, url, body });
      const answer = answers.shift();
      return typeof answer === "function" ? answer(method, url, body) : answer;
    },
    toast: (level, html) => toasts.push({ level, html }),
    refresh: () => {
      refreshed += 1;
    },
  };
  return { env, calls, toasts, refreshed: () => refreshed };
}

test("the retry dialog starts a plain run and reloads the table", async () => {
  const { env, calls, toasts, refreshed } = makeEnv([{ ok: true, data: { run_id: "r1" } }]);
  const dialog = createRetryDialog(env);
  dialog.$root = { showModal() {}, close() {} };
  dialog.open({ job: "docs<1>" });
  await dialog.submit();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].method, "POST");
  assert.match(calls[0].url, /\/jobs\/docs%3C1%3E\/run$/);
  assert.deepEqual(calls[0].body, {});
  assert.equal(toasts[0].level, "success");
  assert.ok(toasts[0].html.includes("docs&lt;1&gt;"));
  assert.equal(refreshed(), 1);
});

test("gold rows round-trip and blank rows are dropped", () => {
  const row = goldRow({ question: "Travel costs?", expected: ["travel.pdf", "a/b.docx"] });
  assert.equal(row.expected, "travel.pdf\na/b.docx");
  const items = goldItems([row, goldRow(null), { question: " ", expected: " \n " }]);
  assert.deepEqual(items, [{ question: "Travel costs?", expected: ["travel.pdf", "a/b.docx"] }]);
  assert.equal(percent(0.5), "50 %");
  assert.equal(percent(undefined), "–");
});

test("the search test sends the route class and shows a refusal", async () => {
  const { env, calls } = makeEnv([
    { ok: true, data: { items: [], runs: [] } },
    { ok: true, data: { hits: [], refusal: { code: "class_exceeded", text: "refused" } } },
  ]);
  const quality = createQuality(env, {
    collections: [{ name: "kb", data_class: "confidential", title: "Confidential" }],
    classes: [{ id: "internal", title: "Internal" }],
    collection: "kb",
    available: true,
  });
  quality.init();
  await Promise.resolve();
  quality.query = "travel";
  quality.routeClass = "internal";
  await quality.search();
  assert.equal(calls[1].url, "/api/v1/rag/quality/search");
  assert.deepEqual(calls[1].body, { collection: "kb", query: "travel", limit: 10, route_class: "internal" });
  assert.equal(quality.refusal, "refused");
  assert.equal(quality.noHits(), false);
  assert.equal(quality.classTitle(), "Confidential");
});

test("hits are described by page, chunk and score", () => {
  const { env } = makeEnv([]);
  const quality = createQuality(env, { collections: [], available: true });
  assert.equal(quality.pagesText({ page_start: 3, page_end: 3 }), "Page 3");
  assert.equal(quality.pagesText({ page_start: 3, page_end: 5 }), "Pages 3 to 5");
  assert.equal(quality.pagesText({ page_start: null }), "");
  assert.equal(quality.chunkText({ chunk_index: 0 }), "Chunk 0");
  assert.equal(quality.scoreText({ score: 0.81234 }), "Score 0.812");
  assert.equal(quality.scoreText({ score: 0.5, rerank_score: 2 }), "Reranked score 2.000");
});

test("a gold set run records the ranks and adds the run to the history", async () => {
  const { env, calls, toasts } = makeEnv([
    {
      ok: true,
      data: {
        items: [
          { question: "a?", expected: ["a.pdf"] },
          { question: "b?", expected: ["b.pdf"] },
        ],
        runs: [],
      },
    },
    {
      ok: true,
      data: {
        run: { at: "2026-12-18T10:00:00+00:00", by: "anna", k: 5, hit_at_k: 0.5, mrr: 0.5, questions: 2 },
        metrics: { k: 5, hit_at_k: 0.5, mrr: 0.5 },
        results: [{ rank: 1 }, { rank: null }],
      },
    },
  ]);
  const quality = createQuality(env, { collections: [{ name: "kb" }], collection: "kb", available: true });
  await quality.loadGold();
  assert.equal(quality.rows.length, 2);
  assert.equal(quality.dirty(), false);
  assert.equal(quality.canRun(), true);
  await quality.runGold();
  assert.equal(calls[1].url, "/api/v1/rag/quality/gold/kb/run");
  assert.deepEqual(calls[1].body, { k: 5, route_class: null });
  assert.equal(quality.rankText(0), "#1");
  assert.equal(quality.rankText(1), "not found");
  assert.equal(quality.runs.length, 1);
  assert.equal(quality.hitText(quality.runs[0]), "50 % (k = 5)");
  assert.ok(toasts[0].html.includes("MRR 0.500"));
  quality.rows[0].question = "changed";
  assert.equal(quality.dirty(), true);
});

test("the tuning grid counts the variants and a running session is polled", async () => {
  const { createTuning, numbers } = await import("../../src/app/static/js/pages/rag-quality-components.js");
  assert.deepEqual(numbers("200, 400;x 0"), [200, 400, 0]);
  const scheduled = [];
  const timers = { schedule: (fn) => { scheduled.push(fn); return scheduled.length; }, cancel: () => {} };
  const session = {
    status: "running",
    variants: [
      { key: "v1", words: 100, overlap: 0, status: "building", metrics: null },
      { key: "v2", words: 400, overlap: 0, status: "pending", metrics: null },
    ],
    ranking: [],
    questions: [{}],
    files: ["a"],
  };
  const done = Object.assign({}, session, {
    status: "done",
    ranking: ["v2", "v1"],
    variants: [
      { key: "v1", words: 100, overlap: 0, status: "evaluated", chunks: 9, metrics: { k: 5, hit_at_k: 0.5, mrr: 0.5 } },
      { key: "v2", words: 400, overlap: 0, status: "evaluated", chunks: 3, metrics: { k: 5, hit_at_k: 1, mrr: 1 } },
    ],
  });
  const { env, calls } = makeEnv([
    {
      ok: true,
      data: {
        available: true,
        collection: "kb",
        chunking: { words: 300, overlap: 30, editable: true },
        model: { usable: true, alias: "m" },
        gold: { items: [] },
        limits: { variants: 9, strategies: ["auto"] },
        session: session,
      },
    },
    { ok: true, data: { session: done } },
  ]);
  Object.assign(env.texts, { gridCount: "{count} variants (at most {max})", hitAt: "{value} (k = {k})" });
  const tuning = createTuning(env, { job: "docs" }, timers);
  await tuning.init();
  assert.equal(tuning.sizes, "150, 300, 600");
  assert.equal(tuning.overlaps, "0, 30");
  assert.equal(tuning.gridText(), "6 variants (at most 9)");
  assert.equal(tuning.canStart(), false);
  assert.equal(scheduled.length, 1);
  await scheduled[0]();
  assert.equal(calls[1].url, "/api/v1/rag/tuning/jobs/docs/step");
  assert.deepEqual(tuning.rows().map((v) => v.key), ["v2", "v1"]);
  assert.equal(tuning.rankOf(tuning.rows()[0]), "1");
  assert.equal(tuning.mrrText(tuning.rows()[0]), "1.000");
  assert.equal(tuning.canApply(tuning.rows()[0]), true);
  assert.equal(tuning.canExplain(), true);
  assert.equal(tuning.canStart(), true);
});

test("the gold set of a former collection is never saved under the next one", async () => {
  const sent = [];
  let fail = false;
  const env = {
    texts: {},
    toast: () => {},
    fmt: (text) => text,
    request: async (method, url) => {
      sent.push(method + " " + url);
      if (fail) return { ok: false, error: "no" };
      return { ok: true, data: { items: [{ question: "q of a", expected: ["a.pdf"] }] } };
    },
  };
  const quality = createQuality(env, { collections: [], collection: "a", available: true });
  await quality.loadGold();
  assert.equal(quality.canSave(), true);
  fail = true;
  quality.collection = "b";
  await quality.changeCollection();
  await quality.loadGold();
  assert.equal(quality.rows.length, 0);
  assert.equal(quality.canSave(), false);
  assert.equal(quality.canRun(), false);
  await quality.saveGold();
  assert.ok(!sent.some((line) => line.startsWith("PUT")));
});

test("a run says what it was measured under and how it compares with the one before", () => {
  const { env } = makeEnv([]);
  Object.assign(env.texts, {
    mode_hybrid: "hybrid search",
    reranked_mixed: "reranked for some questions only",
    points: "{count} chunks",
    compared: "{better} better, {worse} worse.",
    comparedSame: "No question changed.",
    comparedChanged: "Changed since: {what}.",
    changed_mode: "kind of search",
    changed_points: "content of the collection",
  });
  const quality = createQuality(env, { collections: [], available: true });
  const run = {
    recall_at_k: 0.5,
    ndcg_at_k: 0.38685,
    setup: { questions: "d", embedding_model: "embed-m", mode: "hybrid", reranked: "mixed", points: 0 },
    compared: { better: 2, worse: 1, changed: ["mode", "points"] },
  };
  assert.equal(quality.recallText(run), "50 %");
  assert.equal(quality.ndcgText(run), "0.387");
  assert.equal(quality.setupText(run), "embed-m, hybrid search, reranked for some questions only, 0 chunks");
  assert.equal(quality.comparedText(run), "2 better, 1 worse. Changed since: kind of search, content of the collection.");
  assert.equal(quality.comparedText({ compared: { better: 0, worse: 0, changed: [] } }), "No question changed.");
  for (const text of ["setupText", "comparedText", "recallText", "ndcgText"]) assert.equal(quality[text]({}), "–");
});
