/**
 * Shared one-time token view used by first-run onboarding, add-phone and
 * replace-token flows. The secret lives only in this DOM subtree and is never
 * persisted, logged or placed in a URL. Call dispose() when the view closes.
 */
import type { NewDevice } from "./api";
import { el, icon } from "./store";

export function selectNodeText(node: HTMLElement): void {
  const selection = window.getSelection();
  if (!selection) return;
  const range = document.createRange();
  range.selectNodeContents(node);
  selection.removeAllRanges();
  selection.addRange(range);
}

export interface TokenViewOptions {
  device: NewDevice;
  heading?: string;
  intro: string;
  warning?: string;
  doneLabel: string;
  onDone(): void;
}

export interface TokenViewHandle {
  root: HTMLElement;
  dispose(): void;
}

export function renderTokenView(options: TokenViewOptions): TokenViewHandle {
  const { device, heading, intro, warning, doneLabel, onDone } = options;
  const root = el("div", { class: "token-view" });

  if (heading) {
    const head = el("div", { class: "token-head" });
    head.append(el("h1", { class: "token-title", text: heading }), el("p", { class: "token-intro", text: intro }));
    root.append(head);
  } else {
    root.append(el("p", { class: "token-intro", text: intro }));
  }

  const canCopy = typeof navigator !== "undefined" && !!navigator.clipboard && window.isSecureContext;
  const box = el("div", { class: "token-box" });
  const value = el("div", { class: "token-value", text: device.token });
  let disposed = false;

  const copy = el("button", { class: "btn", type: "button" });
  const setCopyLabel = (iconName: "copy" | "check", label: string) => {
    copy.replaceChildren(icon(iconName, 18), document.createTextNode(label));
  };
  setCopyLabel("copy", canCopy ? "Copy token" : "Select token");

  const selectValue = () => {
    if (disposed) return;
    selectNodeText(value);
  };
  value.addEventListener("click", selectValue);
  copy.addEventListener("click", async () => {
    if (disposed) return;
    if (canCopy) {
      try {
        await navigator.clipboard.writeText(device.token);
        if (disposed) return;
        setCopyLabel("check", "Copied");
        return;
      } catch {
        /* fall through to manual selection */
      }
    }
    selectValue();
    setCopyLabel("copy", "Selected — copy manually");
  });

  box.append(value, copy);
  if (!canCopy) {
    const fallback = el("div", { class: "token-warning" });
    fallback.append(
      icon("warning", 16),
      el("span", { text: "Clipboard copy is not available on this connection. Tap Select token, then copy it manually." }),
    );
    box.append(fallback);
  }
  if (warning) {
    const note = el("div", { class: "token-warning" });
    note.append(icon("warning", 16), el("span", { text: warning }));
    box.append(note);
  }
  const setup = el("dl", { class: "token-setup" });
  for (const [app, how] of [
    ["Overland (iPhone)", "Paste it as the access token. The address ends in /ingest/overland."],
    [
      "OwnTracks (iPhone or Android)",
      "Use HTTP mode and paste it as the password, with any username. The address ends in /ingest/owntracks.",
    ],
    ["Device ID", String(device.id)],
  ]) {
    setup.append(el("dt", { text: app }), el("dd", { text: how }));
  }
  box.append(setup);

  const done = el("button", { class: "btn primary", type: "button", text: doneLabel });
  done.addEventListener("click", () => {
    if (!disposed) onDone();
  });

  root.append(box, done);

  return {
    root,
    dispose() {
      disposed = true;
      value.textContent = "";
      copy.replaceChildren();
      root.remove();
    },
  };
}
