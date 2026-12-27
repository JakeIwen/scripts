/* Playback status above the scrubber. Titles and messages never become markup. */
(function (root) {
  "use strict";
  const RANGE_LABEL = "Track position";

  function element(document, tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function mount(container, handlers) {
    const document = container.ownerDocument || root.document;
    const summary = element(document, "div", "summary");
    summary.setAttribute("role", "status");
    const playback = element(document, "span", "playback");
    const line = element(document, "span", "line");
    const total = element(document, "span", "time total");
    summary.append(playback, line, total);
    const elapsed = element(document, "span", "time", "--:--");
    const remaining = element(document, "span", "time right", "--:--");
    const range = element(document, "input", "slider");
    range.type = "range";
    range.setAttribute("aria-label", RANGE_LABEL);
    range.min = "0";
    range.step = "any";
    range.disabled = true;
    const row = element(document, "div", "row");
    row.append(elapsed, range, remaining);
    const wrapper = element(document, "div", "scrub");
    wrapper.append(summary, row);
    container.textContent = "";
    container.append(wrapper);
    // input fires while dragging, change on release; the controller keeps the thumb until then.
    range.addEventListener("input", () => handlers.input(Number(range.value)));
    range.addEventListener("change", () => handlers.change(Number(range.value)));
    // Playback animates every frame. Leave the live region alone until its text changes.
    function show(node, value) {
      if (node.textContent !== value) node.textContent = value;
    }
    function update(state) {
      if (range.disabled !== state.disabled) range.disabled = state.disabled;
      if (range.max !== String(state.max)) range.max = String(state.max);
      if (Number(range.value) !== state.value) range.value = String(state.value);
      const valueText = state.total ? state.elapsed + " of " + state.total : state.title;
      if (range.getAttribute("aria-valuetext") !== valueText) range.setAttribute("aria-valuetext", valueText);
      const hint = state.disabled ? "Seeking unavailable" : RANGE_LABEL;
      if (range.title !== hint) range.title = hint;
      show(elapsed, state.elapsed);
      show(remaining, state.remaining);
      show(playback, state.message ? "" : state.playback);
      show(total, state.total);
      show(line, state.message || state.title);
      if (line.title !== line.textContent) line.title = line.textContent;
      const style = state.message ? "line message" : "line";
      if (line.className !== style) line.className = style;
    }
    return {update};
  }
  root.MediaScrubView = Object.freeze({mount});
  if (typeof module !== "undefined") module.exports = root.MediaScrubView;
})(globalThis);
