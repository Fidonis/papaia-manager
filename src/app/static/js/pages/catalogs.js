// Add-on catalogs (catalogs.html), T-UI-03.
//
// The page has two dialogs, "Add catalog" and "Edit catalog"; the module adds the listeners
// their elements used to carry as on* attributes and finds the elements by their ids, which
// stay as they were. A button with `data-dialog-open` / `data-dialog-close` opens or closes
// the dialog of that id. The list (partials/catalog_list.html, swapped in by htmx) carries
// the Alpine component `catalogRow` per catalog: refresh, delete after a question, and the
// edit dialog filled from the row's data attributes. The sentences come from the data island
// `catalogs-texts`. Everything the page talks to comes in as an argument; the bottom of this
// file wires it up.
//
// From core 1.15.0 a catalog is attached through papaia-ctl. What it would accept comes back as
// a refusal with a `proposal`; the component `catalogReview` shows it and sends the request
// again with `accept` set to the proposal's `confirmation`, so that what is accepted is what was
// shown. `ask()` hands it over as the window event `catalog-review`.
import { csrfToken } from "../core/csrf.js";
import { readIsland } from "../core/islands.js";
import { pageCore } from "../core/page.js";

// The proposal of a refused request, or null.
export function proposalOf(failure) {
  const detail = failure && failure.body && failure.body.detail;
  return detail && typeof detail === "object" && detail.proposal ? detail.proposal : null;
}

// Why a request was refused, in the server's words (papaia-ctl's reason among them).
export function reasonOf(failure) {
  const detail = failure && failure.body && failure.body.detail;
  if (typeof detail === "string") return detail;
  if (detail && typeof detail.message === "string") return detail.message;
  return String((failure && failure.status) || "");
}

export function installCatalogPage(doc, { texts, actions, fetchImpl, htmx, alert, ask }) {
  const el = (id) => doc.getElementById(id);

  function submitAddCatalog(event) {
    event.preventDefault();
    const form = el("add-catalog-form");
    const type = form.elements["type"].value;
    const body = { name: form.elements["name"].value, type: type };
    if (type === "git") {
      body.url = form.elements["url"].value;
      body.ref = form.elements["ref"].value;
    } else {
      body.path = form.elements["path"].value;
    }
    return fetchImpl("/api/v1/catalogs", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": csrfToken(doc),
      },
      body: JSON.stringify(body),
    }).then(async function (r) {
      if (actions.authGuard(r)) return;
      if (!r.ok) {
        let detail = r.status;
        try { const e = await r.json(); detail = e.detail || JSON.stringify(e); } catch { /* the status stands */ }
        if (detail && detail.proposal) {
          el("add-catalog-modal").close();
          ask({ url: "/api/v1/catalogs", body, proposal: detail.proposal });
          return;
        }
        alert(texts.addFailed + " " + detail);
        return;
      }
      el("add-catalog-modal").close();
      htmx().ajax("GET", "/partials/catalogs", { target: "#catalog-list", swap: "innerHTML" });
    });
  }

  function toggleCatalogFields(type) {
    const urlField = el("field-url");
    const refField = el("field-ref");
    const pathField = el("field-path");
    const urlInput = urlField.querySelector("input");
    const refInput = refField.querySelector("input");
    const pathInput = pathField.querySelector("input");
    if (type === "local") {
      urlField.classList.add("hidden");
      urlInput.required = false;
      urlInput.disabled = true;
      refField.classList.add("hidden");
      refInput.required = false;
      refInput.disabled = true;
      pathField.classList.remove("hidden");
      pathInput.required = true;
      pathInput.disabled = false;
    } else {
      pathField.classList.add("hidden");
      pathInput.required = false;
      pathInput.disabled = true;
      urlField.classList.remove("hidden");
      urlInput.required = true;
      urlInput.disabled = false;
      refField.classList.remove("hidden");
      refInput.required = true;
      refInput.disabled = false;
    }
  }

  // Attach a listed catalog, or take over what an attached one changed (`verb`: attach,
  // confirm). Without anything to confirm it is done at once.
  async function catalogRequest(name, verb, body = {}) {
    const url = "/api/v1/catalogs/" + encodeURIComponent(name) + "/" + verb;
    const result = await actions.send("POST", url, body);
    if (result.ok) {
      htmx().ajax("GET", "/partials/catalogs", { target: "#catalog-list", swap: "innerHTML" });
      return true;
    }
    const proposal = proposalOf(result.failure);
    if (proposal) ask({ url, body, proposal });
    else alert(reasonOf(result.failure));
    return false;
  }

  function openEditCatalogModal(name, type, url, ref, path, enabled, autoRefresh, attached) {
    el("edit-name").value = name;
    el("edit-type").value = type;
    el("edit-url").value = url || "";
    el("edit-ref").value = ref || "main";
    el("edit-path").value = path || "";
    el("edit-enabled").checked = !!enabled;
    el("edit-auto-refresh").checked = !!autoRefresh;

    const urlField = el("edit-field-url");
    const refField = el("edit-field-ref");
    const pathField = el("edit-field-path");
    const autoField = el("edit-field-auto-refresh");
    if (type === "local") {
      urlField.classList.add("hidden");
      refField.classList.add("hidden");
      autoField.classList.add("hidden");
      pathField.classList.remove("hidden");
    } else {
      pathField.classList.add("hidden");
      urlField.classList.remove("hidden");
      refField.classList.remove("hidden");
      autoField.classList.remove("hidden");
    }

    el("edit-url").readOnly = !!attached;
    el("edit-path").readOnly = !!attached;
    if (attached) el("edit-attached-hint").classList.remove("hidden");
    else el("edit-attached-hint").classList.add("hidden");

    const form = el("edit-catalog-form");
    form.dataset.name = name;
    form.dataset.type = type;
    form.dataset.ref = ref || "";
    form.dataset.attached = attached ? "true" : "";
    el("edit-catalog-modal").showModal();
  }

  function submitEditCatalog(event) {
    event.preventDefault();
    const form = el("edit-catalog-form");
    const name = form.dataset.name;
    const type = form.dataset.type;
    const attached = form.dataset.attached === "true";
    const ref = type === "git" ? el("edit-ref").value : "";
    const body = { enabled: el("edit-enabled").checked };
    // Where an attached catalog comes from is the core's to change, so it is not sent.
    if (type === "git") {
      if (!attached) {
        body.url = el("edit-url").value;
        body.ref = ref;
      }
      body.auto_refresh = el("edit-auto-refresh").checked;
    } else if (!attached) {
      body.path = el("edit-path").value;
    }
    return actions.catalogUpdate(name, body).then(function (ok) {
      if (!ok) return undefined;
      el("edit-catalog-modal").close();
      // Another branch of an attached catalog is the core's to take over, after a review.
      if (attached && type === "git" && ref !== form.dataset.ref) {
        return catalogRequest(name, "confirm", { ref });
      }
      return undefined;
    });
  }

  doc.querySelectorAll("[data-dialog-open]").forEach((button) => {
    button.addEventListener("click", () => el(button.dataset.dialogOpen).showModal());
  });
  doc.querySelectorAll("[data-dialog-close]").forEach((button) => {
    button.addEventListener("click", () => el(button.dataset.dialogClose).close());
  });
  el("add-catalog-form").addEventListener("submit", submitAddCatalog);
  el("catalog-type-select").addEventListener("change", (event) => toggleCatalogFields(event.target.value));
  el("add-catalog-modal").addEventListener("close", function () {
    el("catalog-type-select").value = "git";
    toggleCatalogFields("git");
  });
  el("edit-catalog-form").addEventListener("submit", submitEditCatalog);

  return { openEditCatalogModal, catalogRequest };
}

// The review of what papaia-ctl would accept. `accept()` sends the shown proposal's own
// `confirmation`; if the server answers with another proposal, that one is shown and has to be
// confirmed again.
export function catalogReview({ actions, htmx }) {
  return {
    proposal: null,
    error: "",
    busy: false,
    changed: false,
    key: "",
    // The key the shown proposal was made with.
    shownKey: "",
    url: "",
    body: {},
    // Counts the reviews, so that an answer to an earlier one does not land in a later one.
    review: 0,

    get keyChanged() {
      return this.key.trim() !== this.shownKey;
    },

    open({ url, body, proposal }) {
      this.review += 1;
      this.url = url;
      this.body = body;
      this.proposal = proposal;
      this.key = "";
      this.shownKey = "";
      this.error = "";
      this.changed = false;
      this.busy = false;
      this.$refs.dialog.showModal();
    },

    close() {
      this.$refs.dialog.close();
    },

    // What the request would accept with the key that was typed in; accepts nothing.
    check() {
      return this.submit(null);
    },

    accept() {
      if (!this.proposal || this.keyChanged) return Promise.resolve();
      return this.submit(this.proposal.confirmation);
    },

    async submit(accept) {
      const key = this.key.trim();
      const body = { ...this.body };
      if (key) body.key = key;
      if (accept) body.accept = accept;
      this.busy = true;
      this.error = "";
      const asked = this.review;
      const result = await actions.send("POST", this.url, body);
      const later = asked !== this.review;
      if (!later) this.busy = false;
      if (result.ok) {
        if (!later) this.close();
        htmx().ajax("GET", "/partials/catalogs", { target: "#catalog-list", swap: "innerHTML" });
        return;
      }
      if (later) return;
      const proposal = proposalOf(result.failure);
      if (!proposal) {
        this.error = reasonOf(result.failure);
        return;
      }
      this.changed = accept !== null;
      this.proposal = proposal;
      this.shownKey = key;
    },
  };
}

// One row of the list. Refreshing is the verb the row is there for; delete asks first. One
// `busy` for the row, so a refresh in flight also locks the menu.
export function catalogRow({ actions, confirm, openEdit, request, alert }) {
  return {
    busy: false,
    jobId: null,
    attach(name) {
      this.busy = true;
      return request(name, "attach").then(() => {
        this.busy = false;
      });
    },
    review(name) {
      this.busy = true;
      return request(name, "confirm").then(() => {
        this.busy = false;
      });
    },
    refresh(name) {
      this.busy = true;
      return actions.catalogAction(name, "refresh", (id) => {
        this.jobId = id;
      }).then(() => {
        this.busy = false;
        this.jobId = null;
      });
    },
    remove(name, question) {
      if (!confirm(question)) return Promise.resolve();
      this.busy = true;
      // papaia-ctl refuses to detach a catalog whose add-ons are installed; its reason is shown.
      return actions.catalogDelete(name, (failure) => alert(reasonOf(failure))).then(() => {
        this.busy = false;
      });
    },
    // The edit item carries the catalog's values (`item`, its data attributes).
    edit(item) {
      const d = item.dataset;
      openEdit(d.name, d.type, d.url, d.ref, d.path, d.enabled === "true", d.autoRefresh !== "false",
        d.attached === "true");
    },
  };
}

// The page: module scripts run once the document is parsed, so the dialogs are there; the
// rows are registered for Alpine, which starts after this module ran.
if (globalThis.document && document.getElementById("catalogs-texts")) {
  const { actions } = pageCore();
  const htmx = () => window.htmx;
  const alert = (text) => window.alert(text);
  const page = installCatalogPage(document, {
    texts: readIsland("catalogs-texts"),
    actions,
    fetchImpl: (...args) => window.fetch(...args),
    htmx,
    alert,
    ask: (detail) => window.dispatchEvent(new window.CustomEvent("catalog-review", { detail })),
  });
  document.addEventListener("alpine:init", () => {
    window.Alpine.data("catalogReview", () => catalogReview({ actions, htmx }));
    window.Alpine.data("catalogRow", () =>
      catalogRow({
        actions,
        alert,
        confirm: (text) => window.confirm(text),
        openEdit: page.openEditCatalogModal,
        request: page.catalogRequest,
      }));
  });
}
