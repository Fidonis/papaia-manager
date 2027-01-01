// The dialogs of the Sources page (ingest_sources.html) and the move of a credential into the
// connection registry (Credentials page), without the page.
//
// Every factory takes `env` like the job editor's (ingest-editor-components.js): `texts`,
// `request(method, url, body)`, `toast(level, html)`, and here `sourcesChanged()` and
// `credentialsChanged()` (the page reloads its list). So node can run them
// (tests/js/ingest-sources.test.mjs). The templates only read fields and call methods, as the
// CSP build of Alpine requires.
import { escapeHtml, fmt, fmtHtml } from "../core/format.js";
import { ING } from "./ingest-components.js";

const SOURCES = ING + "/sources";

// The group map as rows the dialog edits, and back. A row left blank is not a mapping.
export function mapRows(map) {
  return Object.keys(map || {}).sort().map((from) => ({ from: from, to: String(map[from] || ""), state: "" }));
}

export function rowsMap(rows) {
  const out = {};
  (rows || []).forEach((row) => {
    const from = String(row.from || "").trim();
    if (from) out[from] = String(row.to || "").trim();
  });
  return out;
}

// What an identity provider group looks like to the MCP server: a full path, `/staff/finance`.
export function groupPathProblem(path, texts) {
  const value = String(path || "").trim();
  if (!value) return texts.groupEmpty;
  if (value.charAt(0) !== "/" || value.indexOf("//") !== -1 || value.length < 2) return texts.groupNotPath;
  return "";
}

// Whether a source of this state can carry a rights provider: WebDAV on Nextcloud.
export function takesRights(source) {
  return !!source && source.type === "webdav" && source.vendor === "nextcloud";
}

// The editor of one named source, in a dialog. `boot.forms` are the source types with their
// fields (jobspec.source_forms), `boot.credentials` the credential names, `boot.rights` whether
// the ingester has a rights provider.
export function createSourceEditor(env, boot) {
  const texts = env.texts;
  return {
    forms: boot.forms || [], credentials: boot.credentials || [], rightsFeature: !!boot.rights,
    name: "", isNew: true, etag: "", original: "", jobs: [], source: { type: "webdav" },
    rows: [], timeout: "", rclone: "", issues: [], error: "", busy: false, checking: false,
    checkNote: "", loadingGroups: false, rightsOn: false, kept: null,

    async openSource(detail) {
      this.reset();
      const name = detail && detail.name ? String(detail.name) : "";
      const res = await env.request("GET", SOURCES + "/" + encodeURIComponent(name || "new") + "/editor");
      if (res.handled) return;
      if (!res.ok) { env.toast("error", escapeHtml(res.error || "")); return; }
      this.isNew = !name;
      this.name = res.data.name || "";
      this.original = this.name;
      this.etag = res.data.etag || "";
      this.jobs = res.data.jobs || [];
      this.load(res.data.state || {});
      if (this.$root && this.$root.showModal) this.$root.showModal();
    },
    reset() {
      this.name = ""; this.isNew = true; this.etag = ""; this.original = ""; this.jobs = [];
      this.source = { type: "webdav" }; this.rows = []; this.timeout = ""; this.rclone = ""; this.kept = null;
      this.issues = []; this.error = ""; this.busy = false; this.checking = false; this.checkNote = "";
    },
    load(state) {
      const rights = state.rights || null;
      const source = Object.assign({}, state);
      delete source.rights;
      this.rclone = (state.rclone_flags || []).join("\n");
      delete source.rclone_flags;
      this.source = source;
      this.kept = rights;
      this.rightsOn = !!rights;
      this.rows = mapRows(rights ? rights.group_map : {});
      this.timeout = rights && rights.timeout_seconds ? String(rights.timeout_seconds) : "";
    },
    title() { return this.isNew ? texts.sourceNewTitle : fmt(texts.sourceEditTitle, { name: this.original }); },
    form() { return this.forms.find((f) => f.type === this.source.type) || this.forms[0] || { fields: [] }; },
    fields() { return this.form().fields || []; },
    setType(type) {
      const form = this.forms.find((f) => f.type === type);
      const next = { type: type };
      (form ? form.fields : []).forEach((f) => { next[f.key] = f.default === undefined || f.default === null ? "" : f.default; });
      this.source = next;
      this.kept = null;
    },
    // x-model fills a select before its x-for options exist; this puts the shown option right.
    sync(el, value) { this.$nextTick(() => { el.value = value === undefined || value === null ? "" : value; }); },
    credentialOptions(key) {
      const out = this.credentials.map((c) => ({ name: c.name, label: c.name }));
      const current = this.source[key];
      if (current && !out.some((c) => c.name === current)) out.push({ name: current, label: fmt(texts.notFound, { name: current }) });
      return out;
    },
    usedBy() { return this.jobs.length ? fmt(texts.sourceUsedBy, { jobs: this.jobs.join(", ") }) : ""; },
    // -- rights (Nextcloud shares)
    canRights() { return this.rightsFeature && takesRights(this.source); },
    showsRights() { return this.canRights() && this.rightsOn; },
    toggleRights() { this.rightsOn = !this.rightsOn; },
    addRow() { this.rows.push({ from: "", to: "", state: "" }); },
    removeRow(index) { this.rows.splice(index, 1); },
    rowProblem(row) {
      if (!String(row.from || "").trim() && !String(row.to || "").trim()) return "";
      return groupPathProblem(row.to, texts);
    },
    rowState(row) {
      if (row.state === "missing") return texts.groupMissing;
      if (row.state === "found") return texts.groupFound;
      return "";
    },
    clearState(row) { row.state = ""; },
    rowMissing(row) { return row.state === "missing"; },
    rowFound(row) { return row.state === "found"; },
    async checkGroups() {
      const paths = this.rows.map((r) => String(r.to || "").trim()).filter((p) => p && !groupPathProblem(p, texts));
      this.checkNote = "";
      if (!paths.length) return;
      this.checking = true;
      const res = await env.request("POST", ING + "/groups/check", { groups: paths });
      this.checking = false;
      if (res.handled) return;
      if (!res.ok) { this.checkNote = res.error || ""; return; }
      if (!res.data.checked) { this.checkNote = fmt(texts.groupsNotChecked, { reason: res.data.reason || "" }); return; }
      const found = res.data.groups || {};
      this.rows.forEach((row) => {
        const path = String(row.to || "").trim();
        row.state = path in found ? (found[path] ? "found" : "missing") : "";
      });
    },
    // The Nextcloud groups the last runs of the jobs using this source met, as rows to map.
    async loadGroups() {
      this.loadingGroups = true;
      const known = new Set(this.rows.map((r) => String(r.from || "").trim()));
      let added = 0;
      for (const job of this.jobs) {
        const res = await env.request("GET", ING + "/jobs/" + encodeURIComponent(job) + "/rights");
        const rights = res.ok && res.data ? res.data.rights : null;
        if (!rights) continue;
        const groups = [].concat(rights.nextcloud_groups || [], rights.unmapped_groups || []);
        groups.forEach((group) => {
          if (!known.has(group)) { known.add(group); this.rows.push({ from: group, to: "", state: "" }); added += 1; }
        });
      }
      this.loadingGroups = false;
      this.checkNote = added ? fmt(texts.groupsAdded, { count: added }) : texts.groupsNoneNew;
    },
    // -- saving
    state() {
      const out = JSON.parse(JSON.stringify(this.source));
      out.rclone_flags = this.rclone;
      if (this.canRights() && this.rightsOn) {
        const timeout = String(this.timeout || "").trim();
        out.rights = { provider: "nextcloud", group_map: rowsMap(this.rows), timeout_seconds: timeout === "" ? null : Number(timeout) };
      } else {
        // Without the feature (the ingester cannot be asked, or has no rights provider) the
        // dialog shows no rights section: what the source has stays as it is.
        out.rights = !this.rightsFeature && takesRights(this.source) ? this.kept : null;
      }
      return out;
    },
    issueText(issue) { return issue.field + ": " + issue.message; },
    canSave() { return !this.busy && !!String(this.name || "").trim(); },
    async save() {
      this.error = ""; this.issues = []; this.busy = true;
      const body = { name: String(this.name).trim(), source: this.state(), etag: this.etag || null, original_name: this.isNew ? null : this.original };
      const check = await env.request("POST", SOURCES + "/validate", Object.assign({ create: this.isNew }, body));
      if (check.handled) { this.busy = false; return; }
      if (check.ok && check.data && !check.data.ok) { this.issues = check.data.issues || []; this.busy = false; return; }
      const res = this.isNew
        ? await env.request("POST", SOURCES, body)
        : await env.request("PUT", SOURCES + "/" + encodeURIComponent(this.original), body);
      this.busy = false;
      if (res.handled) return;
      if (!res.ok) { this.error = res.error || ""; return; }
      if (this.$root && this.$root.close) this.$root.close();
      let saved = fmtHtml(texts.sourceSaved, { name: res.data.name });
      if (res.data.note) saved += " " + escapeHtml(res.data.note);
      // The allow list of papaia-egress: rendered again, or the operator's command.
      if (res.data.egress_note) saved += " " + escapeHtml(res.data.egress_note);
      env.toast(res.data.applied && res.data.egress !== false ? "success" : "warning", saved);
      env.sourcesChanged();
    },
  };
}

// The connection test: what can be checked without reaching the source, and says so.
export function createSourceTest(env) {
  const texts = env.texts;
  return {
    name: "", busy: false, result: null, error: "",
    async run(detail) {
      this.name = detail.name; this.result = null; this.error = ""; this.busy = true;
      if (this.$root && this.$root.showModal) this.$root.showModal();
      const res = await env.request("POST", SOURCES + "/" + encodeURIComponent(this.name) + "/test");
      this.busy = false;
      if (res.handled) return;
      if (!res.ok) { this.error = res.error || ""; return; }
      this.result = res.data;
    },
    done() { return !this.busy && !!this.result; },
    issues() { return this.result ? this.result.issues : []; },
    issueText(issue) { return issue.field + ": " + issue.message; },
    definitionText() {
      if (!this.result) return "";
      return this.result.issues.length ? fmt(texts.testProblems, { count: this.result.issues.length }) : texts.testDefinitionOk;
    },
    definitionOk() { return !!this.result && !this.result.issues.length; },
    ingesterText() {
      if (!this.result) return "";
      if (this.result.ingester_ok === null) return fmt(texts.testIngesterNotAsked, { note: this.result.ingester_note || "" });
      return this.result.ingester_ok ? texts.testIngesterOk : texts.testIngesterRefused;
    },
    ingesterOk() { return !!this.result && this.result.ingester_ok === true; },
    servedText() {
      if (!this.result || this.result.served === null) return texts.testServedUnknown;
      return this.result.served ? texts.testServed : texts.testNotServed;
    },
    servedOk() { return !!this.result && this.result.served === true; },
    reachText() { return texts.testReachNotAvailable; },
    dryRunText() { return this.result && this.result.jobs.length ? fmt(texts.testDryRun, { jobs: this.result.jobs.join(", ") }) : texts.testNoJob; },
    firstJob() { return this.result && this.result.jobs.length ? this.result.jobs[0] : ""; },
    hasJob() { return !!this.firstJob(); },
    jobLink() { return "/ingest/jobs/" + encodeURIComponent(this.firstJob()); },
  };
}

// Delete confirms in a dialog; the server refuses while a job still uses the source.
export function createDeleteSource(env) {
  const texts = env.texts;
  return {
    name: "", etag: "", busy: false, error: "",
    open(detail) { this.name = detail.name; this.etag = detail.etag || ""; this.error = ""; this.busy = false; if (this.$root && this.$root.showModal) this.$root.showModal(); },
    async submit() {
      this.error = ""; this.busy = true;
      const query = this.etag ? "?etag=" + encodeURIComponent(this.etag) : "";
      const res = await env.request("DELETE", SOURCES + "/" + encodeURIComponent(this.name) + query);
      this.busy = false;
      if (res.handled) return;
      if (!res.ok) { this.error = res.error || ""; return; }
      if (this.$root && this.$root.close) this.$root.close();
      let deleted = fmtHtml(texts.sourceDeleted, { name: this.name });
      // The allow list of papaia-egress: rendered again without the source, or the operator's command.
      const data = res.data || {};
      if (data.egress_note) deleted += " " + escapeHtml(data.egress_note);
      env.toast(data.egress === false ? "warning" : "success", deleted);
      env.sourcesChanged();
    },
  };
}

// The one-time move of a stored credential into the connection registry (Credentials page):
// the plan first (where it is used, whether it can move), then a target of the registry.
export function createMoveCredential(env) {
  const texts = env.texts;
  return {
    name: "", plan: null, targets: [], target: "", label: "", username: "", path: "",
    reason: "", error: "", busy: false, loading: false,
    async open(detail) {
      this.name = detail.name; this.plan = null; this.targets = []; this.target = ""; this.label = detail.name;
      this.username = ""; this.path = ""; this.reason = ""; this.error = ""; this.busy = false; this.loading = true;
      if (this.$root && this.$root.showModal) this.$root.showModal();
      const plan = await env.request("GET", ING + "/secrets/" + encodeURIComponent(this.name) + "/move");
      if (plan.handled) return;
      if (!plan.ok) { this.loading = false; this.error = plan.error || ""; return; }
      this.plan = plan.data;
      this.username = plan.data.user || "";
      if (plan.data.problem) { this.loading = false; return; }
      const type = { webdav: "webdav", smb: "smb", s3: "s3", sftp: "sftp" }[plan.data.protocol] || "";
      const reg = await env.request("GET", ING + "/registry/accounts?type=" + encodeURIComponent(type));
      this.loading = false;
      if (reg.handled) return;
      if (!reg.ok) { this.reason = reg.error || ""; return; }
      if (!reg.data.available) { this.reason = reg.data.reason || ""; return; }
      this.targets = reg.data.targets || [];
      this.target = this.proposed();
    },
    problem() { return this.plan ? this.plan.problem : ""; },
    usedByText() { return this.plan && this.plan.used_by.length ? fmt(texts.moveUsedBy, { used: this.plan.used_by.join(", ") }) : ""; },
    // The target to start with, only where there is no doubt: every source names one and the same
    // server, one approved target is for its host and port, and that one is encrypted. Otherwise
    // the person chooses; the credential would go to whichever target stands here.
    proposed() {
      const servers = this.plan.servers || [];
      if (servers.length !== 1 || !servers[0].port) return "";
      const fits = this.targets.filter((t) => t.host.toLowerCase() === servers[0].host && t.port === servers[0].port);
      return fits.length === 1 && fits[0].tls === true ? fits[0].id : "";
    },
    targetLabel(t) {
      const parts = [t.host + (t.port ? ":" + t.port : "") + " (" + t.protocol + ")"];
      if (t.class_title) parts.push(t.class_title);
      if (t.tls !== true) parts.push(texts.moveNotEncrypted);
      return parts.join(" · ");
    },
    hostWarning() {
      if (!this.plan || !this.target) return "";
      const chosen = this.targets.find((t) => t.id === this.target);
      const hosts = this.plan.hosts || [];
      if (!chosen || !hosts.length || hosts.some((h) => h.toLowerCase() === chosen.host.toLowerCase())) return "";
      return fmt(texts.moveHostMismatch, { host: chosen.host, hosts: hosts.join(", ") });
    },
    canMove() { return !this.busy && !this.loading && !this.problem() && !this.reason && !!this.target; },
    async submit() {
      this.error = ""; this.busy = true;
      const res = await env.request("POST", ING + "/secrets/" + encodeURIComponent(this.name) + "/move", {
        target: this.target, label: this.label, username: this.username, path: this.path,
      });
      this.busy = false;
      if (res.handled) return;
      if (!res.ok) { this.error = res.error || ""; return; }
      if (this.$root && this.$root.close) this.$root.close();
      env.toast("success", fmtHtml(texts.moveDone, { name: this.name, account: res.data.account }));
      env.credentialsChanged();
    },
  };
}
