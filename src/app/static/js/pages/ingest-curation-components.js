// The Quality tab of a job and the dialog behind Reject and Block (static/js/pages/ingest.js),
// without the page.
//
// Every factory takes `env` as in ingest-components.js: `texts`, `lang`, `request`, `toast`,
// `closeMenu`; and for this group `job` (the id of the job of the page), `openCuration(detail)`
// (opens the dialog), `afterCuration()` (reads the tab again) and `approved`, the Set of the
// sources approved since the page was opened. The ingester keeps an approved document on "waiting"
// until the next run and does not tell the two apart, so the page remembers its own approvals.
import { escapeHtml, fmtPlural } from "../core/format.js";
import { jobUrl } from "./ingest-components.js";

function counted(env, count, pair) {
  return fmtPlural(count, pair[0], pair[1], {}, false, env.lang);
}

async function approve(env, sources) {
  const res = await env.request("POST", jobUrl(env.job) + "/review", { sources: sources, decision: "approve" });
  if (res.handled) return false;
  if (!res.ok) {
    env.toast("error", escapeHtml(res.error));
    return false;
  }
  for (const source of sources) env.approved.add(source);
  env.toast("success", counted(env, res.data.approved, env.texts.documentsApproved));
  env.afterCuration();
  return true;
}

export async function unblock(env, source) {
  const res = await env.request("DELETE", jobUrl(env.job) + "/blocks?source=" + encodeURIComponent(source));
  if (res.handled) return;
  if (!res.ok) {
    env.toast("error", escapeHtml(res.error));
    return;
  }
  env.toast("success", env.texts.documentUnblocked);
  env.afterCuration();
}

// The waiting documents of one page: the boxes are the selection, the component only counts them.
export function createReviewSelection(env) {
  return {
    count: 0, busy: false,
    boxes() { return Array.from(this.$root.querySelectorAll("[data-review-source]")); },
    chosen() { return this.boxes().filter((box) => box.checked); },
    recount() { this.count = this.chosen().length; },
    toggleAll(event) {
      for (const box of this.boxes()) box.checked = event.target.checked;
      this.recount();
    },
    selectionText() { return counted(env, this.count, env.texts.documentsSelected); },
    approved(el) { return env.approved.has(el.dataset.source); },
    async approveAll(sources) {
      if (this.busy || !sources.length) return;
      this.busy = true;
      await approve(env, sources);
      this.busy = false;
    },
    approveOne(el) { return this.approveAll([el.dataset.source]); },
    approveSelected() { return this.approveAll(this.chosen().map((box) => box.dataset.reviewSource)); },
    rejectSelected() {
      const boxes = this.chosen();
      if (!boxes.length) return;
      env.openCuration({
        kind: "reject",
        sources: boxes.map((box) => box.dataset.reviewSource),
        names: boxes.map((box) => box.dataset.name),
      });
    },
  };
}

export function createCurationDialog(env) {
  return {
    kind: "", sources: [], names: [], reason: "", busy: false, error: "",
    open(detail) {
      env.closeMenu();
      this.kind = detail.kind; this.sources = detail.sources; this.names = detail.names;
      this.reason = ""; this.error = ""; this.busy = false;
      this.$root.showModal();
    },
    title() {
      if (!this.kind) return "";
      return counted(env, this.sources.length,
        this.kind === "block" ? env.texts.blockTitle : env.texts.rejectTitle);
    },
    async submit() {
      if (this.busy) return;
      this.error = ""; this.busy = true;
      const body = { sources: this.sources, reason: this.reason.trim() || null };
      const res = this.kind === "block"
        ? await env.request("POST", jobUrl(env.job) + "/blocks", body)
        : await env.request("POST", jobUrl(env.job) + "/review", { ...body, decision: "reject" });
      this.busy = false;
      if (res.handled) return;
      if (!res.ok) { this.error = res.error; return; }
      this.$root.close();
      for (const source of this.sources) env.approved.delete(source);
      env.toast("success", this.kind === "block"
        ? counted(env, res.data.blocked, env.texts.documentsBlocked)
        : counted(env, res.data.rejected, env.texts.documentsRejected));
      env.afterCuration();
    },
  };
}
