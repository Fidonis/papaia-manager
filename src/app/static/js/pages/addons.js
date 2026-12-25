// Add-ons (addons.html) and an add-on's page (addon_detail.html), T-UI-03.
//
// Both pages load their body through htmx (partials/addon_gallery.html,
// partials/addon_detail_content.html); the controls in it are Alpine components this module
// registers when Alpine starts, so the swapped-in markup carries no script and its
// expressions only call what a component offers:
//
//   catalogRefresh  the "Refresh catalogs" button in the header of the add-ons page;
//   addonControls   the verbs of one add-on (partials/_addon_controls.html): start, stop,
//                   install with its form, remove and uninstall after their dialogs, the
//                   maintenance actions, the rollback and the configuration editor. The
//                   uninstall and rollback dialogs ask which realm roles could go as well.
//
// The macros say where a verb runs (`detail` on the add-on's page, `gallery` on a gallery
// card); the component maps it to the action of core/actions.js that redraws that view and
// refuses any other value. Everything the components talk to comes in as an
// argument; the bottom of this file wires up the page.
import { describeFailure } from "../core/errors.js";
import { pageCore } from "../core/page.js";

// The values of the install form worth sending: a secret or marker field only when filled,
// any other field only when it differs from the example the add-on ships.
export function installEnv(inputs) {
  const env = {};
  inputs.forEach((el) => {
    const val = el.value.trim();
    const omit = el.dataset.omitIfEmpty === "1";
    const send = omit ? val !== "" : val !== (el.dataset.example || "");
    if (send) env[el.dataset.envKey] = val;
  });
  return env;
}

// The values of the configuration editor worth sending: a blank secret keeps its value, any
// other field is sent when it has a value or had one.
export function configEnv(inputs) {
  const env = {};
  inputs.forEach((el) => {
    const val = el.value.trim();
    const send = el.dataset.isSecret === "1" ? val !== "" : (val !== "" || el.dataset.initial !== "");
    if (send) env[el.dataset.envKey] = val;
  });
  return env;
}

// Whether an input of the configuration editor holds a change.
export function inputChanged(el) {
  if (el.dataset.isSecret === "1") return el.value.trim() !== "";
  return el.value !== (el.dataset.initial ?? "");
}

// Fetches every git catalog again, then redraws the gallery: a version a catalog published
// since the last refresh only shows up as an upgrade after this. catalogAction
// (core/actions.js) tells each outcome; a refusal in three parts with its reference.
export function refreshAllCatalogs({ actions, fetchImpl, htmx }) {
  return fetchImpl("/api/v1/catalogs")
    .then((r) => (actions.authGuard(r) || !r.ok ? [] : r.json()))
    .then((catalogs) => Promise.all(
      catalogs.filter((c) => (c.type === "git" || c.attached) && c.enabled)
        .map((c) => actions.catalogAction(c.name, "refresh")),
    ))
    .then(() => htmx().ajax("GET", "/partials/addons", { target: "#addon-gallery", swap: "innerHTML" }));
}

export function catalogRefresh(deps) {
  return {
    busy: false,
    refreshAll() {
      this.busy = true;
      return refreshAllCatalogs(deps).finally(() => {
        this.busy = false;
      });
    },
  };
}

export function addonControls({ actions, htmx, describe, win }) {
  // The views a macro may name (its `fn` argument) and the action that redraws each.
  const VERB_ACTIONS = {
    detail: actions.addonAction,
    gallery: actions.galleryAction,
  };
  function verbAction(fn) {
    if (!Object.prototype.hasOwnProperty.call(VERB_ACTIONS, fn)) throw new Error(`unknown add-on view ${fn}`);
    return VERB_ACTIONS[fn];
  }

  return {
    busy: false,
    activeVerb: "",
    // The rollback dialog: "code" or "data".
    mode: "",
    // A refused maintenance action, in three parts.
    refused: "",
    refusedTodo: "",
    refusedReference: "",
    // The configuration editor.
    editMode: false,
    dirty: false,
    // The review of an install (core 1.15.0): what papaia-ctl says the add-on brings, and the
    // request it was made for. `installRefusal` is why papaia-ctl or the manager refused.
    review: null,
    installRefusal: "",
    acceptImages: false,
    // Counts the closed install dialogs, so that an answer that comes too late is dropped.
    closed: 0,
    // The realm roles that could go with an uninstall or a rollback (partials/_role_removal.html):
    // what the API answered, and whether they are ticked for deletion. Asked for again each time
    // a dialog opens, and never ticked by itself.
    roleOffer: null,
    rolesLoading: false,
    deleteRoles: false,
    // Counts the questions about roles, so that an answer to an earlier dialog is dropped.
    roleQuestion: 0,

    // A verb without a dialog (start, stop) or after its dialog (remove, uninstall). The
    // buttons stay locked once the job runs: the swap that follows replaces them.
    run(fn, name, verb, body) {
      this.busy = true;
      this.activeVerb = verb;
      return verbAction(fn)(name, verb, body || {}).then((ok) => {
        if (!ok) {
          this.busy = false;
          this.activeVerb = "";
        }
      });
    },

    // A verb confirmed in the dialog `ref` (removeModal, uninstallModal).
    confirmRun(ref, fn, name, verb) {
      this.$refs[ref].close();
      return this.run(fn, name, verb);
    },

    forgetRoles() {
      this.roleQuestion += 1;
      this.roleOffer = null;
      this.rolesLoading = false;
      this.deleteRoles = false;
    },

    // What `addon <kind>` of `name` could delete: kind is "uninstall" or "rollback".
    loadRoles(name, kind) {
      this.forgetRoles();
      const asked = this.roleQuestion;
      this.rolesLoading = true;
      return actions.ragRequest("GET", "/api/v1/addons/" + name + "/" + kind + "-roles").then((result) => {
        if (asked !== this.roleQuestion) return;
        this.roleOffer = result.ok ? result.data : { state: "unlisted" };
        this.rolesLoading = false;
      });
    },

    // What a ticked deletion adds to a request: the confirmation of exactly the shown list.
    rolesConfirmation() {
      const offer = this.roleOffer;
      return this.deleteRoles && offer && offer.state === "listed" ? { confirm_delete_roles: offer.confirm } : {};
    },

    openUninstall(name) {
      this.$refs.uninstallModal.showModal();
      return this.loadRoles(name, "uninstall");
    },

    uninstall(fn, name) {
      const body = this.rolesConfirmation();
      this.$refs.uninstallModal.close();
      return this.run(fn, name, "uninstall", body);
    },

    // Opens the install dialog when the page was reached from the Modules page (`?install=1`),
    // once: the parameter is dropped, so a redraw of the panel does not ask again.
    openRequestedInstall() {
      const params = new URLSearchParams(win.location.search);
      if (params.get("install") !== "1") return;
      this.$nextTick(() => {
        if (!this.$refs.installModal) return;
        params.delete("install");
        const rest = params.toString();
        win.history.replaceState(null, "", win.location.pathname + (rest ? "?" + rest : ""));
        this.$refs.installModal.showModal();
      });
    },

    // The install form (`form`): the fields worth sending and whether to start afterwards.
    // First what the add-on brings is asked for and shown; a core without that answer
    // installs at once.
    install(form, fn, name, catalog) {
      const env = installEnv(form.querySelectorAll("[data-env-key]"));
      const start = form.querySelector("[name=start]").checked;
      const request = { catalog, env, start };
      this.busy = true;
      this.installRefusal = "";
      const asked = this.closed;
      return actions.send("POST", "/api/v1/addons/" + name + "/install-plan", { catalog }).then(async (result) => {
        const plan = result.ok ? await result.response.json() : null;
        this.busy = false;
        // The dialog was closed while waiting: nothing is installed and nothing is kept.
        if (asked !== this.closed) return undefined;
        if (!plan) {
          this.refuseInstall(result.failure);
          return undefined;
        }
        if (!plan.supported) {
          this.$refs.installModal.close();
          return this.run(fn, name, "install", request);
        }
        this.acceptImages = false;
        this.review = { names: plan.names, request: { ...request, revision: plan.revision } };
        return undefined;
      });
    },

    // Installs what was reviewed. `accept_names` is the hash of exactly the shown names, sent
    // only when a confirmation is asked for. A refusal drops the review: what is confirmed
    // next is shown again first.
    confirmInstall(fn, name) {
      const { names, request } = this.review;
      const body = { ...request, accept_unlisted_images: this.acceptImages };
      if (names.confirmation_required) body.accept_names = names.hash;
      this.busy = true;
      this.activeVerb = "install";
      this.installRefusal = "";
      return verbAction(fn)(name, "install", body, (failure) => this.refuseInstall(failure)).then((ok) => {
        if (ok) {
          this.$refs.installModal.close();
          return;
        }
        this.busy = false;
        this.activeVerb = "";
        this.review = null;
      });
    },

    refuseInstall(failure) {
      const detail = failure.body && failure.body.detail;
      if (typeof detail === "string") {
        this.installRefusal = detail;
        return;
      }
      const parts = describe(failure);
      this.installRefusal = parts.what + " " + parts.todo;
    },

    dropReview() {
      this.review = null;
      this.acceptImages = false;
    },

    closeInstall() {
      this.closed += 1;
      this.dropReview();
    },

    // A maintenance action the add-on declares. A destructive one runs only from its dialog
    // (confirmMaintain), which is what sends `confirmed`; the browser's confirm() is not used,
    // since a browser can switch it off or answer it on its own. A refusal is shown in the
    // section in three parts (`refused`, `refusedTodo`, `refusedReference`).
    maintain(name, action, confirmed) {
      this.busy = true;
      this.activeVerb = action;
      this.clearRefusal();
      return actions.addonMaintenanceAction(name, action, confirmed, (failure) => this.showRefusal(failure))
        .then((ok) => {
          if (!ok) {
            this.busy = false;
            this.activeVerb = "";
          }
        });
    },

    // The run button of the confirmation dialog `ref` of a destructive action.
    confirmMaintain(ref, name, action) {
      this.$refs[ref].close();
      return this.maintain(name, action, true);
    },

    // The panel was redrawn while an action runs (`data-running-action`): keep its buttons
    // locked until the redraw at the end of the job.
    resumeAction(el) {
      const action = el.dataset.runningAction || "";
      if (!action) return;
      this.busy = true;
      this.activeVerb = action;
    },

    clearRefusal() {
      this.refused = "";
      this.refusedTodo = "";
      this.refusedReference = "";
    },

    showRefusal(failure) {
      const parts = describe(failure);
      this.refused = parts.consequence ? parts.what + " " + parts.consequence : parts.what;
      this.refusedTodo = parts.todo;
      this.refusedReference = parts.referenceLabel + ": " + parts.correlationId;
    },

    // `name` only where the dialog asks about realm roles.
    openRollback(name) {
      this.mode = "";
      this.forgetRoles();
      this.$refs.rollbackModal.showModal();
      return name ? this.loadRoles(name, "rollback") : undefined;
    },

    rollback(name) {
      const body = { restore_data: this.mode === "data", ...this.rolesConfirmation() };
      this.$refs.rollbackModal.close();
      this.busy = true;
      return actions.addonAction(name, "rollback", body).then((ok) => {
        if (!ok) this.busy = false;
      });
    },

    // Every input of the editor marks it changed (`input` bubbles up to the card).
    noteInput(event) {
      const el = event.target;
      if (!el || !el.dataset || el.dataset.envKey === undefined) return;
      this.dirty = this.dirty || inputChanged(el);
    },

    cancelEdit() {
      this.$el.querySelectorAll("[data-env-key]").forEach((el) => {
        el.value = el.dataset.isSecret === "1" ? "" : (el.dataset.initial ?? "");
      });
      this.editMode = false;
      this.dirty = false;
    },

    // Saves the configuration, with or without a restart, and redraws the panel when the job
    // has ended.
    saveConfig(name, restart) {
      const env = configEnv(this.$el.querySelectorAll("[data-env-key]"));
      this.$refs.saveConfigModal.close();
      this.busy = true;
      return actions.addonPost(name, "save-config", { env, restart }).then((data) => {
        if (!data) {
          this.busy = false;
          return;
        }
        actions.pollJob(data.job_id, () =>
          htmx().ajax("GET", "/partials/addons/" + name, { target: "#addon-detail", swap: "innerHTML" }));
      });
    },
  };
}

// The page: the components are registered when Alpine starts, which is after this module ran
// (base.html loads page modules before Alpine).
if (globalThis.document) {
  document.addEventListener("alpine:init", () => {
    const { actions, core } = pageCore();
    const htmx = () => window.htmx;
    window.Alpine.data("catalogRefresh", () =>
      catalogRefresh({ actions, fetchImpl: (...args) => window.fetch(...args), htmx }));
    window.Alpine.data("addonControls", () =>
      addonControls({ actions, htmx, describe: (failure) => describeFailure(failure, core.errors), win: window }));
  });
}
