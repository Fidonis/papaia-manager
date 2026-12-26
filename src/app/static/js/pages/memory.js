// The pages under "Memory" (memory*.html): company and teams, inbox, entry form, history.
//
// Every page works without this module: the forms are plain forms and the server checks,
// explains and shows everything. The module adds comfort only: the focus on what the last
// action did, a counter and the preview of the model's line while typing, a guard against
// sending a form twice, and the browser's question before typed text is lost. What somebody
// typed is only ever set as text, and it goes nowhere but into the form.
import { fmt } from "../core/format.js";

// The text as papaia-memory stores it: without the marks that join emoji, composed.
function stored(text) {
  return text.replace(/[\u200c\u200d\ufe0e\ufe0f]/g, "").normalize("NFC");
}

// The line a model reads, as papaia-memory writes it (app/core/shared_memory.py, model_line):
// every bracket becomes a round one, but the two quotation marks Unicode counts as brackets.
export function modelLine(source, text, binding) {
  const plain = stored(text).split(/\s+/).filter(Boolean).join(" ")
    .replace(/(?![\u201a\u201e])\p{Ps}/gu, "(").replace(/\p{Pe}/gu, ")");
  return `- (${source}${binding ? ", binding" : ""}) ${plain}`;
}

// Characters as the server counts them: an emoji is one, a line break becomes one space and
// spaces around the text do not count.
export function countCharacters(text) {
  return Array.from(stored(text).replace(/\s*[\r\n\u2028\u2029]+\s*/g, " ").trim()).length;
}

export function countText(count, limit, texts) {
  return count <= limit
    ? fmt(texts.left, { count: limit - count })
    : fmt(texts.over, { count: count - limit });
}

// The focus goes to what the last action did, or to the summary of errors.
export function focusMessage(doc) {
  const target =
    doc.querySelector("[data-memory-focus-inside] [tabindex]") || doc.querySelector("[data-memory-focus]");
  if (target) target.focus();
}

// A form is sent once. Its button stays focusable and says that something is under way; the
// server would do the change only once anyway (the key of the form).
export function guardForm(form, onSend) {
  let sent = false;
  form.addEventListener("submit", (event) => {
    if (sent) {
      event.preventDefault();
      return;
    }
    sent = true;
    for (const button of form.querySelectorAll('button[type="submit"]')) button.setAttribute("aria-disabled", "true");
    if (onSend) onSend();
  });
  return () => {
    sent = false;
    for (const button of form.querySelectorAll('button[type="submit"]')) button.removeAttribute("aria-disabled");
  };
}

export function installEntryForm(root, win) {
  const form = root.querySelector("form");
  const field = root.querySelector("#text");
  const counter = root.querySelector("#memory-count");
  const spoken = root.querySelector("#memory-count-spoken");
  const preview = root.querySelector("#memory-preview");
  const saving = root.querySelector("#memory-saving");
  const limit = Number(root.dataset.limit);
  const texts = root.dataset;
  const state = () => JSON.stringify([field.value, choice("group"), choice("data_class")]);

  function choice(name) {
    const picked = form.querySelector(`input[name="${name}"]:checked`);
    return picked ? picked.value : "";
  }

  let timer = null;
  function update() {
    const count = countCharacters(field.value);
    const text = countText(count, limit, texts);
    counter.hidden = false;
    counter.textContent = text;
    counter.classList.toggle("font-semibold", count > limit);
    // Spoken after a pause, and only once it gets tight: not on every key.
    win.clearTimeout(timer);
    if (count > limit * 0.9) timer = win.setTimeout(() => { spoken.textContent = text; }, 1000);
    else spoken.textContent = "";
    if (!preview) return;
    preview.hidden = count === 0;
    preview.querySelector("code").textContent = modelLine(texts.source, field.value, choice("group") === "binding");
  }

  const before = state();
  let leaving = false;
  field.addEventListener("input", update);
  form.addEventListener("change", update);
  const release = guardForm(form, () => {
    leaving = true;
    saving.textContent = texts.saving;
  });
  win.addEventListener("beforeunload", (event) => {
    if (!leaving && state() !== before) event.preventDefault();
  });
  // Back from the next page: the browser may show this one as it was left.
  win.addEventListener("pageshow", (event) => {
    if (!event.persisted) return;
    leaving = false;
    saving.textContent = "";
    release();
  });
  update();
}

export function install(doc, win) {
  focusMessage(doc);
  const entry = doc.getElementById("memory-form");
  if (entry) installEntryForm(entry, win);
  for (const form of doc.querySelectorAll('#pk-main form[method="post"]')) {
    if (!entry || !entry.contains(form)) guardForm(form);
  }
}

if (globalThis.document) install(document, window);
