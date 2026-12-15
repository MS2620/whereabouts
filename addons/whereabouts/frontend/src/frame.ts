/**
 * iOS reports the whole screen's safe-area insets to an iframe, wherever the frame sits. Inside
 * Home Assistant the header already clears the notch, so publish how far this frame is from the
 * top and bottom of the screen; styles.css subtracts that from the insets.
 */
export function trackFrameInsets(): void {
  const measure = () => {
    let top = 0;
    let bottom = 0;
    if (window.self !== window.top) {
      // A frame we cannot measure: assume the page around it keeps clear of the notch.
      top = bottom = 9999;
      try {
        const frame = window.frameElement;
        const host = frame?.ownerDocument.defaultView;
        if (frame && host) {
          const box = frame.getBoundingClientRect();
          top = Math.max(0, box.top);
          bottom = Math.max(0, host.innerHeight - box.bottom);
        }
      } catch {
        // Cross-origin page around us: keep the assumption above.
      }
    }
    const style = document.documentElement.style;
    style.setProperty("--frame-top", `${top}px`);
    style.setProperty("--frame-bottom", `${bottom}px`);
  };

  measure();
  window.addEventListener("resize", measure);
  window.addEventListener("load", measure);
}
