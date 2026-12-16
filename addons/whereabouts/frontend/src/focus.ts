/**
 * Adds a best-effort focus trap to a dialog overlay. Escape is already handled
 * by each component; this keeps Tab cycling inside while the dialog is open.
 * (NA=not applicable: the trip sheet is intentionally non-modal on desktop, so
 * the trap only applies when the viewport is small or the caller opts in.)
 */
export function trapFocus(container: HTMLElement): () => void {
  const handler = (event: KeyboardEvent) => {
    if (event.key !== "Tab") return;
    const focusable = Array.from(container.querySelectorAll<HTMLElement>(
      'a[href], button:enabled, input:enabled, select:enabled, textarea:enabled, summary, [tabindex]:not([tabindex="-1"])',
    )).filter(element => {
      // Chromium can report a layout rectangle even inside collapsed details.
      if (element.checkVisibility) return element.checkVisibility({ visibilityProperty: true });
      return element.getClientRects().length > 0 &&
        (element.matches("summary") || !element.closest("details:not([open])"));
    });
    if (focusable.length === 0) return;
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && (document.activeElement === first || document.activeElement?.getAttribute("tabindex") === "-1")) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  };
  container.addEventListener("keydown", handler);
  return () => container.removeEventListener("keydown", handler);
}
