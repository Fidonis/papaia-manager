// The page "Models" (model_config.html and model_config_edit.html).
//
// Every change goes the same way: `check` asks the core what it would do, a server outside the
// installation is confirmed first, the change is shown for review and only then applied; the
// job that starts the gateway with it is followed by the job strip, and the page reloads when
// it has ended. A refusal of a field is shown at the field. Texts of the server reach the page
// as text, never as markup. A provider key is read from its field when a request is made and
// kept nowhere else. Everything the page talks to comes in as an argument; the bottom of this
// file wires it up.
import { escapeHtml, fmt } from "../core/format.js";
import { readIsland } from "../core/islands.js";
import { pageCore } from "../core/page.js";

const API = "/api/v1/model-config";
const LIST = "/models/manage";

// The errors of a refusal, each with `text` in the reader's language; [] for any other failure.
export function errorsOf(failure) {
  const detail = failure && failure.body && failure.body.detail;
  return detail && Array.isArray(detail.errors) ? detail.errors : [];
}

// The fields of the form of one model, as the API takes them. All of them are texts: the core
// checks them and names the one it refuses.
export function readEntry(doc) {
  const value = (id) => doc.getElementById(id).value;
  const remove = doc.getElementById("model-remove-key");
  return {
    name: value("model-name"),
    url: value("model-url"),
    model: value("model-model"),
    type: value("model-type"),
    data_class: value("model-class"),
    context: value("model-context"),
    features: Array.from(doc.querySelectorAll("input.model-feature"))
      .filter((box) => box.checked)
      .map((box) => box.value),
    price_input: value("model-price-input"),
    price_output: value("model-price-output"),
    remove_key: Boolean(remove && remove.checked),
  };
}

export function installModelConfig(doc, { texts, actions, report, toaster, navigate, reload, events }) {
  const el = (id) => doc.getElementById(id);
  const form = el("model-form");
  const list = el("model-config");
  const page = form || list;
  if (!page) return null;
  const revision = page.dataset.revision;
  let trusted = [];
  let onTrust = null;
  let reviewed = null;

  const item = (text) => {
    const node = doc.createElement("li");
    node.textContent = text;
    return node;
  };
  const toggle = (id, shown) => el(id).classList.toggle("hidden", !shown);
  const change = () => ({
    revision,
    entry: readEntry(doc),
    new: form.dataset.new === "true",
    key: el("model-key").value,
  });

  function clearErrors() {
    doc.querySelectorAll(".model-error").forEach((node) => { node.textContent = ""; });
    const general = el("model-form-errors");
    if (general) general.replaceChildren();
  }

  function showErrors(errors) {
    clearErrors();
    const fields = Array.from(doc.querySelectorAll(".model-error"));
    const general = el("model-form-errors");
    for (const error of errors) {
      const detail = error.message && error.message !== error.text ? ` ${error.message}` : "";
      const text = `${error.text || ""}${detail}`;
      const field = fields.find((node) => node.dataset.field === error.field);
      if (field) field.textContent = text;
      else if (general) general.appendChild(item(error.entry ? `${error.entry}: ${text}` : text));
      else toaster.show("error", escapeHtml(text));
    }
  }

  // A server outside the installation is the person's to confirm; `again` repeats the request,
  // which carries the confirmed servers from then on.
  function refused(failure, again) {
    const errors = errorsOf(failure);
    const origins = errors.filter((e) => e.code === "untrusted_endpoint" && e.origin).map((e) => e.origin);
    if (origins.length && origins.length === errors.length) {
      el("model-trust-hosts").replaceChildren(...origins.map(item));
      onTrust = () => {
        trusted = Array.from(new Set([...trusted, ...origins]));
        again();
      };
      el("model-trust").showModal();
    } else if (errors.length) {
      showErrors(errors);
    } else {
      report(failure);
    }
  }

  function review(result, request) {
    if (result.status === "unchanged") {
      toaster.show("info", escapeHtml(texts.unchanged));
      return;
    }
    el("model-review-changes").replaceChildren(
      ...result.changes.map((c) => item(`${texts.actions[c.action] || c.action}: ${c.name}`)),
      ...result.defaults_changed.map((role) => item(fmt(texts.defaultChanged, { role }))),
      ...result.trust_added.map((server) => item(fmt(texts.serverConfirmed, { server }))),
    );
    el("model-review-warnings").replaceChildren(
      ...result.warnings.map((w) => item(w.entry ? `${w.entry}: ${w.text}` : w.text)),
    );
    el("model-review-comment-names").textContent = result.comments_lost.join(", ");
    toggle("model-review-comments", result.comments_lost.length > 0);
    toggle("model-review-key", result.new_key);
    toggle("model-review-reindex", result.reindex);
    toggle("model-review-chat", result.restart_chat);
    toggle("model-review-four-eyes", result.four_eyes);
    reviewed = request;
    el("model-review").showModal();
  }

  async function submit(request) {
    clearErrors();
    const body = { ...request, trust: trusted };
    const result = await actions.send("POST", `${API}/check`, body);
    if (!result.ok) return refused(result.failure, () => submit(request));
    return review(await result.response.json(), body);
  }

  async function apply() {
    const body = reviewed;
    reviewed = null;
    el("model-review").close();
    if (!body) return;
    const result = await actions.send("POST", `${API}/apply`, body);
    if (!result.ok) {
      refused(result.failure, () => submit(body));
      return;
    }
    const data = await result.response.json();
    if (data.status === "unchanged") toaster.show("info", escapeHtml(texts.unchanged));
    else navigate(LIST);
  }

  async function test() {
    clearErrors();
    const out = el("model-test-result");
    const button = el("model-test");
    out.textContent = texts.testing;
    out.className = "text-sm";
    button.disabled = true;
    const result = await actions.send("POST", `${API}/test`, { ...change(), trust: trusted });
    button.disabled = false;
    if (!result.ok) {
      out.textContent = "";
      refused(result.failure, test);
      return;
    }
    const data = await result.response.json();
    out.textContent = data.message;
    out.className = data.ok ? "text-sm text-success" : "text-sm text-error";
  }

  async function decide(verb, done) {
    const id = el("model-pending").dataset.change;
    const result = await actions.send("POST", `${API}/changes/${encodeURIComponent(id)}/${verb}`);
    if (result.ok) done();
    else refused(result.failure, () => decide(verb, done));
  }

  el("model-trust-cancel").addEventListener("click", () => {
    onTrust = null;
    el("model-trust").close();
  });
  el("model-trust-confirm").addEventListener("click", () => {
    const then = onTrust;
    onTrust = null;
    el("model-trust").close();
    if (then) then();
  });
  el("model-review-cancel").addEventListener("click", () => {
    reviewed = null;
    el("model-review").close();
  });
  el("model-review-apply").addEventListener("click", apply);

  if (form) {
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      return submit(change());
    });
    el("model-test").addEventListener("click", test);
    // A confirmed server is confirmed for the address it was asked about: a corrected address
    // must not take the one before it along, which the page could not remove again.
    el("model-url").addEventListener("input", () => { trusted = []; });
    return { submit, test };
  }

  doc.querySelectorAll("button.model-remove").forEach((button) => {
    button.addEventListener("click", () => submit({ revision, remove: [button.dataset.name] }));
  });
  el("model-defaults-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const defaults = {};
    doc.querySelectorAll("select.model-default").forEach((select) => {
      if (select.value !== select.dataset.current) defaults[select.dataset.role] = select.value;
    });
    if (!Object.keys(defaults).length) {
      toaster.show("info", escapeHtml(texts.unchanged));
      return undefined;
    }
    return submit({ revision, defaults });
  });
  const approve = el("model-approve");
  if (approve) approve.addEventListener("click", () => decide("approve", () => navigate(LIST)));
  const reject = el("model-reject");
  if (reject) reject.addEventListener("click", () => decide("reject", reload));

  // The job strip announces its state after every poll; when a job that was running has ended,
  // the list is no longer what it was.
  const strip = el("config-job-status");
  let running = Boolean(strip && strip.dataset.active === "true");
  events.addEventListener("papaia-model-job", (event) => {
    if (event.detail.active) running = true;
    else if (running) reload();
  });
  return { submit };
}

if (globalThis.document && globalThis.document.getElementById("model-config-texts")) {
  const { actions, report, toaster } = pageCore();
  installModelConfig(globalThis.document, {
    texts: readIsland("model-config-texts"),
    actions,
    report,
    toaster,
    navigate: (url) => globalThis.window.location.assign(url),
    reload: () => globalThis.window.location.reload(),
    events: globalThis.window,
  });
}
