// The copy buttons of the tab "Administration console" (pages/idp-console.js) against a stand-in
// document: they copy the text as shown, and select it where there is no clipboard.
import assert from "node:assert/strict";
import { test } from "node:test";

import { installCopy } from "../../src/app/static/js/pages/idp-console.js";

function page() {
  const listeners = {};
  const button = (part) => ({ addEventListener: (name, fn) => (listeners[`${name} ${part}`] = fn) });
  const elements = {
    "idp-console-copy-setting": button("setting"),
    "idp-console-copy-file": button("file"),
    "idp-console-copy-command": button("command"),
    "idp-console-setting": { textContent: "THE_SETTING" },
    "idp-console-file": { textContent: "/srv/config/.env" },
    "idp-console-command": { textContent: "\nf=/srv/config/.env; true\n", dataset: { copied: "Copied <b>" } },
  };
  return { listeners, elements, doc: { getElementById: (id) => elements[id] ?? null } };
}

test("each button copies its text and says so as text", async () => {
  const { listeners, doc } = page();
  const copied = [];
  const shown = [];
  installCopy(doc, {
    clipboard: () => ({ writeText: async (text) => copied.push(text) }),
    selection: () => assert.fail("nothing to select"),
    show: (type, html) => shown.push([type, html]),
  });
  for (const part of ["setting", "file", "command"]) await listeners[`click ${part}`]();
  assert.deepEqual(copied, ["THE_SETTING", "/srv/config/.env", "f=/srv/config/.env; true"]);
  assert.deepEqual(shown, Array(3).fill(["success", "Copied &lt;b&gt;"]));
});

for (const [name, clipboard] of [
  ["without a clipboard", () => undefined],
  ["with a refused clipboard", () => ({ writeText: async () => Promise.reject(new Error("no")) })],
]) {
  test(`${name} the command is selected and nothing is claimed`, async () => {
    const { listeners, elements, doc } = page();
    const selected = [];
    installCopy(doc, {
      clipboard,
      selection: () => ({ selectAllChildren: (node) => selected.push(node) }),
      show: () => assert.fail("nothing was copied"),
    });
    await listeners["click command"]();
    assert.deepEqual(selected, [elements["idp-console-command"]]);
  });
}

test("a tab without a command installs nothing", () => {
  installCopy({ getElementById: () => null }, {});
});
