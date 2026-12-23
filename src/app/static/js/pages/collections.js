// Collections (collections.html with partials/collection_list.html).
//
// The five dialogs of the list are Alpine components: `newCollection`, `editRoles`,
// `editDataClass`, `deleteCollection` and `docRights`. A row reaches the dialog of its collection
// through the window events `collection-roles`, `collection-class`, `collection-delete` and
// `collection-rights`. Every change names the connection of the list
// it was made on (the list's marker element, `data-connection`), not whatever the selector
// shows by then. The page's sentences come from the data island `collections-texts`.
//
// Loaded after core/main.js and before Alpine (base.html, block `page_modules`), on the CSP
// build of Alpine: the templates call plain methods of the components, and no server value
// reaches this file as script text.
import { ragDetail } from "../core/actions.js";
import { escapeHtml, fmtHtml } from "../core/format.js";
import { readIsland } from "../core/islands.js";
import { fillMarked } from "../core/marked.js";
import { pageCore } from "../core/page.js";

export const TEXTS_ISLAND = "collections-texts";

// The class a collection gets when nobody chooses one, and the one a collection without a
// recorded class counts as.
export const DEFAULT_CLASS = "internal";

// The position of a class on the scale (the dialog's `data-scale`, least sensitive first). A
// value that is not on it ranks above every class, so changing it away counts as lowering.
export function classRank(scale, name) {
  const at = scale.indexOf(name);
  return at === -1 ? scale.length : at;
}

// The connection the list on screen belongs to. The partial carries it on a marker element;
// before that has loaded, whatever the selector shows.
export function collectionConnection(doc) {
  const shown = doc.querySelector("#collection-list [data-connection]");
  if (shown) return shown.getAttribute("data-connection");
  const select = doc.getElementById("collection-connection");
  return select ? select.value : "default";
}

export function collectionUrl(doc, path) {
  return "/api/v1/rag/collections" + path + "?connection=" + encodeURIComponent(collectionConnection(doc));
}

export function reloadCollections(doc, htmx) {
  htmx.ajax("GET", "/partials/collections?connection=" + encodeURIComponent(collectionConnection(doc)),
            { target: "#collection-list", swap: "innerHTML" });
}

// The holders of a grant (qdrant-mcp-rbac 0.7): a role by its name, a group of the identity
// provider as `group:<path>`, a person as `user:<sub>`.
export const HOLDER_PREFIXES = { group: "group:", user: "user:" };

// A stored holder as a dialog row: its type, the name without the prefix, the access.
export function holderRow(grant) {
  const role = String(grant.role || "");
  for (const type of Object.keys(HOLDER_PREFIXES)) {
    if (role.indexOf(HOLDER_PREFIXES[type]) === 0) {
      return { type: type, role: role.slice(HOLDER_PREFIXES[type].length), access: grant.access };
    }
  }
  return { type: "role", role: role, access: grant.access };
}

// The role rows of a dialog: blank rows are dropped, names are trimmed, a group or a person
// gets its prefix.
export function collectionRoles(rows) {
  return rows
    .map(function (row) {
      const name = row.role.trim();
      const prefix = HOLDER_PREFIXES[row.type] || "";
      return { role: name ? prefix + name : "", access: row.access };
    })
    .filter(function (row) { return row.role; });
}

// htmx does not swap a 4xx answer, which would leave the list of a connection that has
// vanished (deleted in the ingester's interface) on screen. Say so instead. A 401 is
// handled by the page itself.
export function showListError(detail, texts) {
  if (!detail.target || detail.target.id !== "collection-list") return false;
  if (detail.xhr && detail.xhr.status === 401) return false;
  let reason = texts.loadFailed;
  try {
    reason = ragDetail(JSON.parse(detail.xhr.responseText), detail.xhr.status);
  } catch {
    // Not JSON: the general sentence stays.
  }
  detail.target.innerHTML =
    '<div class="flex flex-col items-center py-24 gap-3 text-pk-text-muted text-center">' +
    '<p class="text-lg font-semibold">' + escapeHtml(texts.unavailable) + "</p>" +
    '<p class="max-w-xl text-sm">' + escapeHtml(reason) + "</p>" +
    '<a class="link" href="/collections">' + escapeHtml(texts.reloadPage) + "</a></div>";
  return true;
}

// The dialogs. `deps` are the page's browser parts, so they run under `node --test` with
// stand-ins.
export function createNewCollection(deps) {
  const { texts, doc, htmx, ragRequest, showToast } = deps;
  return {
    name: "", vectorSize: "", model: "", dataClass: DEFAULT_CLASS, roles: [], busy: false, error: "",
    addRole() { this.roles.push({ type: "role", role: "", access: "r" }); },
    removeRole(i) { this.roles.splice(i, 1); },
    reset() { this.name = ""; this.vectorSize = ""; this.model = ""; this.dataClass = DEFAULT_CLASS; this.roles = []; this.error = ""; },
    close() { this.$root.close(); },
    async submit() {
      this.error = "";
      this.busy = true;
      const name = this.name.trim();
      const res = await ragRequest("POST", collectionUrl(doc, ""), {
        name: name,
        vector_size: Number(this.vectorSize),
        embedding_model: this.model.trim() || null,
        roles: collectionRoles(this.roles),
        data_class: this.dataClass,
      });
      this.busy = false;
      if (res.handled) return;
      if (!res.ok) { this.error = res.error; return; }
      this.$root.close();
      showToast("success", fmtHtml(texts.created, { name: name }));
      reloadCollections(doc, htmx);
    },
  };
}

export function createEditRoles(deps) {
  const { texts, doc, htmx, ragRequest, showToast } = deps;
  return {
    name: "", roles: [], busy: false, error: "",
    open(detail) {
      this.name = detail.name;
      this.roles = detail.roles.map(holderRow);
      this.error = "";
      this.$root.showModal();
    },
    close() { this.$root.close(); },
    markTitle(el) {
      fillMarked(el, texts.rolesTitle, { name: this.name });
    },
    addRole() { this.roles.push({ type: "role", role: "", access: "r" }); },
    removeRole(i) { this.roles.splice(i, 1); },
    async submit() {
      this.error = "";
      this.busy = true;
      const res = await ragRequest(
        "PUT", collectionUrl(doc, "/" + encodeURIComponent(this.name) + "/roles"),
        { roles: collectionRoles(this.roles) });
      this.busy = false;
      if (res.handled) return;
      if (!res.ok) { this.error = res.error; return; }
      this.$root.close();
      showToast("success", fmtHtml(texts.rolesSaved, { name: this.name }));
      reloadCollections(doc, htmx);
    },
  };
}

// The data class of one collection. Lowering it takes a second click on a button that says so;
// the server refuses a lower class that does not come with `confirm_lower`.
export function createEditDataClass(deps) {
  const { texts, doc, htmx, ragRequest, showToast } = deps;
  return {
    name: "", current: DEFAULT_CLASS, wanted: DEFAULT_CLASS, confirming: false, busy: false, error: "",
    // A different choice after the warning asks again.
    init() { this.$watch("wanted", () => { this.confirming = false; }); },
    scale() {
      try { return JSON.parse(this.$root.dataset.scale || "[]"); } catch { return []; }
    },
    open(detail) {
      this.name = detail.name;
      this.current = detail.data_class || DEFAULT_CLASS;
      this.wanted = this.current;
      this.confirming = false;
      this.error = "";
      this.$root.showModal();
    },
    close() { this.$root.close(); },
    markTitle(el) {
      fillMarked(el, texts.classTitle, { name: this.name });
    },
    lowers() {
      const scale = this.scale();
      return classRank(scale, this.wanted) < classRank(scale, this.current);
    },
    async submit() {
      this.error = "";
      if (this.wanted === this.current) { this.$root.close(); return; }
      const lowering = this.lowers();
      if (lowering && !this.confirming) { this.confirming = true; return; }
      this.busy = true;
      const res = await ragRequest(
        "PUT", collectionUrl(doc, "/" + encodeURIComponent(this.name) + "/data-class"),
        { data_class: this.wanted, confirm_lower: lowering });
      this.busy = false;
      if (res.handled) return;
      if (!res.ok) { this.error = res.error; return; }
      this.confirming = false;
      this.$root.close();
      showToast("success", fmtHtml(texts.classSaved, { name: this.name }));
      reloadCollections(doc, htmx);
    },
  };
}

export function createDeleteCollection(deps) {
  const { texts, doc, htmx, ragRequest, showToast } = deps;
  return {
    name: "", points: null, typed: "", busy: false, error: "",
    open(detail) {
      this.name = detail.name;
      this.points = detail.points;
      this.typed = "";
      this.error = "";
      this.$root.showModal();
    },
    close() { this.$root.close(); },
    markTitle(el) {
      fillMarked(el, texts.deleteTitle, { name: this.name });
    },
    markPoints(el) {
      fillMarked(el, texts.points, { points: this.points });
    },
    async submit() {
      this.error = "";
      this.busy = true;
      const res = await ragRequest("DELETE", collectionUrl(doc, "/" + encodeURIComponent(this.name)));
      this.busy = false;
      if (res.handled) return;
      if (!res.ok) { this.error = res.error; return; }
      this.$root.close();
      showToast("success", fmtHtml(texts.deleted, { name: this.name }));
      reloadCollections(doc, htmx);
    },
  };
}

// "Create grant" of the list's warning: the operator role's global grant.
export async function createOperatorGrant(button, deps) {
  const { texts, doc, htmx, ragRequest, showToast } = deps;
  button.disabled = true;
  const res = await ragRequest("POST", collectionUrl(doc, "/operator-grant"));
  if (res.handled) return;
  if (!res.ok) {
    button.disabled = false;
    showToast("error", texts.grantFailed + " " + escapeHtml(res.error));
    return;
  }
  reloadCollections(doc, htmx);
}

// The document rights of a collection: the identity filter of the MCP server (switched by marking
// the grants) and the rights the jobs writing into it derived from their sources, a partial.
export function createDocRights(deps) {
  const { texts, doc, htmx, ragRequest, showToast } = deps;
  return {
    name: "", configured: false, marked: false, busy: false, error: "",
    open(detail) {
      this.name = detail.name;
      this.configured = !!detail.configured;
      this.marked = !!detail.marked;
      this.error = "";
      this.busy = false;
      this.$root.showModal();
      const query = "?collection=" + encodeURIComponent(this.name) + "&connection=" + encodeURIComponent(collectionConnection(doc));
      htmx.ajax("GET", "/partials/ingest/collection-rights" + query, { target: "#doc-rights-jobs", swap: "innerHTML" });
    },
    markTitle(el) { fillMarked(el, texts.docRightsTitle, { name: this.name }); },
    filtered() { return this.configured || this.marked; },
    stateText() {
      if (this.configured) return texts.identityConfigured;
      return this.marked ? texts.identityMarked : texts.identityOff;
    },
    canSwitch() { return !this.busy && !this.configured; },
    switchLabel() { return this.marked ? texts.identitySwitchOff : texts.identitySwitchOn; },
    async toggle() {
      this.error = "";
      this.busy = true;
      const on = !this.marked;
      const res = await ragRequest(
        "PUT", collectionUrl(doc, "/" + encodeURIComponent(this.name) + "/identity-filter"), { on: on });
      this.busy = false;
      if (res.handled) return;
      if (!res.ok) { this.error = res.error; return; }
      this.marked = on;
      showToast("success", fmtHtml(texts.identitySaved, { name: this.name }));
      reloadCollections(doc, htmx);
    },
  };
}

// The page's listeners outside the components: "New collection" in the header, "Create
// grant", the connection selector and a list that could not be loaded.
export function installCollectionListeners(win, doc, deps) {
  doc.addEventListener("click", (event) => {
    const target = event.target;
    if (!target || typeof target.closest !== "function") return;
    if (target.closest("[data-collection-new]")) {
      const dialog = doc.getElementById("create-collection-modal");
      if (dialog) dialog.showModal();
      return;
    }
    const grant = target.closest("[data-collection-grant]");
    if (grant) createOperatorGrant(grant, deps);
  });
  doc.addEventListener("submit", (event) => {
    if (event.target && event.target.id === "collection-connection-form") event.preventDefault();
  });
  doc.addEventListener("change", (event) => {
    const select = event.target;
    if (!select || select.id !== "collection-connection") return;
    win.history.replaceState(null, "", "/collections?connection=" + encodeURIComponent(select.value));
  });
  doc.addEventListener("htmx:responseError", (event) => {
    showListError(event.detail || {}, deps.texts);
  });
}

export function installCollections(win, doc) {
  const { actions, toaster } = pageCore(doc, win);
  const deps = {
    texts: readIsland(TEXTS_ISLAND, doc),
    doc,
    get htmx() { return win.htmx; },
    ragRequest: actions.ragRequest,
    showToast: (type, html) => toaster.show(type, html),
  };
  installCollectionListeners(win, doc, deps);
  doc.addEventListener("alpine:init", () => {
    win.Alpine.data("newCollection", () => createNewCollection(deps));
    win.Alpine.data("editRoles", () => createEditRoles(deps));
    win.Alpine.data("editDataClass", () => createEditDataClass(deps));
    win.Alpine.data("deleteCollection", () => createDeleteCollection(deps));
    win.Alpine.data("docRights", () => createDocRights(deps));
  });
}

if (typeof document !== "undefined" && typeof window !== "undefined") {
  installCollections(window, document);
}
