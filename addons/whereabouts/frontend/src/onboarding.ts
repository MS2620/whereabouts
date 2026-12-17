/**
 * First-run flow: no devices are registered yet, so ask for a person's name
 * and show the one-time ingestion token exactly as the backend returns it.
 */
import { api, ApiError, apiUrl, type NewDevice } from "./api";
import { el, icon } from "./store";
import { renderTokenView, type TokenViewHandle } from "./token";

export interface OnboardingCallbacks {
  onDone(device: NewDevice, name: string): void;
  onSkip(): void;
}

export function renderOnboarding(root: HTMLElement, callbacks: OnboardingCallbacks): void {
  root.innerHTML = "";
  const shell = el("div", { class: "onboarding" });
  const card = el("div", { class: "onboarding-card" });
  shell.append(card);
  root.append(shell);

  let created: NewDevice | null = null;
  let personName = "";
  let tokenView: TokenViewHandle | null = null;

  const nameField = el("div", { class: "field" });
  const label = el("label", { for: "device-name", text: "Who is this phone for?" });
  const input = el("input", {
    id: "device-name",
    type: "text",
    name: "name",
    placeholder: "e.g. Mauro",
    autocomplete: "given-name",
    maxlength: "60",
    enterkeyhint: "go",
  }) as HTMLInputElement;
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      submit.click();
    }
  });
  nameField.append(label, input);

  const errorSlot = el("div");
  const actions = el("div", { class: "toolbar-row" });

  const submit = el("button", { class: "btn primary", type: "button" });
  submit.append(icon("plus", 18), document.createTextNode("Add this phone"));
  submit.addEventListener("click", () => void createDevice());

  const skip = el("button", { class: "btn ghost", type: "button", text: "I'll add one later" });
  skip.addEventListener("click", () => callbacks.onSkip());

  actions.append(submit, skip);

  const intro = el("div", { style: "display:grid;gap:6px" });
  intro.append(
    el("h1", { class: "setup-title" },
      el("img", { src: apiUrl("icon.svg"), alt: "", width: 36, height: 36 }),
      "Set up Whereabouts",
    ),
    el("p", {
      text:
        "Whereabouts needs at least one tracked phone. Create one now — you'll get a one-time token to paste into Overland (iPhone) or OwnTracks (iPhone or Android) on that phone. Location history stays on your Home Assistant.",
    }),
  );

  card.append(intro, nameField, errorSlot, actions);

  const setBusy = (busy: boolean, message?: string) => {
    submit.disabled = busy;
    skip.disabled = busy;
    submit.textContent = "";
    if (busy) {
      submit.append(el("span", { class: "status-dot" }), document.createTextNode(message ?? "Working…"));
    } else {
      submit.append(icon("plus", 18), document.createTextNode("Add this phone"));
    }
  };

  async function createDevice(): Promise<void> {
    const name = input.value.trim();
    if (!name) {
      errorSlot.innerHTML = "";
      errorSlot.append(errorBanner("Enter a name so you can tell the phones apart."));
      input.focus();
      return;
    }
    setBusy(true);
    try {
      const device = await api.addDevice(name);
      created = device;
      personName = name;
      showToken(device, name);
    } catch (error) {
      errorSlot.innerHTML = "";
      errorSlot.append(errorBanner(describe(error)));
    } finally {
      setBusy(false);
    }
  }

  function showToken(device: NewDevice, name: string): void {
    card.innerHTML = "";
    tokenView = renderTokenView({
      device,
      heading: `${name} is ready`,
      intro:
        "Copy this token into the logging app on that phone. It is shown only once — Whereabouts stores just a hash of it.",
      doneLabel: "Continue to the map",
      onDone: () => {
        if (created) {
          const ready = created;
          created = null;
          tokenView?.dispose();
          tokenView = null;
          callbacks.onDone(ready, personName);
          personName = "";
          ready.token = "";
        }
      },
    });
    card.append(tokenView.root);
  }
}

function errorBanner(message: string): HTMLElement {
  const banner = el("div", { class: "error-banner", role: "alert" });
  banner.append(icon("warning", 18), el("span", { text: message }));
  return banner;
}

function describe(error: unknown): string {
  if (error instanceof ApiError && error.status === 409) {
    return "That name is already in use. Pick a different one.";
  }
  if (error instanceof ApiError && error.status >= 500) {
    return "The Whereabouts backend could not create the device. Try again in a moment.";
  }
  return error instanceof Error ? error.message : String(error);
}

/** Minimal first-run page shown while the live snapshot is loading. */
export function renderBoot(root: HTMLElement, message = "Connecting to Whereabouts…"): void {
  root.innerHTML = "";
  const shell = el("div", { class: "onboarding" });
  const card = el("div", { class: "onboarding-card" });
  const row = el("div", { class: "status-pill", "data-state": "connecting" });
  row.append(el("span", { class: "status-dot" }), el("span", { text: message }));
  card.append(row, el("div", { class: "skeleton" }), el("div", { class: "skeleton" }));
  shell.append(card);
  root.append(shell);
}

export function renderBootError(root: HTMLElement, message: string, retry: () => void): void {
  root.innerHTML = "";
  const shell = el("div", { class: "onboarding" });
  const card = el("div", { class: "onboarding-card" });
  const title = el("h1", { text: "Can't reach the map" });
  const banner = errorBanner(message);
  const button = el("button", { class: "btn primary", type: "button" });
  button.append(icon("refresh", 18), document.createTextNode("Try again"));
  button.addEventListener("click", retry);
  card.append(title, banner, button);
  shell.append(card);
  root.append(shell);
}
