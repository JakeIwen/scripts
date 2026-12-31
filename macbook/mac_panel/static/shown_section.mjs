// Charts are fetched and drawn only for the section on screen: a hidden section parks its draw until it is
// opened. A re-render parks a fresh one over it, so only the chart now in the page is ever drawn.
const parked = new Map();

export function whenShown(id, draw) {
  if (document.getElementById(id)?.hidden) {
    parked.set(id, draw);
    return;
  }
  parked.delete(id);
  draw();
}

/** Call when a section is opened. */
export function drawParked(id) {
  const draw = parked.get(id);
  parked.delete(id);
  draw?.();
}
