// The page's timers. Nothing is polled or re-stamped while the tab is hidden; returning to it runs one
// catch-up in place of every tick that was skipped.
export const POLL_MS = 15000;
const TIME_TICK_MS = 5000;

// Overview's load reads Light mode through a subprocess, so it runs only while Overview is on screen
// (15 s there, as the mode can expire by itself); elsewhere Overview redraws from the registry.
export const OVERVIEW = 'overview';

/** The entries a timer tick loads: auto sections, deferred reloads and, when shown, Overview. */
export function tickTargets(entries, shown, pending) {
  return entries.filter(entry => (entry.id === OVERVIEW ? shown === OVERVIEW : entry.auto || pending(entry.id)));
}

/** The entries a full refresh loads; only the reader's own Refresh all reads Overview while it is off screen. */
export function refreshTargets(entries, shown, {manual = false} = {}) {
  return entries.filter(entry => entry.id !== OVERVIEW || manual || shown === OVERVIEW);
}

export function startPolling({poll, stamp}) {
  const whenVisible = work => () => { if (!document.hidden) work(); };
  setInterval(whenVisible(poll), POLL_MS);
  setInterval(whenVisible(stamp), TIME_TICK_MS);
  document.addEventListener('visibilitychange', whenVisible(() => { poll(); stamp(); }));
}
