// The components of the RAG overview (rag_overview.html), the search test (rag_search.html) and the
// tuning tab of a job (partials/ingest_job_tuning.html), without the page.
//
// Every factory takes `env`: `texts` (the sentences of the island), `request(method, url, body)`
// (actions.ragRequest: {ok, data} or {ok: false, error} or {handled}), `toast(level, html)` and
// `refresh()` (the page reloads its body). So node can run them (tests/js/rag-quality.test.mjs).
// The templates only read fields and call methods, as the CSP build of Alpine requires.
import { escapeHtml, fmt, fmtHtml } from "../core/format.js";

export { fmt };

export const RAG = "/api/v1/rag";
export const INGEST = RAG + "/ingest";

// The retry of a job's failed files: a run that reads every file again (`force`).
export function createRetryDialog(env) {
  return {
    jobId: "",
    busy: false,
    error: "",
    open(detail) {
      this.jobId = detail && detail.job ? String(detail.job) : "";
      this.busy = false;
      this.error = "";
      if (this.$root && this.$root.showModal) this.$root.showModal();
    },
    async submit() {
      if (!this.jobId || this.busy) return;
      this.busy = true;
      this.error = "";
      const res = await env.request("POST", INGEST + "/jobs/" + encodeURIComponent(this.jobId) + "/run", { force: true });
      this.busy = false;
      if (res.handled) return;
      if (!res.ok) {
        this.error = res.error || "";
        return;
      }
      env.toast("success", fmtHtml(env.texts.retryStarted, { id: this.jobId }));
      if (this.$root && this.$root.close) this.$root.close();
      env.refresh();
    },
  };
}

// -- the search test and the gold set (rag_search.html) ------------------------------------------

const QUALITY = RAG + "/quality";
let rowKeys = 0;

// A gold set row as the table edits it: the expected documents as text, one per line.
export function goldRow(item) {
  rowKeys += 1;
  return {
    key: "r" + rowKeys,
    question: item && item.question ? String(item.question) : "",
    expected: item && item.expected ? item.expected.join("\n") : "",
  };
}

// The rows as the API stores them; a row without question and documents is left out.
export function goldItems(rows) {
  return (rows || [])
    .map((row) => ({
      question: String(row.question || "").trim(),
      expected: String(row.expected || "")
        .split("\n")
        .map((line) => line.trim())
        .filter((line) => line),
    }))
    .filter((item) => item.question || item.expected.length);
}

export function percent(value) {
  return typeof value === "number" ? Math.round(value * 1000) / 10 + " %" : "–";
}

export function decimal(value) {
  return typeof value === "number" ? value.toFixed(3) : "–";
}

// The search test and the gold set of one collection. `values` are the page's: the collections
// of the integrated Qdrant, the selected one, the data classes and whether the server can search.
export function createQuality(env, values) {
  const texts = env.texts;
  return {
    collections: values.collections || [],
    classes: values.classes || [],
    available: !!values.available,
    collection: values.collection || "",
    routeClass: "",
    query: "",
    limit: 10,
    searching: false,
    searched: false,
    searchError: "",
    refusal: "",
    hits: [],
    rows: [],
    saved: "[]",
    runs: [],
    ranks: [],
    k: values.k || 5,
    maxK: values.maxK || 20,
    saving: false,
    running: false,
    goldError: "",

    init() {
      if (this.collection) this.loadGold();
    },
    changeCollection() {
      this.hits = [];
      this.searched = false;
      this.refusal = "";
      this.searchError = "";
      this.loadGold();
    },
    classTitle() {
      const entry = this.collections.find((c) => c.name === this.collection);
      return entry ? entry.title : "";
    },
    classText(id) {
      if (!id) return texts.noRouteClass;
      const entry = this.classes.find((c) => c.id === id);
      return entry ? entry.title : id;
    },

    // -- test search
    canSearch() {
      return this.available && !this.searching && !!this.collection && !!this.query.trim();
    },
    noHits() {
      return this.searched && !this.hits.length && !this.refusal && !this.searchError;
    },
    async search() {
      if (!this.canSearch()) return;
      this.searching = true;
      this.searchError = "";
      this.refusal = "";
      const limit = Math.max(1, Math.min(50, Number(this.limit) || 10));
      const res = await env.request("POST", QUALITY + "/search", {
        collection: this.collection,
        query: this.query.trim(),
        limit: limit,
        route_class: this.routeClass || null,
      });
      this.searching = false;
      if (res.handled) return;
      this.searched = true;
      if (!res.ok) {
        this.hits = [];
        this.searchError = res.error || "";
        return;
      }
      this.hits = res.data.hits || [];
      this.refusal = res.data.refusal ? res.data.refusal.text : "";
    },
    rankLabel(hit) {
      return "#" + hit.rank;
    },
    pagesText(hit) {
      if (hit.page_start === null || hit.page_start === undefined) return "";
      if (hit.page_end === null || hit.page_end === undefined || hit.page_end === hit.page_start) {
        return env.fmt(texts.page, { page: hit.page_start });
      }
      return env.fmt(texts.pages, { start: hit.page_start, end: hit.page_end });
    },
    chunkText(hit) {
      return hit.chunk_index === null || hit.chunk_index === undefined ? "" : env.fmt(texts.chunk, { index: hit.chunk_index });
    },
    scoreText(hit) {
      if (typeof hit.rerank_score === "number") return env.fmt(texts.rerankScore, { score: hit.rerank_score.toFixed(3) });
      return typeof hit.score === "number" ? env.fmt(texts.score, { score: hit.score.toFixed(3) }) : "";
    },

    // -- gold set
    async loadGold() {
      this.goldError = "";
      this.ranks = [];
      if (!this.collection) {
        this.rows = [];
        this.runs = [];
        return;
      }
      const res = await env.request("GET", QUALITY + "/gold/" + encodeURIComponent(this.collection));
      if (res.handled) return;
      if (!res.ok) {
        this.goldError = res.error || "";
        return;
      }
      this.applyGold(res.data);
    },
    applyGold(data) {
      const items = data.items || [];
      this.rows = items.map(goldRow);
      if (!this.rows.length) this.rows = [goldRow(null)];
      this.saved = JSON.stringify(goldItems(this.rows));
      this.runs = (data.runs || []).map((run, i) => Object.assign({ key: "run" + i }, run));
      const last = this.runs[0];
      this.ranks = last && last.ranks && last.ranks.length === items.length ? last.ranks : [];
    },
    addRow() {
      this.rows.push(goldRow(null));
    },
    removeRow(index) {
      this.rows.splice(index, 1);
      this.ranks = [];
      if (!this.rows.length) this.rows.push(goldRow(null));
    },
    dirty() {
      return JSON.stringify(goldItems(this.rows)) !== this.saved;
    },
    canSave() {
      return !this.saving && !!this.collection;
    },
    canRun() {
      return this.available && !this.running && !!this.collection && this.saved !== "[]";
    },
    questionLabel(index) {
      return env.fmt(texts.questionLabel, { n: index + 1 });
    },
    expectedLabel(index) {
      return env.fmt(texts.expectedLabel, { n: index + 1 });
    },
    rankText(index) {
      if (index >= this.ranks.length) return "–";
      const rank = this.ranks[index];
      return rank === null || rank === undefined ? texts.notFound : "#" + rank;
    },
    async saveGold() {
      if (!this.canSave()) return;
      this.saving = true;
      this.goldError = "";
      const res = await env.request("PUT", QUALITY + "/gold/" + encodeURIComponent(this.collection), {
        items: goldItems(this.rows),
      });
      this.saving = false;
      if (res.handled) return;
      if (!res.ok) {
        this.goldError = res.error || "";
        return;
      }
      this.applyGold(res.data);
      env.toast("success", escapeHtml(texts.goldSaved));
    },
    async runGold() {
      if (!this.canRun()) return;
      this.running = true;
      this.goldError = "";
      const k = Math.max(1, Math.min(this.maxK, Number(this.k) || 5));
      const res = await env.request("POST", QUALITY + "/gold/" + encodeURIComponent(this.collection) + "/run", {
        k: k,
        route_class: this.routeClass || null,
      });
      this.running = false;
      if (res.handled) return;
      if (!res.ok) {
        this.goldError = res.error || "";
        return;
      }
      const metrics = res.data.metrics || {};
      this.runs = [Object.assign({ key: "run-new" + this.runs.length }, res.data.run)].concat(this.runs);
      this.ranks = (res.data.results || []).map((r) => r.rank);
      env.toast(
        "success",
        escapeHtml(env.fmt(texts.goldRun, { k: metrics.k, hit: percent(metrics.hit_at_k), mrr: decimal(metrics.mrr) })),
      );
    },
    whenText(run) {
      return run.at ? new Date(run.at).toLocaleString(env.lang) : "";
    },
    hitText(run) {
      return env.fmt(texts.hitAt, { k: run.k, value: percent(run.hit_at_k) });
    },
    mrrText(run) {
      return decimal(run.mrr);
    },
  };
}

export { escapeHtml };
