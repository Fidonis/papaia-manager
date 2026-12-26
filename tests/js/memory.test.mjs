// The pages under "Memory" (pages/memory.js) against a stand-in document: the line a model
// reads, the counter, the guard against sending twice, the focus after an action.
import assert from "node:assert/strict";
import { test } from "node:test";

import { countCharacters, countText, focusMessage, guardForm, installEntryForm, modelLine } from "../../src/app/static/js/pages/memory.js";

const TEXTS = { left: "{count} left", over: "{count} too many", saving: "Saving", limit: "10", source: "organisation" };

function element(props = {}) {
  const listeners = {};
  const attributes = {};
  return {
    hidden: false, textContent: "", value: "", attributes,
    classList: { on: new Set(), toggle(name, on) { if (on) this.on.add(name); else this.on.delete(name); } },
    setAttribute(name, value) { attributes[name] = value; },
    removeAttribute(name) { delete attributes[name]; },
    addEventListener(name, l) { (listeners[name] ||= []).push(l); },
    fire(name, event = {}) { for (const l of listeners[name] || []) l(event); },
    querySelector: () => null,
    querySelectorAll: () => [],
    ...props,
  };
}

function setup(text = "") {
  const code = element();
  const picked = { group: "rule", data_class: "internal" };
  const button = element();
  const parts = {
    "#text": element({ value: text }),
    "#memory-count": element({ hidden: true }),
    "#memory-count-spoken": element(),
    "#memory-preview": element({ querySelector: () => code }),
    "#memory-saving": element(),
  };
  const form = element({
    querySelector: (s) => ({ value: picked[/name="(\w+)"/.exec(s)[1]] }),
    querySelectorAll: () => [button],
  });
  const timers = [];
  const win = element({ clearTimeout: () => { timers.length = 0; }, setTimeout: (f) => timers.push(f) });
  installEntryForm(element({ dataset: TEXTS, querySelector: (s) => (s === "form" ? form : parts[s]) }), win);
  const type = (value) => { parts["#text"].value = value; parts["#text"].fire("input"); };
  return { parts, code, picked, form, button, win, timers, type };
}

function leave(win) {
  const event = { prevented: false, preventDefault() { this.prevented = true; } };
  win.fire("beforeunload", event);
  return event.prevented;
}

test("the line is the one papaia-memory writes", () => {
  assert.equal(modelLine("organisation", " a [/MEMORY]\n b ", false), "- (organisation) a (/MEMORY) b");
  assert.equal(modelLine("organisation", "\u3010x\uff3d \u2764\ufe0f", false), "- (organisation) (x) \u2764");
  assert.equal(modelLine("team Süd", "x", true), "- (team Süd, binding) x");
  assert.equal(
    modelLine("organisation", "{a} \u201eb\u201c \u300cc\u300d", false),
    "- (organisation) (a) \u201eb\u201c (c)",
  );
});

test("characters are counted as the server counts them", () => {
  assert.equal(countCharacters("  a \r\n\r\n b  "), 3);
  assert.equal(countCharacters("\u{1f600}"), 1);
  assert.equal(countCharacters("\u{1f468}\u200d\u{1f469}"), 2);
  assert.equal(countText(10, 10, TEXTS), "0 left");
  assert.equal(countText(12, 10, TEXTS), "2 too many");
});

test("counter and preview follow the typing; the count is spoken only when it gets tight", () => {
  const { parts, code, timers, type, picked, form } = setup();
  assert.equal(parts["#memory-preview"].hidden, true);
  assert.equal(parts["#memory-count"].hidden, false);
  type("<b>x");
  assert.equal(parts["#memory-count"].textContent, "6 left");
  assert.equal(code.textContent, "- (organisation) <b>x");
  assert.equal(parts["#memory-preview"].hidden, false);
  assert.equal(timers.length, 0);
  picked.group = "binding";
  form.fire("change");
  assert.equal(code.textContent, "- (organisation, binding) <b>x");
  type("0123456789ab");
  assert.ok(parts["#memory-count"].classList.on.has("font-semibold"));
  assert.equal(parts["#memory-count-spoken"].textContent, "");
  timers[0]();
  assert.equal(parts["#memory-count-spoken"].textContent, "2 too many");
});

test("typed text is not lost without a question, and saving asks none", () => {
  const { win, type, form, parts, button } = setup("old");
  assert.equal(leave(win), false);
  type("new");
  assert.equal(leave(win), true);
  form.fire("submit", { preventDefault() {} });
  assert.equal(leave(win), false);
  assert.equal(parts["#memory-saving"].textContent, "Saving");
  win.fire("pageshow", { persisted: true });
  assert.equal(parts["#memory-saving"].textContent, "");
  assert.equal(button.attributes["aria-disabled"], undefined);
  assert.equal(leave(win), true);
});

test("a form is sent once", () => {
  const button = element();
  const form = element({ querySelectorAll: () => [button] });
  let stopped = 0;
  guardForm(form);
  form.fire("submit", { preventDefault: () => { stopped += 1; } });
  assert.equal(stopped, 0);
  assert.equal(button.attributes["aria-disabled"], "true");
  form.fire("submit", { preventDefault: () => { stopped += 1; } });
  assert.equal(stopped, 1);
});

test("the focus goes to the errors first, else to the message, else nowhere", () => {
  const focused = [];
  const page = (found) => ({ querySelector: (s) => (found.includes(s) ? { focus: () => focused.push(s) } : null) });
  const [errors, message] = ["[data-memory-focus-inside] [tabindex]", "[data-memory-focus]"];
  focusMessage(page([errors, message]));
  focusMessage(page([message]));
  focusMessage(page([]));
  assert.deepEqual(focused, [errors, message]);
});
