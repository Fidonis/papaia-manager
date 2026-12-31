// The review of an add-on upgrade (addon_upgrade.html, T-UI-03) as the Alpine component
// `addonUpgrade`. The plan is drawn from JSON; the add-on's name, whether this core can
// upgrade add-ons and the one sentence put together in the browser come from the data island
// `mgr-addon-upgrade`. Browser globals are injected, so the module runs under node --test.
import { csrfToken } from "../../core/csrf.js";
import { fmt } from "../../core/format.js";

export function createAddonUpgrade(page, { doc, fetchImpl, authGuard, clock }) {
  var name = page.name;
  var supported = page.supported;
  var T = page.texts;
  var csrf = function () { return csrfToken(doc); };
  var base = "/api/v1/addons/" + encodeURIComponent(name);
  var messageOf = async function (r) {
    try {
      var e = await r.json();
      if (e.detail && e.detail.message) return e.detail.field + ": " + e.detail.message;
      return typeof e.detail === "string" ? e.detail : JSON.stringify(e.detail || e);
    } catch (_) { return String(r.status); }
  };
  return {
    supported: supported, loading: supported, error: "", data: null, plan: null,
    values: {}, backup: true, submitting: false, applied: false,
    // The opt-in for images the bill of materials does not list; the plan is made with it.
    acceptImages: false,
    // Whether the realm roles the new version drops are ticked for deletion; never by itself,
    // and not kept from an earlier plan.
    deleteRoles: false,
    jobId: null, jobStatus: "", log: "",

    get missing() {
      var self = this;
      return ((this.plan && this.plan.needs_input) || []).filter(function (k) {
        return !(self.values[k] || "").trim();
      });
    },
    get canApply() {
      return !!this.plan && !this.plan.blocked && !this.plan.in_place
        && this.missing.length === 0 && !this.submitting;
    },
    // The parts of the plan that can refuse or warn on their own, besides the gate (`compat`):
    // each has a `message` and `warnings`. `data` is the first (core 1.14.0), and a part this
    // release does not know is shown the same way. An older core has none.
    get parts() {
      var plan = this.plan || {};
      return Object.keys(plan)
        .map(function (k) { return plan[k]; })
        .filter(function (p) { return p && typeof p === "object" && "message" in p; });
    },
    get refusals() {
      var names = (this.plan && this.plan.names) || {};
      return this.parts.map(function (p) { return p.message; }).filter(Boolean)
        .concat(names.refusals || []);
    },
    get imagesRefused() {
      var images = this.plan && this.plan.images;
      return !!images && images.status === "refused";
    },
    // Nothing is started by this upgrade (the add-on is stopped), so its images were not
    // checked; a later start refuses unlisted ones and has no opt-in of its own.
    get imagesNotChecked() {
      var images = this.plan && this.plan.images;
      return !!images && images.status === "not-checked";
    },
    // The gate gives a reason also for a verdict that does not refuse: a manifest without a
    // requirement is UNKNOWN.
    get gateRefuses() {
      var refused = ["INCOMPATIBLE", "ERROR"].includes(this.plan.compat.status);
      return this.plan.blocked && (refused || (!this.refusals.length && !this.imagesRefused));
    },
    get warnings() {
      return this.parts.reduce(
        function (all, p) { return all.concat(p.warnings || []); },
        this.plan.blocked ? [] : this.plan.compat.warnings,
      );
    },
    // The image references of the add-on's configuration the upgrade changes (`image_pins`,
    // core 1.14.0): replaced by the new version's, or removed so that the default of its compose
    // file applies. The ones that stay are warnings already. An older core sends no such part.
    get replacedImages() {
      var pins = this.plan && this.plan.image_pins;
      return (pins && pins.replaced) || [];
    },
    get removedImages() {
      var pins = this.plan && this.plan.image_pins;
      return (pins && pins.removed) || [];
    },
    get changesImages() {
      return this.replacedImages.length > 0 || this.removedImages.length > 0;
    },
    get hasConfigurationChanges() {
      var env = this.plan.env;
      return this.changesImages || env.new.length > 0 || env.removed.length > 0
        || env.default_changed.length > 0;
    },
    get hasManifestChanges() {
      var m = this.plan.manifest;
      return this.apiChanged || m.attach.added.length || m.attach.removed.length
        || this.hasManualSteps;
    },
    get apiChanged() {
      var a = this.plan.manifest.addon_api;
      return this.show(a.from) !== this.show(a.to);
    },
    show: function (v) {
      if (v === null || v === undefined) return "–";
      return Array.isArray(v) ? v.join(", ") : String(v);
    },
    // The steps the new version adds to `install_notes`; an older core does not send them.
    get newInstallNotes() {
      return (this.plan && this.plan.manifest.install_notes_added) || [];
    },
    get hasManualSteps() {
      var m = this.plan.manifest;
      return m.keycloak.clients_added.length || Object.keys(m.keycloak.mappers_added).length
        || m.replace_secrets_added.length || this.newInstallNotes.length;
    },
    // The label of the button: "Upgrade to {version}" in the language of the page.
    get applyLabel() {
      if (!this.plan) return "";
      var confirming = this.plan.names && this.plan.names.confirmation_required;
      return fmt(confirming ? T.confirmUpgradeTo : T.upgradeTo, { version: this.plan.candidate.version });
    },

    load: async function () {
      if (!this.supported) return;
      var request = {};
      if (this.data) request.revision = this.data.revision;
      if (this.acceptImages) request.accept_unlisted_images = true;
      try {
        var r = await fetchImpl(base + "/upgrade-plan", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf() },
          body: JSON.stringify(request),
        });
        if (authGuard(r)) return;
        if (!r.ok) { this.error = await messageOf(r); return; }
        var data = await r.json();
        this.data = data;
        this.plan = data.plan;
        this.deleteRoles = false;
      } catch (e) {
        this.error = String(e);
      } finally {
        this.loading = false;
      }
    },

    // The plan again, after the image opt-in changed; nothing can be applied meanwhile.
    replan: async function () {
      this.submitting = true;
      this.error = "";
      await this.load();
      this.submitting = false;
    },

    apply: async function () {
      this.submitting = true;
      this.error = "";
      var env = {};
      var self = this;
      var roles = this.data.role_removal;
      Object.keys(this.values).forEach(function (k) {
        var v = (self.values[k] || "").trim();
        if (v) env[k] = v;
      });
      // The confirmation of exactly the shown roles and who holds them.
      var confirmRoles = this.deleteRoles && roles && roles.state === "listed" ? roles.confirm : undefined;
      try {
        var r = await fetchImpl(base + "/upgrade", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf() },
          // accept_names is the hash of exactly the shown names, only when one is asked for.
          body: JSON.stringify({
            env: env,
            revision: this.data.revision,
            backup: this.backup,
            accept_names: this.plan.names && this.plan.names.confirmation_required ? this.plan.names.hash : undefined,
            accept_unlisted_images: this.acceptImages || undefined,
            confirm_delete_roles: confirmRoles,
          }),
        });
        if (authGuard(r)) return;
        if (!r.ok) {
          this.error = await messageOf(r);
          // The confirmed list may be out of date: the plan is asked for again, which unticks
          // the box, and the refusal stays on the page.
          if (r.status === 409 && confirmRoles) await this.load();
          this.submitting = false;
          return;
        }
        var job = await r.json();
        this.jobId = job.job_id;
        this.jobStatus = "queued";
        this.applied = true;
        this.follow();
      } catch (e) {
        this.error = String(e);
        this.submitting = false;
      }
    },

    follow: function () {
      var self = this;
      var tick = async function () {
        try {
          var j = await (await fetchImpl("/api/v1/jobs/" + self.jobId)).json();
          var l = await (await fetchImpl("/api/v1/jobs/" + self.jobId + "/log")).json();
          self.jobStatus = j.status;
          self.log = l.log;
          if (j.status === "succeeded" || j.status === "failed") return;
        } catch (_) {}
        clock.setTimeout(tick, 1500);
      };
      tick();
    },
  };
}
