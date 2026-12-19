// The page module of the RAG overview (rag_overview.html), the search test (rag_search.html) and
// the tuning tab of a job (ingest_job.html), loaded in base.html's block `page_modules`, before
// Alpine starts.
//
// The page tells which one it is, and hands its values and sentences over, in the data island
// `rag-quality` (partials/_rag_texts.html). The components are registered here; their logic lives
// in rag-quality-components.js, where node tests it.
import { readIsland } from "../core/islands.js";
import { actions, toaster } from "../core/runtime.js";
import { createQuality, createRetryDialog, createTuning, fmt } from "./rag-quality-components.js";

const island = readIsland("rag-quality");
const page = island.page;

// The body a page reloads after a change: the overview's table.
const BODIES = {
  overview: { target: "#rag-overview", url: "/partials/rag/overview", include: "#rag-connection" },
};

function refresh() {
  const body = BODIES[page];
  if (!body || !window.htmx) return;
  const select = body.include ? document.querySelector(body.include) : null;
  const url = body.url + (select ? "?connection=" + encodeURIComponent(select.value) : "");
  window.htmx.ajax("GET", url, { target: body.target, swap: "innerHTML" });
}

const env = {
  texts: island.texts,
  values: island.values || {},
  lang: document.documentElement.lang || undefined,
  request: actions.ragRequest,
  toast: (level, html) => toaster.show(level, html),
  refresh,
  fmt,
};

// A button of a swapped table names its job; the dialog lives outside the swapped part.
document.addEventListener("click", (event) => {
  const button = event.target instanceof Element ? event.target.closest("[data-rag-retry]") : null;
  if (!button) return;
  window.dispatchEvent(new CustomEvent("rag-retry", { detail: { job: button.getAttribute("data-rag-retry") } }));
});

document.addEventListener("alpine:init", () => {
  const Alpine = window.Alpine;
  Alpine.data("ragRetry", () => createRetryDialog(env));
  if (page === "search") Alpine.data("ragQuality", () => createQuality(env, env.values));
  if (page === "tuning") Alpine.data("ragTuning", () => createTuning(env, env.values));
});
