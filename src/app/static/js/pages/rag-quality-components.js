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

// The retry of a job's failed files: a plain run. `force` would not read any file again, it only
// switches the ingester's deletion guards off.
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
      const res = await env.request("POST", INGEST + "/jobs/" + encodeURIComponent(this.jobId) + "/run", {});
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
    // The collection the rows belong to; empty while none is loaded.
    goldFor: "",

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
      const collection = this.collection;
      const res = await env.request("POST", QUALITY + "/search", {
        collection: collection,
        query: this.query.trim(),
        limit: limit,
        route_class: this.routeClass || null,
      });
      this.searching = false;
      if (res.handled || collection !== this.collection) return;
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
      // The rows of the former collection must not be saved under the new one.
      this.goldFor = "";
      this.rows = [];
      this.runs = [];
      this.ranks = [];
      this.saved = "[]";
      const collection = this.collection;
      if (!collection) return;
      const res = await env.request("GET", QUALITY + "/gold/" + encodeURIComponent(collection));
      if (res.handled || collection !== this.collection) return;
      if (!res.ok) {
        this.goldError = res.error || "";
        return;
      }
      this.goldFor = collection;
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
      return !this.saving && !!this.collection && this.goldFor === this.collection;
    },
    canRun() {
      return this.available && !this.running && this.goldFor === this.collection && this.saved !== "[]";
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
      const collection = this.collection;
      const res = await env.request("PUT", QUALITY + "/gold/" + encodeURIComponent(collection), {
        items: goldItems(this.rows),
      });
      this.saving = false;
      if (res.handled || collection !== this.collection) return;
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
      const collection = this.collection;
      const res = await env.request("POST", QUALITY + "/gold/" + encodeURIComponent(collection) + "/run", {
        k: k,
        route_class: this.routeClass || null,
      });
      this.running = false;
      if (res.handled || collection !== this.collection) return;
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
    recallText(run) {
      return percent(run.recall_at_k);
    },
    ndcgText(run) {
      return decimal(run.ndcg_at_k);
    },
    // What a run was measured under; a run of an older manager recorded nothing.
    setupText(run) {
      const setup = run.setup || {};
      const parts = [];
      if (setup.embedding_model) parts.push(setup.embedding_model);
      if (setup.mode) parts.push(texts["mode_" + setup.mode] || setup.mode);
      if (setup.reranked) parts.push(texts["reranked_" + setup.reranked] || "");
      if (typeof setup.points === "number") parts.push(env.fmt(texts.points, { count: setup.points }));
      return parts.filter((part) => part).join(", ") || "–";
    },
    comparedText(run) {
      const c = run.compared;
      if (!c) return "–";
      const counts = c.better || c.worse ? env.fmt(texts.compared, { better: c.better, worse: c.worse }) : texts.comparedSame;
      const changed = (c.changed || []).map((name) => texts["changed_" + name] || name);
      return changed.length ? counts + " " + env.fmt(texts.comparedChanged, { what: changed.join(", ") }) : counts;
    },
  };
}

// -- the tuning tab of a job (partials/ingest_job_tuning.html) ------------------------------------

const TUNING = RAG + "/tuning/jobs/";
// How often a running session is moved on.
export const STEP_MS = 5000;

// Whole numbers of a comma separated field; anything else is left out.
export function numbers(text) {
  return String(text || "")
    .split(/[\s,;]+/)
    .map((part) => part.trim())
    .filter((part) => /^\d+$/.test(part))
    .map((part) => Number(part));
}

// `schedule(fn, ms)` returns a handle for `cancel(handle)`; node tests hand in their own.
export function createTuning(env, values, timers) {
  const texts = env.texts;
  const clock = timers || { schedule: (fn, ms) => setTimeout(fn, ms), cancel: (h) => clearTimeout(h) };
  const base = TUNING + encodeURIComponent(values.job || "");
  let proposalKeys = 0;
  return {
    job: values.job || "",
    loading: true,
    loadError: "",
    available: false,
    reason: "",
    collection: "",
    managed: false,
    chunking: {},
    model: { usable: false, alias: "", reason: "" },
    gold: [],
    session: null,
    strategies: [],
    maxVariants: 9,
    sizes: "",
    overlaps: "",
    strategy: "",
    proposals: [],
    proposing: false,
    saving: false,
    questionError: "",
    startError: "",
    resultError: "",
    explaining: false,
    chosen: null,
    applying: false,
    applyError: "",
    timer: null,

    async init() {
      await this.load();
    },
    destroy() {
      this.stopPolling();
    },
    async load() {
      this.loading = true;
      const res = await env.request("GET", base);
      this.loading = false;
      if (res.handled) return;
      if (!res.ok) {
        this.loadError = res.error || "";
        return;
      }
      const data = res.data;
      this.available = !!data.available;
      this.reason = data.reason || "";
      this.collection = data.collection || "";
      this.managed = !!data.managed;
      this.chunking = data.chunking || {};
      this.model = data.model || this.model;
      this.gold = (data.gold && data.gold.items) || [];
      this.strategies = (data.limits && data.limits.strategies) || [];
      this.maxVariants = (data.limits && data.limits.variants) || 9;
      if (!this.sizes) this.sizes = this.suggestedSizes();
      if (!this.overlaps) this.overlaps = this.suggestedOverlaps();
      this.setSession(data.session);
    },
    suggestedSizes() {
      const words = Number(this.chunking.words) || 300;
      const sizes = [Math.max(50, Math.round(words / 2)), words, words * 2];
      return Array.from(new Set(sizes)).join(", ");
    },
    suggestedOverlaps() {
      const overlap = Number(this.chunking.overlap);
      return Array.from(new Set([0, overlap > 0 ? overlap : 30])).join(", ");
    },
    setSession(session) {
      this.session = session || null;
      if (this.running()) this.poll();
      else this.stopPolling();
    },
    unavailable() {
      return !this.loading && !this.loadError && !this.available;
    },
    ready() {
      return !this.loading && this.available;
    },

    // -- questions
    questionsText() {
      const asked = this.gold.filter((item) => item.expected && item.expected.length).length;
      return env.fmt(texts.goldCount, { count: asked, collection: this.collection });
    },
    searchHref() {
      return "/rag/search?collection=" + encodeURIComponent(this.collection);
    },
    modelText() {
      return env.fmt(texts.modelUsed, { alias: this.model.alias });
    },
    noModelText() {
      return env.fmt(texts.noModel, { reason: this.model.reason });
    },
    async propose() {
      this.proposing = true;
      this.questionError = "";
      const res = await env.request("POST", base + "/propose", { count: 5 });
      this.proposing = false;
      if (res.handled) return;
      if (!res.ok) {
        this.questionError = res.error || "";
        return;
      }
      this.proposals = (res.data.items || []).map((item) => {
        proposalKeys += 1;
        return { key: "p" + proposalKeys, question: item.question, file: item.expected[0], take: true };
      });
      if (!this.proposals.length) this.questionError = texts.noProposals;
    },
    async addProposals() {
      const chosen = this.proposals.filter((item) => item.take);
      if (!chosen.length) {
        this.proposals = [];
        return;
      }
      const items = this.gold.concat(chosen.map((item) => ({ question: item.question, expected: [item.file] })));
      this.saving = true;
      const res = await env.request("PUT", RAG + "/quality/gold/" + encodeURIComponent(this.collection), { items: items });
      this.saving = false;
      if (res.handled) return;
      if (!res.ok) {
        this.questionError = res.error || "";
        return;
      }
      this.gold = res.data.items || [];
      this.proposals = [];
      env.toast("success", escapeHtml(texts.goldSaved));
    },

    // -- the variants
    currentText() {
      return env.fmt(texts.current, {
        words: this.chunking.words || "–",
        overlap: this.chunking.overlap === null || this.chunking.overlap === undefined ? "–" : this.chunking.overlap,
        strategy: this.chunking.strategy || "auto",
      });
    },
    grid() {
      const sizes = Array.from(new Set(numbers(this.sizes)));
      const overlaps = Array.from(new Set(numbers(this.overlaps)));
      if (!overlaps.length) overlaps.push(0);
      let count = 0;
      for (const size of sizes) for (const overlap of overlaps) if (overlap < size) count += 1;
      return { sizes: sizes, overlaps: overlaps, count: count };
    },
    gridText() {
      return env.fmt(texts.gridCount, { count: this.grid().count, max: this.maxVariants });
    },
    running() {
      return !!this.session && this.session.status === "running";
    },
    hasSession() {
      return !!this.session;
    },
    canStart() {
      const count = this.grid().count;
      return !this.running() && count > 0 && count <= this.maxVariants;
    },
    async start() {
      if (!this.canStart()) return;
      this.startError = "";
      const grid = this.grid();
      const res = await env.request("POST", base + "/start", {
        sizes: grid.sizes,
        overlaps: grid.overlaps,
        strategy: this.strategy || null,
      });
      if (res.handled) return;
      if (!res.ok) {
        this.startError = res.error || "";
        return;
      }
      this.setSession(res.data.session);
    },
    async cancel() {
      const res = await env.request("POST", base + "/cancel", {});
      if (res.handled) return;
      if (res.ok) this.setSession(res.data.session);
    },
    poll() {
      if (this.timer !== null) return;
      this.timer = clock.schedule(() => {
        this.timer = null;
        this.step();
      }, STEP_MS);
    },
    stopPolling() {
      if (this.timer !== null) clock.cancel(this.timer);
      this.timer = null;
    },
    async step() {
      const res = await env.request("POST", base + "/step", {});
      if (res.handled) return;
      if (!res.ok) {
        this.resultError = res.error || "";
        this.poll();
        return;
      }
      this.resultError = "";
      this.setSession(res.data.session);
    },

    // -- the result
    sessionText() {
      const s = this.session;
      if (!s) return "";
      const done = s.variants.filter((v) => v.status === "evaluated" || v.status === "failed").length;
      const key = s.status === "running" ? "sessionRunning" : s.status === "cancelled" ? "sessionCancelled" : "sessionDone";
      return env.fmt(texts[key], {
        done: done,
        total: s.variants.length,
        questions: (s.questions || []).length,
        files: (s.files || []).length,
      });
    },
    warnings() {
      return (this.session && this.session.warnings) || [];
    },
    note() {
      return (this.session && this.session.note) || "";
    },
    rows() {
      if (!this.session) return [];
      const order = this.session.ranking || [];
      const variants = this.session.variants.slice();
      variants.sort((a, b) => {
        const ia = order.indexOf(a.key);
        const ib = order.indexOf(b.key);
        return (ia === -1 ? 999 : ia) - (ib === -1 ? 999 : ib);
      });
      return variants;
    },
    rankOf(variant) {
      const index = this.session ? (this.session.ranking || []).indexOf(variant.key) : -1;
      return index === -1 ? "–" : String(index + 1);
    },
    strategyText(variant) {
      return variant.strategy || texts.asJob;
    },
    chunksText(variant) {
      return variant.chunks === null || variant.chunks === undefined ? "–" : String(variant.chunks);
    },
    hitText(variant) {
      return variant.metrics ? env.fmt(texts.hitAt, { k: variant.metrics.k, value: percent(variant.metrics.hit_at_k) }) : "–";
    },
    mrrText(variant) {
      return variant.metrics ? decimal(variant.metrics.mrr) : "–";
    },
    stateText(variant) {
      const text = texts["state_" + variant.status] || variant.status;
      return variant.error ? text + ": " + variant.error : text;
    },
    canApply(variant) {
      return !!variant.metrics && !this.managed && !!this.chunking.editable;
    },
    canExplain() {
      return this.model.usable && !!this.session && (this.session.ranking || []).length > 0 && !this.running();
    },
    explanation() {
      return (this.session && this.session.explanation) || "";
    },
    async explain() {
      this.explaining = true;
      this.resultError = "";
      const res = await env.request("POST", base + "/explain", {});
      this.explaining = false;
      if (res.handled) return;
      if (!res.ok) {
        this.resultError = res.error || "";
        return;
      }
      this.setSession(res.data.session);
    },
    askApply(variant) {
      this.chosen = variant;
      this.applyError = "";
      if (this.$refs && this.$refs.apply && this.$refs.apply.showModal) this.$refs.apply.showModal();
    },
    closeApply() {
      if (this.$refs && this.$refs.apply && this.$refs.apply.close) this.$refs.apply.close();
    },
    applyText() {
      if (!this.chosen) return "";
      return env.fmt(texts.applyWhat, {
        words: this.chosen.words,
        overlap: this.chosen.overlap,
        strategy: this.chosen.strategy || texts.asJob,
        job: this.job,
      });
    },
    async apply() {
      if (!this.chosen) return;
      this.applying = true;
      this.applyError = "";
      const res = await env.request("POST", base + "/apply", { variant: this.chosen.key, etag: this.chunking.etag || null });
      this.applying = false;
      if (res.handled) return;
      if (!res.ok) {
        this.applyError = res.error || "";
        return;
      }
      this.closeApply();
      env.toast("success", escapeHtml(env.fmt(texts.applied, { job: this.job })));
      await this.load();
    },
  };
}

export { escapeHtml };
