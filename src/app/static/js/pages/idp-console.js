// Users -> Administration console (idp_console.html): copies the setting, the file and the command
// the page shows for the host. The manager runs no such command; the page works without this module as well, the text
// can be selected by hand. Everything the module talks to comes in as an argument.
import { escapeHtml } from "../core/format.js";
import { pageCore } from "../core/page.js";

export function installCopy(doc, { clipboard, selection, show }) {
  const command = doc.getElementById("idp-console-command");
  if (!command) return;
  for (const part of ["setting", "file", "command"]) {
    const source = doc.getElementById(`idp-console-${part}`);
    doc.getElementById(`idp-console-copy-${part}`).addEventListener("click", async () => {
      try {
        await clipboard().writeText(source.textContent.trim());
      } catch (_) {
        // No clipboard outside a secure context: select the text, the person copies it by hand.
        selection().selectAllChildren(source);
        return;
      }
      show("success", escapeHtml(command.dataset.copied));
    });
  }
}

if (globalThis.document) {
  installCopy(document, {
    clipboard: () => navigator.clipboard,
    selection: () => window.getSelection(),
    show: (type, html) => pageCore().toaster.show(type, html),
  });
}
